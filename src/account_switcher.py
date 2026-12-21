from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Callable, List, Optional, Tuple

import cv2
import numpy as np

from src.adb_client import (
    AdbClient,
    AdbError,
    find_input_field_center_in_xml,
    find_text_center_in_xml,
    is_google_2fa_or_verification,
)
from src.config import AccountConfig, AppConfig, save_account_if_missing
from src.lock import LockBusyError, SwitcherLock
from src.logger import mask_email, redact_text
from src.screen_detector import MatchResult, ScreenDetector, ScreenState


class SwitchStatus(str, Enum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    NEEDS_HUMAN_ACTION = "NEEDS_HUMAN_ACTION"
    WAITING_FOR_2FA = "WAITING_FOR_2FA"
    CANCELLED = "CANCELLED"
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


class _CancelledError(RuntimeError):
    """Internal control signal when the operator cancels a 2FA wait."""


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

    def switch_account(
        self,
        account_id: str,
        continue_event: Optional[threading.Event] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> SwitchResult:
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
                fn=lambda attempt: self._ensure_logged_out(
                    result,
                    attempt,
                    continue_event=continue_event,
                    cancel_event=cancel_event,
                ),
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
                fn=lambda attempt: self._login_and_verify(
                    result,
                    account,
                    attempt,
                    continue_event=continue_event,
                    cancel_event=cancel_event,
                ),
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

        except _CancelledError as exc:
            result.status = SwitchStatus.CANCELLED
            result.error = str(exc)
            self._record(result, "CANCELLED", result.error, level=logging.WARNING)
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

    def fresh_login(
        self,
        email: str,
        password: Optional[str] = None,
        remove_old_accounts: bool = False,
        wait_for_2fa_timeout_sec: float = 300.0,
        continue_event: Optional[threading.Event] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> SwitchResult:
        """Dynamic login flow for accounts coming from a website/UI form.

        - Always logs out of any active Free Fire session first.
        - Optionally removes existing Google accounts from Android Settings.
        - Opens Google Sign-In fresh (never bypasses 2FA/CAPTCHA).
        - Keeps password strictly in RAM; never logs, stores, or screenshots it.
        - Pauses at WAITING_FOR_2FA until Free Fire returns OR operator clicks Continue/Cancel.
        """
        started = self._clock()
        clean_email = email.strip()
        masked = mask_email(clean_email)
        secrets = tuple(s for s in (clean_email, password) if s)

        # Reuse matching local account metadata/marker if this email already exists in config.
        matched_account = next(
            (a for a in self.config.accounts if a.email.lower() == clean_email.lower()),
            None,
        )
        label = matched_account.label if matched_account else masked
        account_id = matched_account.id if matched_account else "dynamic"

        result = SwitchResult(
            status=SwitchStatus.FAILED,
            account_id=account_id,
            account_label=label,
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
                f"Starting fresh Google login for {masked} "
                f"(remove_old_accounts={remove_old_accounts}).",
            )
            self.adb.ensure_connected()
            self.adb.verify_resolution(
                self.config.expected_width, self.config.expected_height
            )

            # Phase 1: Force clean Free Fire logout first (always!).
            max_attempts = max(1, self.config.max_retries + 1)
            logged_out = self._run_phase_with_retries(
                result=result,
                phase_name="LOGOUT",
                max_attempts=max_attempts,
                fn=lambda attempt: self._ensure_logged_out(result, attempt),
            )
            if not logged_out:
                result.status = SwitchStatus.FAILED
                if not result.error:
                    result.error = "Failed to reach clean LOGIN screen before fresh login."
                return result
            result.logged_out_first = True
            self._record(result, "LOGOUT_VERIFIED", "Verified game is on LOGIN screen.")

            # Optional Phase 1b: Remove previously signed-in Google accounts from BlueStacks.
            if remove_old_accounts:
                self._record(
                    result,
                    "REMOVE_OLD_ACCOUNTS",
                    "Removing existing Google accounts from BlueStacks Settings...",
                )
                removed = self.adb.remove_google_accounts()
                self._record(
                    result,
                    "REMOVE_OLD_ACCOUNTS",
                    f"Removed {removed} existing Google account(s); relaunching Free Fire.",
                )
                self.adb.launch_app(self.config.app_package)
                self._sleep(4.0)

            # Phase 2: Reach Google Sign-In screen (clean or via 'Add another account').
            if not self._open_google_signin_flow(result):
                result.status = SwitchStatus.FAILED
                if not result.error:
                    result.error = "Could not open Google Sign-In screen."
                return result

            # Phase 3: Handle fresh email/password entry & human-in-the-loop 2FA pause.
            signed_in = self._complete_google_fresh_signin(
                result=result,
                email=clean_email,
                password=password,
                masked_email=masked,
                wait_for_2fa_timeout_sec=wait_for_2fa_timeout_sec,
                continue_event=continue_event,
                cancel_event=cancel_event,
            )
            if not signed_in:
                if result.status not in {
                    SwitchStatus.CANCELLED,
                    SwitchStatus.NEEDS_HUMAN_ACTION,
                }:
                    result.status = SwitchStatus.FAILED
                return result

            # Phase 4: Finish Free Fire login & confirm Lobby.
            lobby_ok = self._enter_lobby_after_google(
                result=result,
                email=clean_email,
                matched_account=matched_account,
                wait_for_setup_timeout_sec=wait_for_2fa_timeout_sec,
                continue_event=continue_event,
                cancel_event=cancel_event,
            )
            if not lobby_ok:
                result.status = SwitchStatus.FAILED
                if not result.error:
                    result.error = "Google login finished, but Free Fire Lobby was not reached."
                return result

            result.status = SwitchStatus.SUCCESS
            self._record(
                result,
                "SUCCESS",
                f"Fresh login succeeded for {masked} "
                f"(verified_account={result.verified_account}).",
            )
            return result

        except _CancelledError as exc:
            result.status = SwitchStatus.CANCELLED
            result.error = str(exc)
            self._record(result, "CANCELLED", result.error, level=logging.WARNING)
            return result
        except _HumanActionRequired as exc:
            result.status = SwitchStatus.NEEDS_HUMAN_ACTION
            result.error = redact_text(str(exc), secrets)
            self._record(result, "NEEDS_HUMAN_ACTION", result.error, level=logging.WARNING)
            return result
        except (AdbError, RuntimeError) as exc:
            result.status = SwitchStatus.FAILED
            result.error = redact_text(str(exc), secrets)
            self._record(result, "ERROR", result.error, level=logging.ERROR)
            return result
        finally:
            result.duration_sec = self._clock() - started
            lock.release()

    def _open_google_signin_flow(self, result: SwitchResult) -> bool:
        deadline = self._clock() + self.config.action_timeout_sec
        while self._clock() < deadline:
            if not self.adb.is_app_running(self.config.app_package):
                self.adb.launch_app(self.config.app_package)
                self._sleep(4.0)
                continue

            fg = self.adb.get_foreground_package()
            if fg == "com.google.android.gms":
                return True
            if fg == self.config.app_package and self.adb.get_app_window_mode(self.config.app_package) == "freeform":
                self._ensure_fullscreen(result)
                continue

            screen, state, _ = self._capture_state()
            if state == ScreenState.GOOGLE_PICKER:
                return True
            if state == ScreenState.LOGIN:
                more_match = self.detector.match(screen, "login/more_btn.png", threshold=0.78)
                target = more_match.center if more_match else (737, 640)
                self._record(result, "OPEN_MORE", f"Tapping 'More' on LOGIN screen at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(2.0)
                continue
            if state == ScreenState.LOGIN_MORE:
                google_match = self.detector.match(screen, "login/google_btn.png", threshold=0.78)
                target = google_match.center if google_match else (639, 345)
                self._record(result, "TAP_GOOGLE", f"Tapping 'Sign in with Google' at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(2.5)
                continue
            self._sleep(self.config.poll_interval_sec)
        return False

    def _complete_google_fresh_signin(
        self,
        result: SwitchResult,
        email: str,
        password: Optional[str],
        masked_email: str,
        wait_for_2fa_timeout_sec: float,
        continue_event: Optional[threading.Event],
        cancel_event: Optional[threading.Event],
    ) -> bool:
        """Handle Google account picker / fresh sign-in / optional password / 2FA pause."""
        entered_email = False
        entered_password = False
        started_2fa_wait: Optional[float] = None
        notified_2fa = False
        deadline = self._clock() + max(self.config.action_timeout_sec, wait_for_2fa_timeout_sec)

        while self._clock() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise _CancelledError("Fresh login cancelled by operator.")

            fg = self.adb.get_foreground_package()
            # Auto-resume when Google finishes and returns to Free Fire!
            if fg == self.config.app_package:
                self._record(result, "GOOGLE_DONE", "Returned to Free Fire after Google Sign-In.")
                return True

            if continue_event is not None and continue_event.is_set():
                continue_event.clear()
                self._record(
                    result,
                    "CONTINUE_REQUESTED",
                    "Operator clicked Continue; checking if Google Sign-In finished...",
                )
                self._sleep(1.5)
                if self.adb.get_foreground_package() == self.config.app_package:
                    return True
                continue

            try:
                xml_text = self.adb.dump_ui_xml()
            except AdbError:
                self._sleep(self.config.poll_interval_sec)
                continue

            lowered_xml = xml_text.lower()

            # 1. If 2FA / OTP / CAPTCHA / verification is detected -> pause cleanly (NEVER bypass!)
            if is_google_2fa_or_verification(xml_text):
                if not notified_2fa:
                    started_2fa_wait = self._clock()
                    notified_2fa = True
                    self._record(
                        result,
                        "WAITING_FOR_2FA",
                        "Google 2FA / verification detected. Please complete it in BlueStacks "
                        "(or approve on your phone). Waiting automatically, or click "
                        "'2FA Done — Continue'.",
                        level=logging.WARNING,
                    )
                if started_2fa_wait and (self._clock() - started_2fa_wait) > wait_for_2fa_timeout_sec:
                    raise _HumanActionRequired("Timed out waiting for 2FA completion.")
                self._sleep(2.0)
                continue

            # 2. If already on the Google account picker:
            if "choose an account" in lowered_xml and not entered_email:
                # If this exact email is already present, pick it; otherwise tap "Add another account".
                existing_pos = find_text_center_in_xml(xml_text, email)
                if existing_pos is not None:
                    self._record(
                        result,
                        "PICK_GOOGLE_ACCOUNT",
                        f"Selecting {masked_email} at {existing_pos} in Google picker.",
                    )
                    self.adb.visible_tap(*existing_pos, hold_ms=350)
                    entered_email = True
                    self._sleep(4.0)
                    continue
                add_btn = find_text_center_in_xml(xml_text, "add another account")
                if add_btn is not None:
                    self._record(
                        result,
                        "ADD_GOOGLE_ACCOUNT",
                        f"Tapping 'Add another account' at {add_btn}.",
                    )
                    self.adb.visible_tap(*add_btn, hold_ms=200)
                    self._sleep(3.0)
                    continue

            # 3. Password screen (never log or screenshot password!)
            if ("enter your password" in lowered_xml or "show password" in lowered_xml) and not entered_password:
                if not password:
                    if not notified_2fa:
                        started_2fa_wait = self._clock()
                        notified_2fa = True
                        self._record(
                            result,
                            "WAITING_FOR_2FA",
                            f"Password requested for {masked_email}. Please enter your password "
                            "and complete any 2FA directly in BlueStacks.",
                            level=logging.WARNING,
                        )
                    self._sleep(2.0)
                    continue

                field = find_input_field_center_in_xml(xml_text)
                if field is not None:
                    self.adb.tap(*field)
                    self._sleep(0.5)
                self._record(
                    result,
                    "ENTER_PASSWORD",
                    f"Entering password in memory for {masked_email} (not logged/saved).",
                )
                self.adb.input_text(password)
                self._sleep(0.5)
                next_btn = find_text_center_in_xml(xml_text, "next", exact=True)
                if next_btn is not None:
                    self.adb.visible_tap(*next_btn, hold_ms=200)
                else:
                    self.adb.press_enter()
                entered_password = True
                self._sleep(3.0)
                continue

            # 4. Fresh email entry screen
            if not entered_email and find_input_field_center_in_xml(xml_text) is not None:
                field = find_input_field_center_in_xml(xml_text)
                if field is not None:
                    self.adb.tap(*field)
                    self._sleep(0.5)
                self._record(
                    result,
                    "ENTER_EMAIL",
                    f"Entering email {masked_email} into Google Sign-In.",
                )
                self.adb.input_text(email)
                self._sleep(0.5)
                next_btn = find_text_center_in_xml(xml_text, "next", exact=True)
                if next_btn is not None:
                    self.adb.visible_tap(*next_btn, hold_ms=200)
                else:
                    self.adb.press_enter()
                entered_email = True
                self._sleep(3.0)
                continue

            # 5. Google "I agree" / Terms acceptance button after password & 2FA
            agree_btn = find_text_center_in_xml(xml_text, "i agree", exact=True)
            if agree_btn is not None:
                self._record(result, "ACCEPT_TERMS", f"Tapping 'I agree' at {agree_btn}.")
                self.adb.visible_tap(*agree_btn, hold_ms=200)
                self._sleep(3.0)
                continue

            # If we already typed email/password and screen is unrecognized, wait for operator.
            if entered_email and not notified_2fa:
                started_2fa_wait = self._clock()
                notified_2fa = True
                self._record(
                    result,
                    "WAITING_FOR_2FA",
                    "Waiting for Google Sign-In / 2FA to finish in BlueStacks...",
                    level=logging.WARNING,
                )
            self._sleep(2.0)

        raise _HumanActionRequired("Timed out waiting for Google Sign-In / 2FA completion.")

    def _handle_onboarding_step(
        self, result: SwitchResult, screen: np.ndarray
    ) -> Optional[str]:
        """Handle brand-new Free Fire India onboarding screens cleanly.

        Returns:
            'acted' -> tapped an onboarding button (caller should re-poll)
            'wait_age' -> age verification shown (must pause for human!)
            None -> not a recognized onboarding screen
        """
        # 1. Age verification MUST stay human-in-the-loop (never auto-declared).
        if self.detector.match(screen, "onboarding/age_verification_header.png", threshold=0.80):
            return "wait_age"

        # 2. Nickname screen: pick a random nickname via dice icon (or suggested pill if taken), then LET'S GO!
        lets_go = self.detector.match(screen, "onboarding/lets_go_btn.png", threshold=0.80)
        if lets_go is not None:
            taken = self.detector.match(screen, "onboarding/nickname_taken_marker.png", threshold=0.80)
            if taken is not None:
                roi = screen[355:395, 900:1080]
                yellow = (roi[:, :, 2] > 200) & (roi[:, :, 1] > 180) & (roi[:, :, 0] < 100)
                ys, xs = np.where(yellow)
                if len(xs) > 0:
                    sx, sy = 900 + int(xs.mean()), 355 + int(ys.mean())
                    self._record(
                        result,
                        "ONBOARDING_NICKNAME",
                        f"Nickname taken; selecting suggested unique nickname at ({sx}, {sy}).",
                    )
                    self.adb.visible_tap(sx, sy, hold_ms=200)
                    self._sleep(1.2)
            else:
                dice = self.detector.match(screen, "onboarding/nickname_dice_btn.png", threshold=0.80)
                if dice is not None:
                    self._record(
                        result,
                        "ONBOARDING_NICKNAME",
                        f"Tapping random nickname dice icon at {dice.center}.",
                    )
                    self.adb.visible_tap(*dice.center, hold_ms=200)
                    self._sleep(1.2)
            self._record(
                result,
                "ONBOARDING_NICKNAME",
                f"Tapping LET'S GO! at {lets_go.center}.",
            )
            self.adb.visible_tap(*lets_go.center, hold_ms=200)
            self._sleep(3.5)
            return "acted"

        # 3. Experience choice: if START is already visible, tap START; else select Inexperienced card.
        start_btn = self.detector.match(screen, "onboarding/start_btn.png", threshold=0.80)
        if start_btn is not None:
            self._record(result, "ONBOARDING_START", f"Tapping START at {start_btn.center}.")
            self.adb.visible_tap(*start_btn.center, hold_ms=200)
            self._sleep(5.0)
            return "acted"

        inexp = self.detector.match(
            screen, "onboarding/experience_inexperienced_label.png", threshold=0.80
        )
        if inexp is not None:
            card_center = (inexp.center[0], max(100, inexp.center[1] - 120))
            self._record(
                result,
                "ONBOARDING_EXPERIENCE",
                f"Selecting 'Inexperienced' card at {card_center}.",
            )
            self.adb.visible_tap(*card_center, hold_ms=200)
            self._sleep(1.5)
            return "acted"

        # 4. Tutorial HINT dialog -> tap yellow QUIT to exit straight to Lobby.
        quit_btn = self.detector.match(screen, "onboarding/tutorial_quit_btn.png", threshold=0.80)
        if quit_btn is not None:
            self._record(result, "ONBOARDING_QUIT_TUTORIAL", f"Tapping QUIT at {quit_btn.center}.")
            self.adb.visible_tap(*quit_btn.center, hold_ms=200)
            self._sleep(5.0)
            return "acted"

        # 5. Tutorial INFORMATION overlay -> tap "Tap to close".
        tap_close = self.detector.match(screen, "onboarding/tutorial_tap_to_close.png", threshold=0.80)
        if tap_close is not None:
            self._record(
                result,
                "ONBOARDING_CLOSE_BANNER",
                f"Closing tutorial INFORMATION overlay at {tap_close.center}.",
            )
            self.adb.visible_tap(*tap_close.center, hold_ms=200)
            self._sleep(1.5)
            return "acted"

        # 6. Tutorial match exit door icon -> opens HINT QUIT dialog.
        tut_exit = self.detector.match(screen, "onboarding/tutorial_exit_btn.png", threshold=0.80)
        if tut_exit is not None:
            self._record(
                result,
                "ONBOARDING_EXIT_TUTORIAL",
                f"Tapping tutorial exit icon at {tut_exit.center}.",
            )
            self.adb.visible_tap(*tut_exit.center, hold_ms=200)
            self._sleep(2.0)
            return "acted"

        # 7. Tutorial match results screens (e.g. if eliminated or game resumed) -> CONTINUE / LOBBY.
        tut_continue = self.detector.match(
            screen, "onboarding/tutorial_continue_btn.png", threshold=0.80
        )
        if tut_continue is not None:
            self._record(
                result,
                "ONBOARDING_CONTINUE",
                f"Tapping tutorial results CONTINUE at {tut_continue.center}.",
            )
            self.adb.visible_tap(*tut_continue.center, hold_ms=200)
            self._sleep(4.0)
            return "acted"

        tut_lobby = self.detector.match(
            screen, "onboarding/tutorial_lobby_btn.png", threshold=0.80
        )
        if tut_lobby is not None:
            self._record(
                result,
                "ONBOARDING_LOBBY",
                f"Tapping tutorial results LOBBY at {tut_lobby.center}.",
            )
            self.adb.visible_tap(*tut_lobby.center, hold_ms=200)
            self._sleep(4.0)
            return "acted"

        # 8. Post-match reward / missions screen -> "Tap to Continue".
        tap_continue = self.detector.match(
            screen, "onboarding/tap_to_continue.png", threshold=0.80
        )
        if tap_continue is not None:
            self._record(
                result,
                "ONBOARDING_CONTINUE",
                f"Tapping 'Tap to Continue' at {tap_continue.center}.",
            )
            self.adb.visible_tap(*tap_continue.center, hold_ms=200)
            self._sleep(3.0)
            return "acted"

        return None

    def _enter_lobby_after_google(
        self,
        result: SwitchResult,
        matched_account: Optional[AccountConfig],
        email: str = "",
        wait_for_setup_timeout_sec: float = 300.0,
        continue_event: Optional[threading.Event] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        deadline = self._clock() + max(self.config.action_timeout_sec, wait_for_setup_timeout_sec)
        popup_taps = 0
        unknown_streak = 0
        waiting_for_setup = False
        while self._clock() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise _CancelledError("Fresh login cancelled by operator.")
            if continue_event is not None and continue_event.is_set():
                continue_event.clear()
                unknown_streak = 0
            if not self.adb.is_app_running(self.config.app_package):
                self.adb.launch_app(self.config.app_package)
                self._sleep(4.0)
                continue
            fg = self.adb.get_foreground_package()
            if fg == self.config.app_package and self.adb.get_app_window_mode(self.config.app_package) == "freeform":
                if self._ensure_fullscreen(result):
                    continue
                self._sleep(1.5)
                continue
            screen, state, match = self._capture_state()
            if state == ScreenState.TAP_TO_BEGIN:
                unknown_streak = 0
                waiting_for_setup = False
                self._record(result, "ENTER_LOBBY", "Tapping center to enter Lobby.")
                self.adb.tap(*_CENTER_TAP)
                self._sleep(4.0)
                continue
            if state == ScreenState.POPUP:
                unknown_streak = 0
                popup_taps += 1
                if popup_taps > 10:
                    result.error = "Too many popups after fresh login."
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
                self._record(result, "LOBBY_REACHED", "Reached Free Fire Lobby.")
                if matched_account is not None:
                    verified = self._verify_active_account(result, matched_account, screen)
                    if verified is False:
                        result.error = (
                            f"Active account in Lobby did not match '{matched_account.label}'."
                        )
                        return False
                    result.verified_account = bool(verified)
                elif email:
                    # Auto-save newly logged-in Google account to local accounts.json (no password!).
                    try:
                        saved = save_account_if_missing(self.config.accounts_config_path, email)
                        result.account_id = saved.id
                        result.account_label = saved.label
                        self._record(
                            result,
                            "ACCOUNT_SAVED",
                            f"Saved new account '{saved.label}' ({mask_email(email)}) to local accounts.json.",
                        )
                        captured = self._capture_marker_from_lobby(saved, screen)
                        if captured:
                            self._record(
                                result,
                                "MARKER_CAPTURED",
                                f"Captured nickname marker for '{saved.label}'.",
                            )
                            result.verified_account = True
                        else:
                            result.verified_account = False
                    except Exception as exc:
                        self._record(
                            result,
                            "ACCOUNT_SAVE_SKIPPED",
                            f"Could not auto-save new account: {exc}",
                            level=logging.WARNING,
                        )
                        result.verified_account = False
                else:
                    result.verified_account = False
                return True

            # Handle brand-new Free Fire India onboarding screens automatically
            # (pausing only at age verification!).
            ob_action = self._handle_onboarding_step(result, screen)
            if ob_action == "acted":
                unknown_streak = 0
                waiting_for_setup = False
                continue
            if ob_action == "wait_age":
                unknown_streak = 0
                if not waiting_for_setup:
                    waiting_for_setup = True
                    self._record(
                        result,
                        "WAITING_FOR_2FA",
                        "Free Fire age verification is on screen. Please select your age "
                        "directly in BlueStacks — automation will continue automatically.",
                        level=logging.WARNING,
                    )
                self._sleep(2.0)
                continue

            unknown_streak += 1
            if unknown_streak >= 6 and not waiting_for_setup:
                waiting_for_setup = True
                self._record(
                    result,
                    "WAITING_FOR_2FA",
                    "New Free Fire account setup (nickname/tutorial) detected or still loading. "
                    "Please finish it in BlueStacks — waiting automatically until Lobby opens.",
                    level=logging.WARNING,
                )
            self._sleep(self.config.poll_interval_sec)
        return False

    def _capture_marker_from_lobby(
        self, account: AccountConfig, lobby_screen: np.ndarray
    ) -> bool:
        """Briefly open Settings to crop the nickname marker PNG for a newly added account."""
        gear = self.detector.match(lobby_screen, "lobby/settings_icon.png", threshold=0.80)
        self.adb.visible_tap(*(gear.center if gear else (1208, 30)), hold_ms=200)
        self._sleep(1.5)
        settings_screen = self.adb.screenshot()
        state, _ = self.detector.detect_state(
            settings_screen, self.adb.get_foreground_package()
        )
        if state != ScreenState.SETTINGS:
            return False
        marker = settings_screen[652:684, 22:118]
        out_dir = self.config.project_root / "config" / "markers"
        out_dir.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(str(out_dir / f"{account.id}_settings.png"), marker)
        self.adb.tap(*_SETTINGS_CLOSE_X)
        self._sleep(1.0)
        return True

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
            except (_HumanActionRequired, _CancelledError):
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

    def _ensure_logged_out(
        self,
        result: SwitchResult,
        attempt: int,
        continue_event: Optional[threading.Event] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        if attempt > 1:
            self._sleep(2.0)

        interactive = continue_event is not None or cancel_event is not None
        deadline = self._clock() + (300.0 if interactive else self.config.action_timeout_sec)
        unknown_streak = 0
        popup_taps = 0
        just_tapped_logout = False
        paused_for_human = False

        while self._clock() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise _CancelledError("Cancelled by operator while waiting on unknown screen.")
            if continue_event is not None and continue_event.is_set():
                continue_event.clear()
                unknown_streak = 0
                paused_for_human = False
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
                just_tapped_logout = False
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
                just_tapped_logout = False
                target = match.center if match else (634, 465)
                self._record(result, "LOGOUT_CONFIRM", f"Confirming LOG OUT dialog at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(3.5)
                continue

            if state == ScreenState.SETTINGS:
                target = match.center if match else (151, 666)
                self._record(result, "SETTINGS_LOGOUT", f"Tapping logout icon in Settings at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                just_tapped_logout = True
                self._sleep(2.0)
                continue

            if state == ScreenState.LOBBY:
                just_tapped_logout = False
                target = match.center if match else (1208, 30)
                self._record(result, "OPEN_SETTINGS", f"Opening Settings to log out at {target}.")
                self.adb.visible_tap(*target, hold_ms=200)
                self._sleep(1.5)
                continue

            if state == ScreenState.POPUP:
                # Don't accidentally click the X on the LOG OUT confirm dialog while it animates in.
                if just_tapped_logout:
                    just_tapped_logout = False
                    self._sleep(1.0)
                    continue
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
            if interactive and unknown_streak >= 8:
                if not paused_for_human:
                    paused_for_human = True
                    self._record(
                        result,
                        "WAITING_FOR_2FA",
                        "Unrecognized screen during logout. Please handle it in BlueStacks — "
                        "automation will auto-resume when a known screen appears, or click Continue/Cancel.",
                        level=logging.WARNING,
                    )
                self._sleep(1.5)
            elif unknown_streak >= 16:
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
        self,
        result: SwitchResult,
        account: AccountConfig,
        attempt: int,
        continue_event: Optional[threading.Event] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        if attempt > 1:
            # Safety guarantee: even on login retries, make sure we are logged out first.
            if not self._ensure_logged_out(
                result, attempt, continue_event=continue_event, cancel_event=cancel_event
            ):
                return False

        interactive = continue_event is not None or cancel_event is not None
        deadline = self._clock() + (300.0 if interactive else self.config.action_timeout_sec)
        picked_account = False
        tapped_begin = False
        popup_taps = 0
        unknown_streak = 0
        post_pick_login_streak = 0
        paused_for_human = False

        while self._clock() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                raise _CancelledError("Cancelled by operator while waiting on unknown screen.")
            if continue_event is not None and continue_event.is_set():
                continue_event.clear()
                unknown_streak = 0
                paused_for_human = False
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
            if interactive and unknown_streak >= 8:
                if not paused_for_human:
                    paused_for_human = True
                    self._record(
                        result,
                        "WAITING_FOR_2FA",
                        "Unrecognized screen during login. Please handle it in BlueStacks — "
                        "automation will auto-resume when a known screen appears, or click Continue/Cancel.",
                        level=logging.WARNING,
                    )
                self._sleep(1.5)
                continue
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
