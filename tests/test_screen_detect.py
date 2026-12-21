from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from src.adb_client import find_text_center_in_xml
from src.screen_detector import ScreenDetector, ScreenState


def _write_colored_template(path: Path, color: tuple[int, int, int], size=(30, 60)) -> np.ndarray:
    path.parent.mkdir(parents=True, exist_ok=True)
    h, w = size
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:, :] = color
    cv2.rectangle(img, (4, 4), (w - 4, h - 4), (255, 255, 255), 2)
    cv2.imwrite(str(path), img)
    return img


def test_google_picker_detected_by_foreground_package(tmp_path: Path) -> None:
    det = ScreenDetector(tmp_path)
    blank = np.zeros((720, 1280, 3), dtype=np.uint8)
    state, match = det.detect_state(blank, foreground_package="com.google.android.gms")
    assert state == ScreenState.GOOGLE_PICKER
    assert match is None


def test_chrome_is_not_mistaken_for_google_picker(tmp_path: Path) -> None:
    det = ScreenDetector(tmp_path)
    blank = np.zeros((720, 1280, 3), dtype=np.uint8)
    state, match = det.detect_state(blank, foreground_package="com.android.chrome")
    assert state != ScreenState.GOOGLE_PICKER
    assert state == ScreenState.UNKNOWN
    assert match is None


def test_template_priority_prefers_settings_over_popup(tmp_path: Path) -> None:
    logout_tpl = _write_colored_template(tmp_path / "settings" / "logout_btn.png", (0, 200, 0))
    popup_tpl = _write_colored_template(tmp_path / "popups" / "close_x_white.png", (200, 0, 0))

    screen = np.zeros((720, 1280, 3), dtype=np.uint8)
    screen[640:670, 120:180] = logout_tpl
    screen[20:50, 1200:1260] = popup_tpl

    det = ScreenDetector(tmp_path)
    state, match = det.detect_state(screen, foreground_package="com.garena.game.ffi")
    assert state == ScreenState.SETTINGS
    assert match is not None
    assert match.center == (150, 655)


def test_dimmed_lobby_behind_popup_is_not_mistaken_for_lobby(tmp_path: Path) -> None:
    """Behind a dark translucent popup, TM_CCOEFF_NORMED can still score high on the
    dimmed gear icon; brightness guard must reject it."""
    gear = _write_colored_template(tmp_path / "lobby" / "settings_icon.png", (180, 180, 180), size=(36, 36))
    screen = np.zeros((720, 1280, 3), dtype=np.uint8)
    # Dimmed to ~25% brightness (simulates dark translucent popup overlay)
    screen[12:48, 1190:1226] = (gear * 0.25).astype(np.uint8)
    det = ScreenDetector(tmp_path)
    state, _ = det.detect_state(screen, foreground_package="com.garena.game.ffi")
    assert state == ScreenState.UNKNOWN


def test_unknown_on_blank_screen(tmp_path: Path) -> None:
    _write_colored_template(tmp_path / "login" / "more_btn.png", (180, 180, 180))
    det = ScreenDetector(tmp_path)
    blank = np.zeros((720, 1280, 3), dtype=np.uint8)
    state, match = det.detect_state(blank, foreground_package="com.garena.game.ffi")
    assert state == ScreenState.UNKNOWN
    assert match is None


def test_real_templates_directory_loads() -> None:
    tpl_dir = Path(__file__).resolve().parent.parent / "assets" / "templates"
    det = ScreenDetector(tpl_dir)
    for rel in (
        "login/more_btn.png",
        "login/google_btn.png",
        "login/prelobby_logout_btn.png",
        "lobby/settings_icon.png",
        "settings/logout_btn.png",
        "settings/logout_confirm_ok.png",
        "system/maximize_btn.png",
        "system/fullscreen_option.png",
        "onboarding/lets_go_btn.png",
        "onboarding/nickname_dice_btn.png",
        "onboarding/nickname_taken_marker.png",
        "onboarding/experience_inexperienced_label.png",
        "onboarding/start_btn.png",
        "onboarding/age_verification_header.png",
        "onboarding/tutorial_tap_to_close.png",
        "onboarding/tutorial_exit_btn.png",
        "onboarding/tutorial_quit_btn.png",
        "onboarding/tutorial_continue_btn.png",
        "onboarding/tutorial_lobby_btn.png",
        "onboarding/tap_to_continue.png",
    ):
        assert det.load_template(rel) is not None, f"Missing template: {rel}"


def test_find_text_center_in_xml() -> None:
    xml = """
    <hierarchy rotation="0">
      <node text="Choose an account" bounds="[200,100][600,160]" />
      <node text="player1@example.com" bounds="[300,300][700,360]" />
      <node content-desc="player2@example.com" bounds="[300,400][700,460]" />
    </hierarchy>
    """
    assert find_text_center_in_xml(xml, "player1@example.com") == (500, 330)
    assert find_text_center_in_xml(xml, "PLAYER2@EXAMPLE.COM") == (500, 430)
    assert find_text_center_in_xml(xml, "missing@example.com") is None
