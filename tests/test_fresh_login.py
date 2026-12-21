from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import List, Tuple

import numpy as np

from src.account_switcher import AccountSwitcher, SwitchResult, SwitchStatus
from src.adb_client import (
    escape_android_input_text,
    find_first_email_node_center,
    find_input_field_center_in_xml,
    is_google_2fa_or_verification,
)
from src.config import AccountConfig, AppConfig, save_account_if_missing
from src.logger import setup_logger
from src.screen_detector import MatchResult, ScreenState
from src.web_app import create_app


def _make_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        project_root=tmp_path,
        adb_path="adb",
        adb_serial="127.0.0.1:6610",
        app_package="com.garena.game.ffi",
        expected_width=1280,
        expected_height=720,
        max_retries=1,
        action_timeout_sec=15.0,
        poll_interval_sec=0.1,
        accounts_config_path=tmp_path / "accounts.json",
        templates_dir=tmp_path / "templates",
        logs_dir=tmp_path / "logs",
        lock_file=tmp_path / "logs" / "switcher.lock",
        web_host="127.0.0.1",
        web_port=5000,
        save_debug_screenshots=False,
        accounts=[
            AccountConfig(
                id="account_1",
                label="One",
                provider="google",
                email="saved.one@example.com",
                nickname="One",
            )
        ],
    )


class _FreshFakeAdb:
    def __init__(self, steps: List[Tuple[str, ScreenState, str]]) -> None:
        """Each step is (foreground_pkg, screen_state, ui_xml)."""
        self.steps = list(steps)
        self.idx = 0
        self.typed: List[str] = []
        self.taps: List[Tuple[int, int]] = []
        self.removed_calls = 0

    def ensure_connected(self) -> None:
        return None

    def verify_resolution(self, w: int, h: int) -> None:
        return None

    def is_app_running(self, package: str) -> bool:
        return True

    def get_app_window_mode(self, package: str) -> str:
        return "fullscreen"

    def launch_app(self, package: str) -> None:
        return None

    def force_stop_app(self, package: str) -> None:
        return None

    def get_foreground_package(self) -> str:
        fg, _, _ = self.steps[min(self.idx, len(self.steps) - 1)]
        return fg

    def screenshot(self) -> np.ndarray:
        return np.zeros((720, 1280, 3), dtype=np.uint8)

    def dump_ui_xml(self) -> str:
        _, _, xml = self.steps[min(self.idx, len(self.steps) - 1)]
        if self.idx < len(self.steps) - 1:
            self.idx += 1
        return xml

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def visible_tap(self, x: int, y: int, hold_ms: int = 350) -> None:
        self.taps.append((x, y))

    def input_text(self, text: str) -> None:
        self.typed.append(text)

    def press_enter(self) -> None:
        return None

    def press_back(self) -> None:
        return None

    def remove_google_accounts(self) -> int:
        self.removed_calls += 1
        return 1

    def wait_seconds(self, seconds: float) -> None:
        return None


class _FreshFakeDetector:
    def __init__(self, adb: _FreshFakeAdb) -> None:
        self.adb = adb

    def detect_state(self, screen: np.ndarray, foreground_package=None):
        _, state, _ = self.adb.steps[min(self.adb.idx, len(self.adb.steps) - 1)]
        if self.adb.idx < len(self.adb.steps) - 1 and foreground_package != "com.google.android.gms":
            self.adb.idx += 1
        return (
            state,
            MatchResult(name=f"fake/{state.value}.png", score=0.99, center=(100, 100), box=(80, 80, 40, 40)),
        )

    def match(self, screen: np.ndarray, relative_path: str, threshold=None, roi=None):
        if relative_path.startswith("onboarding/"):
            return None
        return MatchResult(name=relative_path, score=0.99, center=(600, 500), box=(580, 480, 40, 40))


def test_escape_android_input_text() -> None:
    assert escape_android_input_text("abc def") == "abc%sdef"
    assert escape_android_input_text("P@ss$w&rd!") == r"P@ss\$w\&rd\!"


def test_xml_helpers_and_2fa_detection() -> None:
    xml_email = (
        '<hierarchy>'
        '<node class="android.widget.EditText" enabled="true" bounds="[100,200][500,260]" />'
        '<node text="player.new@example.com" bounds="[100,300][500,350]" />'
        '</hierarchy>'
    )
    assert find_input_field_center_in_xml(xml_email) == (300, 230)
    assert find_first_email_node_center(xml_email) == (300, 325)
    assert is_google_2fa_or_verification('<node text="2-Step Verification" />') is True
    assert is_google_2fa_or_verification('<node text="Enter the code sent to your phone" />') is True
    assert is_google_2fa_or_verification('<node text="Sign in with your Google Account" />') is False


def test_fresh_login_with_password_and_2fa_auto_resume(tmp_path: Path) -> None:
    email_xml = (
        '<hierarchy>'
        '<node text="Sign in" />'
        '<node class="android.widget.EditText" enabled="true" bounds="[100,200][500,260]" />'
        '<node text="Next" bounds="[400,400][520,450]" />'
        '</hierarchy>'
    )
    pass_xml = (
        '<hierarchy>'
        '<node text="Enter your password" />'
        '<node class="android.widget.EditText" enabled="true" bounds="[100,200][500,260]" />'
        '<node text="Next" bounds="[400,400][520,450]" />'
        '</hierarchy>'
    )
    twofa_xml = '<hierarchy><node text="2-Step Verification: Tap Yes on your phone" /></hierarchy>'

    adb = _FreshFakeAdb(
        [
            ("com.garena.game.ffi", ScreenState.LOGIN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.LOGIN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.LOGIN_MORE, "<hierarchy/>"),
            ("com.google.android.gms", ScreenState.GOOGLE_PICKER, email_xml),
            ("com.google.android.gms", ScreenState.GOOGLE_PICKER, pass_xml),
            ("com.google.android.gms", ScreenState.GOOGLE_PICKER, twofa_xml),
            ("com.garena.game.ffi", ScreenState.TAP_TO_BEGIN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.LOBBY, "<hierarchy/>"),
        ]
    )
    cfg = _make_config(tmp_path)
    phases: List[str] = []
    switcher = AccountSwitcher(
        config=cfg,
        adb=adb,
        detector=_FreshFakeDetector(adb),
        logger=setup_logger(cfg.logs_dir, name="test_fresh_2fa"),
        progress_callback=lambda phase, _msg: phases.append(phase),
        sleep_fn=lambda _: None,
    )
    secret_pw = "Super$ecret!99"
    res = switcher.fresh_login(
        email="new.player99@example.com",
        password=secret_pw,
        remove_old_accounts=True,
    )
    assert res.status == SwitchStatus.SUCCESS
    assert res.logged_out_first is True
    assert adb.removed_calls == 1
    assert adb.typed == ["new.player99@example.com", secret_pw]
    assert "WAITING_FOR_2FA" in phases
    # Ensure secret password never leaked into result JSON or step logs.
    joined = " ".join(res.steps) + str(res.to_dict())
    assert secret_pw not in joined
    assert "new.player99@example.com" not in joined


def test_fresh_login_waits_for_new_account_nickname_setup(tmp_path: Path) -> None:
    adb = _FreshFakeAdb(
        [
            ("com.garena.game.ffi", ScreenState.LOGIN, "<hierarchy/>"),
            ("com.google.android.gms", ScreenState.GOOGLE_PICKER, '<hierarchy><node text="Choose an account" /><node text="brand.new@example.com" bounds="[100,200][400,260]" /></hierarchy>'),
            ("com.garena.game.ffi", ScreenState.TAP_TO_BEGIN, "<hierarchy/>"),
            # Simulate brand-new Free Fire account showing nickname/tutorial screens (UNKNOWN)
            ("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>"),
            ("com.garena.game.ffi", ScreenState.LOBBY, "<hierarchy/>"),
        ]
    )
    cfg = _make_config(tmp_path)
    phases: List[str] = []
    switcher = AccountSwitcher(
        config=cfg,
        adb=adb,
        detector=_FreshFakeDetector(adb),
        logger=setup_logger(cfg.logs_dir, name="test_fresh_nickname"),
        progress_callback=lambda phase, _msg: phases.append(phase),
        sleep_fn=lambda _: None,
    )
    res = switcher.fresh_login(email="brand.new@example.com")
    assert res.status == SwitchStatus.SUCCESS
    assert "WAITING_FOR_2FA" in phases


def test_fresh_login_cancel_during_2fa(tmp_path: Path) -> None:
    twofa_xml = '<hierarchy><node text="Verify it\'s you" /></hierarchy>'
    adb = _FreshFakeAdb(
        [
            ("com.garena.game.ffi", ScreenState.LOGIN, "<hierarchy/>"),
            ("com.google.android.gms", ScreenState.GOOGLE_PICKER, twofa_xml),
        ]
    )
    cancel_event = threading.Event()
    cfg = _make_config(tmp_path)

    def cancel_on_2fa(phase: str, _msg: str) -> None:
        if phase == "WAITING_FOR_2FA":
            cancel_event.set()

    switcher = AccountSwitcher(
        config=cfg,
        adb=adb,
        detector=_FreshFakeDetector(adb),
        logger=setup_logger(cfg.logs_dir, name="test_fresh_cancel"),
        progress_callback=cancel_on_2fa,
        sleep_fn=lambda _: None,
    )
    res = switcher.fresh_login(
        email="new.player99@example.com",
        cancel_event=cancel_event,
    )
    assert res.status == SwitchStatus.CANCELLED


def test_web_api_login_validation_and_redaction(tmp_path: Path) -> None:
    class _StubFreshSwitcher:
        def __init__(self, on_progress) -> None:
            self._on_progress = on_progress

        def fresh_login(self, email, password=None, remove_old_accounts=False, continue_event=None, cancel_event=None):
            self._on_progress("WAITING_FOR_2FA", f"Waiting for {email}")
            return SwitchResult(
                status=SwitchStatus.SUCCESS,
                account_id="dynamic",
                account_label="ne***99@example.com",
                logged_out_first=True,
                verified_account=False,
            )

    app = create_app(_make_config(tmp_path), switcher_factory=lambda cb: _StubFreshSwitcher(cb))
    client = app.test_client()

    bad = client.post("/api/login", json={"email": "not-an-email"})
    assert bad.status_code == 400

    secret_pw = "MyTopSecret#2026"
    ok = client.post(
        "/api/login",
        json={"email": "new.player99@example.com", "password": secret_pw, "remove_old_accounts": False},
    )
    assert ok.status_code == 202

    for _ in range(20):
        status = client.get("/api/status").get_json()
        if not status["running"]:
            break
        time.sleep(0.05)

    assert status["phase"] == "SUCCESS"
    text_dump = str(status)
    assert secret_pw not in text_dump
    assert "new.player99@example.com" not in text_dump
    assert "ne***99@example.com" in text_dump

    assert client.post("/api/continue").status_code == 200
    assert client.post("/api/cancel").status_code == 200


def test_save_account_if_missing_avoids_duplicates(tmp_path: Path) -> None:
    acc_file = tmp_path / "accounts.json"
    a1 = save_account_if_missing(acc_file, "player.one11@example.com")
    a2 = save_account_if_missing(acc_file, "PLAYER.ONE11@example.com")
    a3 = save_account_if_missing(acc_file, "player.two22@example.com")
    assert a1.id == "account_1"
    assert a2.id == "account_1"
    assert a3.id == "account_2"
    raw = acc_file.read_text(encoding="utf-8")
    assert "password" not in raw.lower()


def test_interactive_switch_pauses_on_unknown_and_resumes(tmp_path: Path) -> None:
    unknown_seq = [("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>")] * 9 + [
        ("com.garena.game.ffi", ScreenState.LOGIN, "<hierarchy/>"),
        ("com.garena.game.ffi", ScreenState.LOGIN, "<hierarchy/>"),
        ("com.garena.game.ffi", ScreenState.LOGIN_MORE, "<hierarchy/>"),
        ("com.google.android.gms", ScreenState.GOOGLE_PICKER, '<hierarchy><node text="saved.one@example.com" bounds="[100,200][400,260]" /></hierarchy>'),
        ("com.garena.game.ffi", ScreenState.TAP_TO_BEGIN, "<hierarchy/>"),
        ("com.garena.game.ffi", ScreenState.LOBBY, "<hierarchy/>"),
    ]
    adb = _FreshFakeAdb(unknown_seq)
    adb.find_text_center = lambda text, exact=False: (250, 230)
    cfg = _make_config(tmp_path)
    phases: List[str] = []
    switcher = AccountSwitcher(
        config=cfg,
        adb=adb,
        detector=_FreshFakeDetector(adb),
        logger=setup_logger(cfg.logs_dir, name="test_interactive_unknown"),
        progress_callback=lambda phase, _msg: phases.append(phase),
        sleep_fn=lambda _: None,
    )
    res = switcher.switch_account(
        "account_1",
        continue_event=threading.Event(),
        cancel_event=threading.Event(),
    )
    assert res.status == SwitchStatus.SUCCESS
    assert "WAITING_FOR_2FA" in phases


def test_find_email_with_scroll_handles_android16_settings() -> None:
    from src.adb_client import AdbClient

    pages = [
        '<hierarchy><node text="Preferred service" bounds="[215,415][500,444]" /></hierarchy>',
        '<hierarchy><node text="pl***01@example.com" bounds="[305,374][586,407]" /></hierarchy>',
    ]
    client = AdbClient("adb", "127.0.0.1:6610")
    swipes = []
    client.dump_ui_xml = lambda: pages.pop(0)  # type: ignore[method-assign]
    client.swipe = lambda *args: swipes.append(args)  # type: ignore[method-assign]
    client.wait_seconds = lambda _: None  # type: ignore[method-assign]

    pos = client._find_email_with_scroll(max_scrolls=3)
    assert pos == (445, 390)
    assert len(swipes) == 1


def test_onboarding_automates_all_except_age_verification(tmp_path: Path) -> None:
    """Verify onboarding clicks dice+LET'S GO, Inexperienced, START, pauses at age,
    then closes tutorial banner, exits, and taps QUIT."""

    class _OnboardingDetector(_FreshFakeDetector):
        def __init__(self, adb: _FreshFakeAdb) -> None:
            super().__init__(adb)
            self.step = 0

        def match(self, screen: np.ndarray, relative_path: str, threshold=None, roi=None):
            mapping = {
                0: {"onboarding/lets_go_btn.png": (849, 555), "onboarding/nickname_dice_btn.png": (1038, 316)},
                1: {"onboarding/experience_inexperienced_label.png": (250, 519)},
                2: {"onboarding/start_btn.png": (638, 641)},
                3: {"onboarding/age_verification_header.png": (442, 163)},
                4: {"onboarding/tutorial_tap_to_close.png": (640, 585)},
                5: {"onboarding/tutorial_exit_btn.png": (932, 94)},
                6: {"onboarding/tutorial_quit_btn.png": (1124, 450)},
            }
            pos = mapping.get(self.step, {}).get(relative_path)
            if pos is None:
                return None
            return MatchResult(name=relative_path, score=0.99, center=pos, box=(pos[0]-10, pos[1]-10, 20, 20))

    adb = _FreshFakeAdb([("com.garena.game.ffi", ScreenState.UNKNOWN, "<hierarchy/>")])
    cfg = _make_config(tmp_path)
    det = _OnboardingDetector(adb)
    switcher = AccountSwitcher(
        config=cfg,
        adb=adb,
        detector=det,
        logger=setup_logger(cfg.logs_dir, name="test_onboarding"),
        sleep_fn=lambda _: None,
    )
    res = SwitchResult(status=SwitchStatus.FAILED, account_id="dynamic", account_label="new")
    screen = np.zeros((720, 1280, 3), dtype=np.uint8)

    det.step = 0
    assert switcher._handle_onboarding_step(res, screen) == "acted"
    assert (1038, 316) in adb.taps and (849, 555) in adb.taps

    det.step = 1
    assert switcher._handle_onboarding_step(res, screen) == "acted"
    assert (250, 399) in adb.taps

    det.step = 2
    assert switcher._handle_onboarding_step(res, screen) == "acted"
    assert (638, 641) in adb.taps

    det.step = 3
    assert switcher._handle_onboarding_step(res, screen) == "wait_age"

    det.step = 4
    assert switcher._handle_onboarding_step(res, screen) == "acted"
    assert (640, 585) in adb.taps

    det.step = 5
    assert switcher._handle_onboarding_step(res, screen) == "acted"
    assert (932, 94) in adb.taps

    det.step = 6
    assert switcher._handle_onboarding_step(res, screen) == "acted"
    assert (1124, 450) in adb.taps
