from __future__ import annotations

import time
from pathlib import Path

from src.account_switcher import SwitchResult, SwitchStatus
from src.config import AccountConfig, AppConfig
from src.web_app import create_app


def _make_config(tmp_path: Path) -> AppConfig:
    accounts = [
        AccountConfig(
            id="account_1",
            label="Alpha",
            provider="google",
            email="secret.alpha@example.com",
            nickname="Alpha",
        ),
        AccountConfig(
            id="account_2",
            label="Beta",
            provider="google",
            email="secret.beta@example.com",
            nickname="Beta",
        ),
    ]
    return AppConfig(
        project_root=tmp_path,
        adb_path="adb",
        adb_serial="127.0.0.1:6610",
        app_package="com.garena.game.ffi",
        expected_width=1280,
        expected_height=720,
        max_retries=1,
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


class _FakeSwitcher:
    def __init__(self, on_progress, delay: float = 0.0) -> None:
        self._on_progress = on_progress
        self._delay = delay

    def switch_account(self, account_id: str) -> SwitchResult:
        self._on_progress("LOGOUT", "Logging out secret.alpha@example.com")
        if self._delay:
            time.sleep(self._delay)
        self._on_progress("SUCCESS", f"Done {account_id}")
        return SwitchResult(
            status=SwitchStatus.SUCCESS,
            account_id=account_id,
            account_label="Alpha",
            logged_out_first=True,
            verified_account=True,
            attempts=1,
        )


def test_index_and_accounts_mask_emails(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path))
    client = app.test_client()

    html = client.get("/").get_data(as_text=True)
    assert "Firearena Account Switcher" in html
    assert "secret.alpha@example.com" not in html
    assert "se***ha@example.com" in html

    data = client.get("/api/accounts").get_json()
    assert len(data["accounts"]) == 2
    assert data["accounts"][0]["masked_email"] == "se***ha@example.com"
    assert data["accounts"][1]["masked_email"] == "se***ta@example.com"
    assert "email" not in data["accounts"][0]


def test_switch_unknown_account_returns_404(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path))
    client = app.test_client()
    resp = client.post("/api/switch/does_not_exist")
    assert resp.status_code == 404


def test_switch_runs_and_redacts_logs(tmp_path: Path) -> None:
    app = create_app(
        _make_config(tmp_path),
        switcher_factory=lambda cb: _FakeSwitcher(cb),
    )
    client = app.test_client()

    resp = client.post("/api/switch/account_1")
    assert resp.status_code == 202

    for _ in range(20):
        status = client.get("/api/status").get_json()
        if not status["running"]:
            break
        time.sleep(0.05)

    assert status["running"] is False
    assert status["phase"] == "SUCCESS"
    assert status["last_result"]["logged_out_first"] is True
    combined_logs = " ".join(entry["message"] for entry in status["logs"])
    assert "secret.alpha@example.com" not in combined_logs
    assert "se***ha@example.com" in combined_logs


def test_concurrent_switch_returns_409(tmp_path: Path) -> None:
    app = create_app(
        _make_config(tmp_path),
        switcher_factory=lambda cb: _FakeSwitcher(cb, delay=0.25),
    )
    client = app.test_client()

    r1 = client.post("/api/switch/account_1")
    r2 = client.post("/api/switch/account_2")
    assert r1.status_code == 202
    assert r2.status_code == 409

    for _ in range(20):
        if not client.get("/api/status").get_json()["running"]:
            break
        time.sleep(0.05)
