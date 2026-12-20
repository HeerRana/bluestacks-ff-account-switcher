from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

import cv2
import numpy as np
import pytest

from src.account_switcher import AccountSwitcher, SwitchStatus
from src.adb_client import AdbError
from src.config import AccountConfig, AppConfig
from src.lock import SwitcherLock
from src.logger import setup_logger
from src.screen_detector import MatchResult, ScreenState


class FakeAdb:
    """In-memory fake ADB client driving scripted screen transitions."""

    def __init__(
        self,
        states: List[Tuple[ScreenState, str]],
        running: bool = True,
        running_sequence: List[bool] | None = None,
        xml_coords: dict[str, Tuple[int, int]] | None = None,
        xml_text: str = "<hierarchy/>",
        settings_match_marker: np.ndarray | None = None,
    ) -> None:
        self.states = list(states)
        self.state_idx = 0
        self.running = running
        self.running_sequence = list(running_sequence or [])
        self.xml_coords = xml_coords or {}
        self.xml_text = xml_text
        self.settings_match_marker = settings_match_marker
        self.taps: List[Tuple[int, int]] = []
        self.backs = 0
        self.launches = 0
        self.force_stops = 0
        self.connected = True

    def ensure_connected(self) -> None:
        if not self.connected:
            raise AdbError("Disconnected")

    def verify_resolution(self, expected_width: int, expected_height: int) -> None:
        return None

    def is_app_running(self, package: str) -> bool:
        if self.running_sequence:
            val = self.running_sequence.pop(0)
            self.running = val
            return val
        return self.running

    def get_foreground_package(self) -> str:
        _, fg = self._peek_state()
        return fg

    def get_app_window_mode(self, package: str) -> str | None:
        return getattr(self, "window_mode", "fullscreen")

    def launch_app(self, package: str) -> None:
        self.launches += 1
        self.running = True

    def force_stop_app(self, package: str) -> None:
        self.force_stops += 1
        self.running = False

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def visible_tap(self, x: int, y: int, hold_ms: int = 350) -> None:
        self.taps.append((x, y))

    def press_back(self) -> None:
        self.backs += 1

    def screenshot(self) -> np.ndarray:
        state, _ = self._advance_state()
        img = np.zeros((720, 1280, 3), dtype=np.uint8)
        # Encode index in pixel [0, 0, 0] and state marker inside image if needed.
        img[0, 0, 0] = self.state_idx % 255
        if state == ScreenState.SETTINGS and self.settings_match_marker is not None:
            mh, mw = self.settings_match_marker.shape[:2]
            img[652 : 652 + mh, 22 : 22 + mw] = self.settings_match_marker
        return img

    def find_text_center(self, target_text: str, exact: bool = False):
        return self.xml_coords.get(target_text)

    def dump_ui_xml(self) -> str:
        return self.xml_text

    def wait_seconds(self, seconds: float) -> None:
        return None

    def _peek_state(self) -> Tuple[ScreenState, str]:
        idx = min(self.state_idx, len(self.states) - 1)
        return self.states[idx]

    def _advance_state(self) -> Tuple[ScreenState, str]:
        idx = min(self.state_idx, len(self.states) - 1)
        current = self.states[idx]
        self.last_state = current[0]
        if self.state_idx < len(self.states) - 1:
            self.state_idx += 1
        return current


class FakeDetector:
    """Detector returning scripted states matching FakeAdb's sequence."""

    def __init__(self, adb: FakeAdb) -> None:
        self.adb = adb

    def detect_state(self, screen: np.ndarray, foreground_package=None):
        state = getattr(self.adb, "last_state", ScreenState.UNKNOWN)
        if state == ScreenState.UNKNOWN:
            return (state, None)
        return (
            state,
            MatchResult(name=f"fake/{state.value}.png", score=0.99, center=(100, 100), box=(80, 80, 40, 40)),
        )

    def match(self, screen: np.ndarray, relative_path: str, threshold=None, roi=None):
        if relative_path == "lobby/settings_icon.png":
            return MatchResult(name=relative_path, score=0.99, center=(1208, 30), box=(1190, 12, 36, 36))
        return None


def _make_config(tmp_path: Path, max_retries: int = 2) -> AppConfig:
    accounts = [
        AccountConfig(id="account_1", label="Acc1", provider="google", email="a1@example.com", nickname="One"),
        AccountConfig(id="account_2", label="Acc2", provider="google", email="a2@example.com", nickname="Two"),
    ]
    return AppConfig(
        project_root=tmp_path,
        adb_path="adb",
        adb_serial="127.0.0.1:6610",
        app_package="com.garena.game.ffi",
        expected_width=1280,
        expected_height=720,
        max_retries=max_retries,
        action_timeout_sec=10.0,
        poll_interval_sec=0.1,
        accounts_config_path=tmp_path / "accounts.json",
        templates_dir=tmp_path / "templates",
        logs_dir=tmp_path / "logs",
        lock_file=tmp_path / "logs" / "switcher.lock",
        web_host="127.0.0.1",
        web_port=5000,
        save_debug_screenshots=False,
        accounts=accounts,
    )


def _create_marker(tmp_path: Path, account_id: str) -> np.ndarray:
    marker_dir = tmp_path / "config" / "markers"
    marker_dir.mkdir(parents=True, exist_ok=True)
    marker = np.full((24, 80, 3), 20, dtype=np.uint8)
    cv2.putText(marker, account_id, (2, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
    cv2.imwrite(str(marker_dir / f"{account_id}_settings.png"), marker)
    return marker


def _build_switcher(tmp_path: Path, adb: FakeAdb, max_retries: int = 2) -> AccountSwitcher:
    cfg = _make_config(tmp_path, max_retries=max_retries)
    logger = setup_logger(cfg.logs_dir, name=f"test_{id(adb)}")
    clock_state = {"t": 0.0}

    def fake_clock() -> float:
        clock_state["t"] += 0.2
        return clock_state["t"]

    return AccountSwitcher(
        config=cfg,
        adb=adb,
        detector=FakeDetector(adb),
        logger=logger,
        clock=fake_clock,
        sleep_fn=lambda _: None,
    )


def test_switch_from_other_account_logs_out_then_logs_in(tmp_path: Path) -> None:
    marker = _create_marker(tmp_path, "account_2")
    adb = FakeAdb(
        states=[
            (ScreenState.LOBBY, "com.garena.game.ffi"),
            (ScreenState.SETTINGS, "com.garena.game.ffi"),
            (ScreenState.LOGOUT_CONFIRM, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.LOBBY, "com.garena.game.ffi"),
            (ScreenState.SETTINGS, "com.garena.game.ffi"),   # verify marker check
        ],
        xml_coords={"a2@example.com": (500, 450)},
        settings_match_marker=marker,
    )
    res = _build_switcher(tmp_path, adb).switch_account("account_2")
    assert res.status == SwitchStatus.SUCCESS
    assert res.logged_out_first is True
    assert res.verified_account is True
    assert (500, 450) in adb.taps


def test_same_account_still_logs_out_first(tmp_path: Path) -> None:
    marker = _create_marker(tmp_path, "account_1")
    adb = FakeAdb(
        states=[
            (ScreenState.LOBBY, "com.garena.game.ffi"),
            (ScreenState.SETTINGS, "com.garena.game.ffi"),
            (ScreenState.LOGOUT_CONFIRM, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.LOBBY, "com.garena.game.ffi"),
            (ScreenState.SETTINGS, "com.garena.game.ffi"),
        ],
        xml_coords={"a1@example.com": (500, 350)},
        settings_match_marker=marker,
    )
    res = _build_switcher(tmp_path, adb).switch_account("account_1")
    assert res.status == SwitchStatus.SUCCESS
    assert res.logged_out_first is True
    assert any("SETTINGS_LOGOUT" in s for s in res.steps)
    assert any("LOGOUT_CONFIRM" in s for s in res.steps)


def test_expired_or_already_on_login_screen(tmp_path: Path) -> None:
    adb = FakeAdb(
        states=[
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.LOBBY, "com.garena.game.ffi"),
        ],
        xml_coords={"a1@example.com": (500, 350)},
    )
    res = _build_switcher(tmp_path, adb).switch_account("account_1")
    assert res.status == SwitchStatus.SUCCESS
    assert res.logged_out_first is True
    assert res.verified_account is False  # no marker file created in this test


def test_interrupted_on_prelobby_and_popups_recovers(tmp_path: Path) -> None:
    adb = FakeAdb(
        states=[
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.POPUP, "com.garena.game.ffi"),
            (ScreenState.POPUP, "com.garena.game.ffi"),
            (ScreenState.LOBBY, "com.garena.game.ffi"),
        ],
        xml_coords={"a1@example.com": (500, 350)},
    )
    res = _build_switcher(tmp_path, adb).switch_account("account_1")
    assert res.status == SwitchStatus.SUCCESS
    assert any("PRELOBBY_LOGOUT" in s for s in res.steps)
    assert any("DISMISS_POPUP" in s for s in res.steps)


def test_game_closed_launches_and_succeeds(tmp_path: Path) -> None:
    adb = FakeAdb(
        states=[
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.LOBBY, "com.garena.game.ffi"),
        ],
        running=False,
        running_sequence=[False, True, True, True, True, True, True, True, True],
        xml_coords={"a2@example.com": (500, 450)},
    )
    res = _build_switcher(tmp_path, adb).switch_account("account_2")
    assert res.status == SwitchStatus.SUCCESS
    assert adb.launches >= 1


def test_logout_failure_retries_limited_times_then_fails(tmp_path: Path) -> None:
    adb = FakeAdb(states=[(ScreenState.UNKNOWN, "com.garena.game.ffi")])
    res = _build_switcher(tmp_path, adb, max_retries=1).switch_account("account_1")
    assert res.status == SwitchStatus.FAILED
    assert res.logged_out_first is False
    assert res.attempts == 2  # initial try + 1 retry
    assert adb.force_stops >= 1


def test_missing_google_account_requests_human_action(tmp_path: Path) -> None:
    adb = FakeAdb(
        states=[
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
        ],
        xml_coords={},  # requested email not present in Google picker
    )
    res = _build_switcher(tmp_path, adb).switch_account("account_1")
    assert res.status == SwitchStatus.NEEDS_HUMAN_ACTION
    assert "not found" in res.error.lower()


def test_marker_mismatch_fails_after_retries(tmp_path: Path) -> None:
    _create_marker(tmp_path, "account_2")
    wrong_marker = np.full((24, 80, 3), 20, dtype=np.uint8)
    cv2.putText(wrong_marker, "WRONG", (2, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (255, 255, 255), 1)
    adb = FakeAdb(
        states=[
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.LOBBY, "com.garena.game.ffi"),
            (ScreenState.SETTINGS, "com.garena.game.ffi"),
        ],
        xml_coords={"a2@example.com": (500, 450)},
        settings_match_marker=wrong_marker,
    )
    res = _build_switcher(tmp_path, adb, max_retries=0).switch_account("account_2")
    assert res.status == SwitchStatus.FAILED
    assert "did not match" in res.error.lower()


def test_open_more_never_clicks_facebook_button(tmp_path: Path) -> None:
    """Regression: even if detect_state matched facebook_btn with a higher score,
    OPEN_MORE must explicitly match and tap login/more_btn.png."""

    class _FacebookWinnerDetector(FakeDetector):
        def detect_state(self, screen: np.ndarray, foreground_package=None):
            state, match = super().detect_state(screen, foreground_package)
            if state == ScreenState.LOGIN:
                return (
                    state,
                    MatchResult(
                        name="login/facebook_btn.png",
                        score=1.0,
                        center=(640, 549),  # Facebook button!
                        box=(485, 529, 310, 40),
                    ),
                )
            return state, match

        def match(self, screen: np.ndarray, relative_path: str, threshold=None, roi=None):
            if relative_path == "login/more_btn.png":
                return MatchResult(
                    name=relative_path,
                    score=0.99,
                    center=(737, 640),  # More button!
                    box=(670, 621, 135, 38),
                )
            if relative_path == "login/google_btn.png":
                return MatchResult(
                    name=relative_path,
                    score=0.99,
                    center=(639, 345),
                    box=(477, 328, 325, 35),
                )
            return super().match(screen, relative_path, threshold=threshold, roi=roi)

    adb = FakeAdb(
        states=[
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.LOBBY, "com.garena.game.ffi"),
        ],
        xml_coords={"a2@example.com": (500, 450)},
    )
    switcher = _build_switcher(tmp_path, adb)
    switcher.detector = _FacebookWinnerDetector(adb)
    res = switcher.switch_account("account_2")
    assert res.status == SwitchStatus.SUCCESS
    assert (737, 640) in adb.taps
    assert (640, 549) not in adb.taps


def test_freeform_window_auto_switches_to_fullscreen(tmp_path: Path) -> None:
    """When BlueStacks Polaris launches Free Fire in mode=freeform,
    switcher opens the window menu and taps 'Full screen' automatically."""

    class _FullscreenDetector(FakeDetector):
        def match(self, screen: np.ndarray, relative_path: str, threshold=None, roi=None):
            if relative_path == "system/maximize_btn.png":
                return MatchResult(
                    name=relative_path, score=0.99, center=(1027, 122), box=(1012, 108, 30, 30)
                )
            if relative_path == "system/fullscreen_option.png":
                # Simulate Android switching to fullscreen right after menu click
                self.adb.window_mode = "fullscreen"
                return MatchResult(
                    name=relative_path, score=0.99, center=(1015, 198), box=(940, 180, 150, 36)
                )
            return super().match(screen, relative_path, threshold=threshold, roi=roi)

    adb = FakeAdb(
        states=[
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN, "com.garena.game.ffi"),
            (ScreenState.LOGIN_MORE, "com.garena.game.ffi"),
            (ScreenState.GOOGLE_PICKER, "com.google.android.gms"),
            (ScreenState.TAP_TO_BEGIN, "com.garena.game.ffi"),
            (ScreenState.LOBBY, "com.garena.game.ffi"),
        ],
        xml_coords={"a1@example.com": (500, 350)},
    )
    adb.window_mode = "freeform"
    switcher = _build_switcher(tmp_path, adb)
    switcher.detector = _FullscreenDetector(adb)
    res = switcher.switch_account("account_1")
    assert res.status == SwitchStatus.SUCCESS
    assert (1027, 122) in adb.taps
    assert (1015, 198) in adb.taps
    assert any("FULLSCREEN_VERIFIED" in s for s in res.steps)


def test_lock_busy_returns_busy_status(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    existing_lock = SwitcherLock(cfg.lock_file)
    existing_lock.acquire()
    try:
        adb = FakeAdb(states=[(ScreenState.LOGIN, "com.garena.game.ffi")])
        res = _build_switcher(tmp_path, adb).switch_account("account_1")
        assert res.status == SwitchStatus.BUSY
        assert adb.taps == []
    finally:
        existing_lock.release()
