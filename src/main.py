from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2

from src.account_switcher import AccountSwitcher, SwitchStatus
from src.adb_client import AdbClient
from src.config import load_config
from src.logger import setup_logger
from src.screen_detector import ScreenDetector, ScreenState
from src.web_app import create_app


def _build_runtime(cfg):
    logger = setup_logger(
        cfg.logs_dir,
        extra_secrets=[acc.email for acc in cfg.accounts],
    )
    adb = AdbClient(cfg.adb_path, cfg.adb_serial)
    detector = ScreenDetector(cfg.templates_dir)
    return logger, adb, detector


def cmd_web(args: argparse.Namespace) -> int:
    cfg = load_config()
    host = args.host or cfg.web_host
    port = args.port or cfg.web_port
    app = create_app(cfg)
    print(f"Firearena Account Switcher UI running at http://{host}:{port}")
    print("Press Ctrl+C to stop.")
    app.run(host=host, port=port, debug=False, use_reloader=False)
    return 0


def cmd_switch(args: argparse.Namespace) -> int:
    cfg = load_config()
    logger, adb, detector = _build_runtime(cfg)
    switcher = AccountSwitcher(cfg, adb, detector, logger)
    result = switcher.switch_account(args.account)
    print(json.dumps(result.to_dict(), indent=2))
    if result.status == SwitchStatus.SUCCESS:
        return 0
    if result.status == SwitchStatus.NEEDS_HUMAN_ACTION:
        return 2
    return 1


def cmd_check(_args: argparse.Namespace) -> int:
    cfg = load_config()
    _, adb, detector = _build_runtime(cfg)
    adb.ensure_connected()
    adb.verify_resolution(cfg.expected_width, cfg.expected_height)
    running = adb.is_app_running(cfg.app_package)
    fg = adb.get_foreground_package()
    screen = adb.screenshot()
    state, match = detector.detect_state(screen, fg)
    print(
        json.dumps(
            {
                "connected": True,
                "serial": cfg.adb_serial,
                "resolution": f"{cfg.expected_width}x{cfg.expected_height}",
                "app_package": cfg.app_package,
                "app_running": running,
                "foreground_package": fg,
                "detected_state": state.value,
                "match_score": round(match.score, 3) if match else None,
            },
            indent=2,
        )
    )
    return 0


def cmd_capture_marker(args: argparse.Namespace) -> int:
    """Capture the Settings bottom-left nickname marker for an account."""
    cfg = load_config()
    account = cfg.get_account(args.account)
    _, adb, detector = _build_runtime(cfg)
    adb.ensure_connected()
    adb.verify_resolution(cfg.expected_width, cfg.expected_height)

    fg = adb.get_foreground_package()
    screen = adb.screenshot()
    state, match = detector.detect_state(screen, fg)
    opened_settings = False

    if state == ScreenState.LOBBY:
        target = match.center if match else (1208, 30)
        adb.tap(*target)
        adb.wait_seconds(1.5)
        screen = adb.screenshot()
        state, _ = detector.detect_state(screen, adb.get_foreground_package())
        opened_settings = True

    if state != ScreenState.SETTINGS:
        print(
            f"Expected LOBBY or SETTINGS screen to capture marker, got {state.value}.",
            file=sys.stderr,
        )
        return 1

    # Crop only the nickname area left of the logout door icon on the solid black bar.
    marker = screen[652:684, 22:118]
    out_dir: Path = cfg.project_root / "config" / "markers"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{account.id}_settings.png"
    cv2.imwrite(str(out_path), marker)

    if opened_settings:
        adb.tap(1252, 26)
        adb.wait_seconds(1.0)

    print(f"Saved marker for '{account.label}' -> {out_path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="firearena",
        description="Manual BlueStacks Free Fire account switcher.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_web = sub.add_parser("web", help="Start the local button web UI.")
    p_web.add_argument("--host", default=None)
    p_web.add_argument("--port", type=int, default=None)
    p_web.set_defaults(func=cmd_web)

    p_switch = sub.add_parser("switch", help="Perform a clean logout-then-login switch.")
    p_switch.add_argument("--account", required=True, help="Account id from accounts.json")
    p_switch.set_defaults(func=cmd_switch)

    p_check = sub.add_parser("check", help="Check ADB connection, resolution, and screen state.")
    p_check.set_defaults(func=cmd_check)

    p_marker = sub.add_parser(
        "capture-marker",
        help="Capture the local Settings nickname marker PNG for an account.",
    )
    p_marker.add_argument("--account", required=True, help="Account id from accounts.json")
    p_marker.set_defaults(func=cmd_capture_marker)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
