from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import cv2
import numpy as np

from src.adb_client import AdbClient, AdbError
from src.config import AccountConfig, AppConfig
from src.lock import LockBusyError, SwitcherLock
from src.logger import mask_email
from src.screen_detector import MatchResult, ScreenDetector, ScreenState


class SwitchStatus(str, Enum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    NEEDS_HUMAN_ACTION = "NEEDS_HUMAN_ACTION"
    BUSY = "BUSY"


@dataclass
class SwitchResult:
    status: SwitchStatus
    account_id: str
    account_label: str
    logged_out_first: bool = False
    verified_account: bool = False
    attempts: int = 0
    error: str = ""
    steps: List[str] = field(default_factory=list)
    duration_sec: float = 0.0
    timestamp: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )

    def to_dict(self) -> dict:
        return {
            "status": self.status.value,
            "account_id": self.account_id,
            "account_label": self.account_label,
            "logged_out_first": self.logged_out_first,
            "verified_account": self.verified_account,
            "attempts": self.attempts,
            "error": self.error,
            "steps": list(self.steps),
            "duration_sec": round(self.duration_sec, 2),
            "timestamp": self.timestamp,
        }


ProgressCallback = Callable[[str, str], None]

# Fallback coordinates for 1280x720 only when a button isn't template-matched.
_CENTER_TAP = (640, 360)
_SETTINGS_CLOSE_X = (1252, 26)
_SETTINGS_NICKNAME_ROI = (0, 640, 140, 60)  # (x, y, w, h)
_SETTINGS_MARKER_THRESHOLD = 0.85


class _HumanActionRequired(RuntimeError):
    """Internal control signal for verification/CAPTCHA/missing-account pauses."""


class AccountSwitcher:
    """State-machine orchestrator enforcing clean logout before every login."""

    def __init__(
        self,
        config: AppConfig,
        adb: AdbClient,
        detector: ScreenDetector,
        logger: logging.Logger,
        progress_callback: Optional[ProgressCallback] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> None:
        self.config = config
        self.adb = adb
        self.detector = detector
        self.logger = logger
        self.progress_callback = progress_callback
        self._clock = clock
        self._sleep = sleep_fn or adb.wait_seconds

    def switch_account(self, account_id: str) -> SwitchResult:
        started = self._clock()
        account = self.config.get_account(account_id)
        result = SwitchResult(
            status=SwitchStatus.FAILED,
            account_id=account.id,
            account_label=account.label,
        )

        lock = SwitcherLock(self.config.lock_file)
        try:
            lock.acquire()
        except LockBusyError as exc:
            result.status = SwitchStatus.BUSY
            result.error = str(exc)
            result.duration_sec = self._clock() - started
            self._record(result, "BUSY", result.error, level=logging.WARNING)
            return result

        try:
            self._record(
                result,
                "CONNECTING",
                f"Starting clean switch to '{account.label}' ({mask_email(account.email)}).",
            )
            self.adb.ensure_connected()
            self.adb.verify_resolution(
                self.config.expected_width, self.config.expected_height
            )
            self._record(
                result,
                "CONNECTED",
                f"Connected to {self.config.adb_serial} at "
                f"{self.config.expected_width}x{self.config.expected_height}.",
            )

            max_attempts = max(1, self.config.max_retries + 1)

            # Phase 1: Ensure game is running & force clean logout FIRST (always!).
            logged_out = self._run_phase_with_retries(
                result=result,
                phase_name="LOGOUT",
                max_attempts=max_attempts,
                fn=lambda attempt: self._ensure_logged_out(result, attempt),
            )
            if not logged_out:
                if result.status != SwitchStatus.NEEDS_HUMAN_ACTION:
                    result.status = SwitchStatus.FAILED
                    if not result.error:
                        result.error = (
                            f"Failed to log out cleanly after {max_attempts} attempt(s)."
                        )
                self._maybe_save_debug_screenshot("logout_failed")
                return result

            result.logged_out_first = True
            self._record(result, "LOGOUT_VERIFIED", "Verified game is on LOGIN screen.")

            # Phase 2: Log in with the requested account & verify Lobby + account marker.
            logged_in = self._run_phase_with_retries(
                result=result,
                phase_name="LOGIN",
                max_attempts=max_attempts,
                fn=lambda attempt: self._login_and_verify(result, account, attempt),
            )
            if not logged_in:
                if result.status != SwitchStatus.NEEDS_HUMAN_ACTION:
                    result.status = SwitchStatus.FAILED
                    if not result.error:
                        result.error = (
                            f"Failed to log in as '{account.label}' after "
                            f"{max_attempts} attempt(s)."
                        )
                self._maybe_save_debug_screenshot("login_failed")
                return result

            result.status = SwitchStatus.SUCCESS
            self._record(
                result,
                "SUCCESS",
                f"Switched cleanly to '{account.label}' "
                f"(verified_account={result.verified_account}).",
            )
            return result

        except _HumanActionRequired as exc:
            result.status = SwitchStatus.NEEDS_HUMAN_ACTION
            result.error = str(exc)
            self._record(result, "NEEDS_HUMAN_ACTION", result.error, level=logging.WARNING)
            return result
        except (AdbError, RuntimeError) as exc:
            result.status = SwitchStatus.FAILED
            result.error = str(exc)
            self._record(result, "ERROR", result.error, level=logging.ERROR)
            self._maybe_save_debug_screenshot("unexpected_error")
            return result
        finally:
            result.duration_sec = self._clock() - started
            lock.release()

    def _run_phase_with_retries(
        self,
        result: SwitchResult,
        phase_name: str,
        max_attempts: int,
        fn: Callable[[int], bool],
    ) -> bool:
        for attempt in range(1, max_attempts + 1):
            result.attempts = max(result.attempts, attempt)
            self._record(
                result,
                phase_name,
                f"{phase_name} attempt {attempt}/{max_attempts}...",
            )
            try:
                if fn(attempt):
                    return True
            except _HumanActionRequired:
                raise
            except AdbError as exc:
                result.error = str(exc)
                self._record(
                    result,
                    f"{phase_name}_RETRY",
                    f"{phase_name} attempt {attempt} hit ADB error: {exc}",
                    level=logging.WARNING,
                )

            if attempt < max_attempts:
                self._record(
                    result,
                    f"{phase_name}_RETRY",
                    f"Retrying {phase_name} after relaunching app...",
                    level=logging.WARNING,
                )
                self._restart_game()
        return False

    def _ensure_fullscreen(self, result: SwitchResult) -> bool:
        """If Free Fire is running in a freeform floating window (BlueStacks Polaris),
        open the window-mode menu and select 'Full screen' automatically."""
        mode = self.adb.get_app_window_mode(self.config.app_package)
        if mode != "freeform":
            return True

        screen = self.adb.screenshot()
        menu_btn = self.detector.match(screen, "system/maximize_btn.png", threshold=0.78)
        if menu_btn is None:
            # Already fullscreen or button obscured (e.g. during animation); don't tap blindly.
            return False

        self._record(
            result,
            "AUTO_FULLSCREEN",
            f"Free Fire is windowed (mode=freeform); opening window menu at {menu_btn.center}.",
        )
        self.adb.visible_tap(*menu_btn.center, hold_ms=200)
        self._sleep(1.0)

        menu_screen = self.adb.screenshot()
        full_opt = self.detector.match(
            menu_screen, "system/fullscreen_option.png", threshold=0.78
        )
        if full_opt is None:
            self.adb.press_back()
            self._sleep(0.5)
            return False

        self._record(
            result,
            "AUTO_FULLSCREEN",
            f"Selecting 'Full screen' at {full_opt.center}.",
        )
        self.adb.visible_tap(*full_opt.center, hold_ms=200)
        self._sleep(2.0)

        new_mode = self.adb.get_app_window_mode(self.config.app_package)
        if new_mode == "fullscreen":
            self._record(result, "FULLSCREEN_VERIFIED", "Free Fire is now in true fullscreen.")
            return True
        return False

    def _capture_state(self) -> Tuple[np.ndarray, ScreenState, Optional[MatchResult]]:
        if not self.adb.is_app_running(self.config.app_package):
            self.adb.launch_app(self.config.app_package)
            self._sleep(4.0)
        fg = self.adb.get_foreground_package()
        screen = self.adb.screenshot()
        state, match = self.detector.detect_state(screen, fg)
        return screen, state, match

    def _ensure_logged_out(self, result: SwitchResult, attempt: int) -> bool:
        if attempt > 1:
            self._sleep(2.0)

        deadline = self._clock() + self.config.action_timeout_sec
        unknown_streak = 0
        popup_taps = 0

        while self._clock() < deadline:
            if not self.adb.is_app_running(self.config.app_package):
                self._record(result, "LAUNCHING", "Free Fire is closed; launching app...")
                self.adb.launch_app(self.config.app_package)
                self._sleep(5.0)
                continue

            fg = self.adb.get_foreground_package()
            if fg and fg != self.config.app_package and fg != "com.google.android.gms":
                self._record(result, "LAUNCHING", f"Bringing Free Fire to front (was {fg})...")
                self.adb.launch_app(self.config.app_package)
                self._sleep(4.0)
                continue

            if fg == self.config.app_package and self.adb.get_app_window_mode(self.config.app_package) == "freeform":
                if self._ensure_fullscreen(result):
                    continue
                self._sleep(1.5)
                continue

            _, state, match = self._capture_state()

            if state == ScreenState.LOGIN:
                return True

            if state == ScreenState.LOGIN_MORE or state == ScreenState.GOOGLE_PICKER:
                self._record(
                    result,
                    "RESET_LOGIN",
                    f"Interrupted on {state.value}; returning to clean LOGIN screen.",
                )
                self.adb.press_back()
                self._sleep(1.5)
                continue

            if state == ScreenState.TAP_TO_BEGIN:
                target = match.center if match else (86, 669)
                self._record(
                    result,
                    "PRELOBBY_LOGOUT",
                    f"Detected saved session on splash screen; tapping G LOG OUT at {target}.",
                )
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(2.5)
                continue

            if state == ScreenState.LOGOUT_CONFIRM:
                target = match.center if match else (634, 465)
                self._record(result, "LOGOUT_CONFIRM", f"Confirming LOG OUT dialog at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(3.5)
                continue

            if state == ScreenState.SETTINGS:
                target = match.center if match else (151, 666)
                self._record(result, "SETTINGS_LOGOUT", f"Tapping logout icon in Settings at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(1.5)
                continue

            if state == ScreenState.LOBBY:
                target = match.center if match else (1208, 30)
                self._record(result, "OPEN_SETTINGS", f"Opening Settings to log out at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(1.5)
                continue

            if state == ScreenState.POPUP:
                popup_taps += 1
                if popup_taps > 8:
                    self._record(
                        result,
                        "POPUP_STUCK",
                        "Too many popups during logout; restarting app.",
                        level=logging.WARNING,
                    )
                    self._restart_game()
                    popup_taps = 0
                    continue
                target = match.center if match else _CENTER_TAP
                self._record(result, "DISMISS_POPUP", f"Closing popup ({match.name if match else 'fallback'}).")
                self.adb.tap(*target)
                self._sleep(1.5)
                continue

            if state == ScreenState.VERIFICATION_REQUIRED:
                raise _HumanActionRequired(
                    "Security verification screen detected. Please complete it manually in BlueStacks."
                )

            unknown_streak += 1
            if unknown_streak >= 16:
                self._record(
                    result,
                    "UNKNOWN_RECOVERY",
                    "Screen stayed unrecognized during logout; restarting Free Fire.",
                    level=logging.WARNING,
                )
                self._restart_game()
                unknown_streak = 0
            else:
                self._sleep(self.config.poll_interval_sec)

        result.error = "Timed out while trying to reach clean LOGIN screen."
        return False

    def _login_and_verify(
        self, result: SwitchResult, account: AccountConfig, attempt: int
    ) -> bool:
        if attempt > 1:
            # Safety guarantee: even on login retries, make sure we are logged out first.
            if not self._ensure_logged_out(result, attempt):
                return False

        deadline = self._clock() + self.config.action_timeout_sec
        picked_account = False
        tapped_begin = False
        popup_taps = 0
        unknown_streak = 0
        post_pick_login_streak = 0

        while self._clock() < deadline:
            if not self.adb.is_app_running(self.config.app_package):
                self._record(result, "CRASH_RECOVERY", "Free Fire closed mid-login; relaunching.")
                self.adb.launch_app(self.config.app_package)
                self._sleep(4.0)
                continue

            screen, state, match = self._capture_state()

            if state == ScreenState.LOGIN:
                if picked_account:
                    post_pick_login_streak += 1
                    if post_pick_login_streak >= 5:
                        result.error = "Returned to LOGIN screen after picking Google account."
                        return False
                    self._sleep(1.5)
                    continue
                # Always match login/more_btn.png specifically so we NEVER click
                # Facebook or Guest even if one of them scored higher in detect_state().
                more_match = self.detector.match(
                    screen, "login/more_btn.png", threshold=0.78
                )
                target = more_match.center if more_match else (737, 640)
                self._record(result, "OPEN_MORE", f"Tapping 'More' on LOGIN screen at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(2.0)
                continue

            if state == ScreenState.LOGIN_MORE:
                if picked_account:
                    self._record(
                        result,
                        "LOGIN_ERROR",
                        "Returned to 'Switch Login Account' dialog after picking account.",
                        level=logging.WARNING,
                    )
                    return False
                google_match = self.detector.match(
                    screen, "login/google_btn.png", threshold=0.78
                )
                target = google_match.center if google_match else (639, 345)
                self._record(result, "TAP_GOOGLE", f"Tapping 'Sign in with Google' at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(2.5)
                continue

            if state == ScreenState.GOOGLE_PICKER:
                if picked_account:
                    # Wait briefly if Google Play Services is still closing or showing a prompt.
                    self._sleep(self.config.poll_interval_sec)
                    if self._check_google_verification_prompt():
                        raise _HumanActionRequired(
                            "Google asked for password/2FA/verification. "
                            "Please complete it manually in BlueStacks."
                        )
                    continue

                coords = self.adb.find_text_center(account.email)
                if coords is None:
                    raise _HumanActionRequired(
                        f"Account '{account.label}' ({mask_email(account.email)}) was not "
                        "found in BlueStacks Google picker (or verification is shown). "
                        "Please sign it in manually inside BlueStacks."
                    )
                self._record(
                    result,
                    "PICK_GOOGLE_ACCOUNT",
                    f"Selecting '{account.label}' ({mask_email(account.email)}) at {coords} "
                    "in Google account picker.",
                )
                # Hold briefly (350ms) so the white touch dot and gray ripple stay clearly visible.
                self.adb.visible_tap(*coords, hold_ms=350)
                picked_account = True
                post_pick_login_streak = 0
                self._sleep(5.0)
                continue

            if state == ScreenState.TAP_TO_BEGIN:
                if not picked_account:
                    # Unexpected leftover session — refuse to skip clean logout!
                    result.error = "Found active session before Google login completed."
                    return False
                post_pick_login_streak = 0
                self._record(result, "ENTER_LOBBY", "Tapping center to enter Lobby.")
                self.adb.tap(*_CENTER_TAP)
                tapped_begin = True
                self._sleep(4.0)
                continue

            if state == ScreenState.POPUP:
                # Before picking an account, don't let popup-X close the 'More' login dialog!
                if not picked_account:
                    self._sleep(1.0)
                    continue
                popup_taps += 1
                if popup_taps > 10:
                    result.error = "Too many popups appeared after login."
                    return False
                target = match.center if match else _CENTER_TAP
                self._record(
                    result,
                    "DISMISS_POPUP",
                    f"Dismissing post-login popup ({match.name if match else 'fallback'}).",
                )
                self.adb.tap(*target)
                self._sleep(1.5)
                continue

            if state == ScreenState.LOBBY:
                if not picked_account:
                    result.error = "Reached Lobby without completing clean Google login."
                    return False
                self._record(result, "LOBBY_REACHED", "Reached Free Fire Lobby; verifying account.")
                verified = self._verify_active_account(result, account, screen)
                if verified is False:
                    result.error = (
                        f"Active account in Lobby did not match '{account.label}'."
                    )
                    return False
                result.verified_account = bool(verified)
                return True

            if state == ScreenState.VERIFICATION_REQUIRED:
                raise _HumanActionRequired(
                    "Security verification screen detected. Please complete it manually in BlueStacks."
                )

            unknown_streak += 1
            if tapped_begin and unknown_streak >= 10:
                result.error = "Game stayed on unrecognized screen after Tap to Begin."
                return False
            self._sleep(self.config.poll_interval_sec)

        result.error = f"Timed out while logging in as '{account.label}'."
        return False

    def _check_google_verification_prompt(self) -> bool:
        """Check native Google UI XML for common verification prompts (never bypassed)."""
        try:
            xml_text = self.adb.dump_ui_xml().lower()
        except AdbError:
            return False
        keywords = (
            "verify it's you",
            "verify it’s you",
            "enter your password",
            "2-step verification",
            "captcha",
            "couldn't sign you in",
            "confirm your recovery",
        )
        return any(word in xml_text for word in keywords)

    def _verify_active_account(
        self,
        result: SwitchResult,
        account: AccountConfig,
        lobby_screen: np.ndarray,
    ) -> Optional[bool]:
        """Verify logged-in account using its local Settings nickname marker PNG.

        Returns:
            True  -> marker matched active account
            False -> marker exists on disk but did NOT match
            None  -> marker file does not exist yet (Lobby reached, unverified identity)
        """
        marker_path = (
            self.config.project_root / "config" / "markers" / f"{account.id}_settings.png"
        )
        if not marker_path.exists():
            self._record(
                result,
                "IDENTITY_MARKER_MISSING",
                f"No marker image yet for '{account.label}' ({marker_path.name}); "
                "Lobby reached without nickname image verification.",
                level=logging.WARNING,
            )
            return None

        marker = cv2.imread(str(marker_path), cv2.IMREAD_COLOR)
        if marker is None:
            self._record(
                result,
                "IDENTITY_MARKER_INVALID",
                f"Could not read marker image for '{account.label}'.",
                level=logging.WARNING,
            )
            return None

        # Open Settings to read the nickname on its solid pure-black bottom-left bar.
        gear = self.detector.match(lobby_screen, "lobby/settings_icon.png", threshold=0.80)
        self.adb.tap(*(gear.center if gear else (1208, 30)))
        self._sleep(1.5)

        settings_screen = self.adb.screenshot()
        state, _ = self.detector.detect_state(
            settings_screen, self.adb.get_foreground_package()
        )
        if state != ScreenState.SETTINGS:
            self._record(
                result,
                "VERIFY_FAILED",
                f"Expected SETTINGS screen for account check, got {state.value}.",
                level=logging.WARNING,
            )
            return False

        rx, ry, rw, rh = _SETTINGS_NICKNAME_ROI
        roi = settings_screen[ry : ry + rh, rx : rx + rw]
        matched = False
        score = 0.0
        if roi.shape[0] >= marker.shape[0] and roi.shape[1] >= marker.shape[1]:
            res = cv2.matchTemplate(roi, marker, cv2.TM_CCOEFF_NORMED)
            score = float(res.max())
            matched = score >= _SETTINGS_MARKER_THRESHOLD

        # Close Settings to leave the game cleanly in the Lobby.
        self.adb.tap(*_SETTINGS_CLOSE_X)
        self._sleep(1.0)

        if matched:
            self._record(
                result,
                "ACCOUNT_VERIFIED",
                f"Verified '{account.label}' nickname marker (score={score:.3f}).",
            )
            return True

        self._record(
            result,
            "ACCOUNT_MISMATCH",
            f"Nickname marker for '{account.label}' did NOT match (score={score:.3f}).",
            level=logging.WARNING,
        )
        return False

    def _restart_game(self) -> None:
        self.adb.force_stop_app(self.config.app_package)
        self._sleep(1.5)
        self.adb.launch_app(self.config.app_package)
        self._sleep(4.5)

    def _maybe_save_debug_screenshot(self, tag: str) -> None:
        """Save a diagnostic screenshot only if enabled and not on a sensitive screen."""
        if not self.config.save_debug_screenshots:
            return
        try:
            fg = self.adb.get_foreground_package()
            if fg and any(
                pkg in fg for pkg in ("com.google.android.gms", "com.android.vending", "chrome")
            ):
                return
            self.config.logs_dir.mkdir(parents=True, exist_ok=True)
            img = self.adb.screenshot()
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            out = self.config.logs_dir / f"debug_{tag}_{ts}.png"
            cv2.imwrite(str(out), img)
        except Exception:
            pass

    def _record(
        self,
        result: SwitchResult,
        phase: str,
        message: str,
        level: int = logging.INFO,
    ) -> None:
        result.steps.append(f"[{phase}] {message}")
        self.logger.log(level, "[%s] %s", phase, message)
        if self.progress_callback is not None:
            try:
                self.progress_callback(phase, message)
            except Exception:
                pass
