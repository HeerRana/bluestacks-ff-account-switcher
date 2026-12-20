from __future__ import annotations

import threading
from datetime import datetime
from typing import Callable, List, Optional

from flask import Flask, jsonify, render_template

from src.account_switcher import AccountSwitcher, SwitchResult
from src.adb_client import AdbClient
from src.config import AppConfig, ConfigError
from src.logger import mask_email, redact_text, setup_logger
from src.screen_detector import ScreenDetector


class SwitchCoordinator:
    """Thread-safe state holder coordinating manual web UI switch requests."""

    def __init__(
        self,
        config: AppConfig,
        switcher_factory: Optional[
            Callable[[Callable[[str, str], None]], AccountSwitcher]
        ] = None,
    ) -> None:
        self.config = config
        self._switcher_factory = switcher_factory
        self._lock = threading.Lock()
        self._running = False
        self._current_account_id: Optional[str] = None
        self._phase = "IDLE"
        self._message = "Ready. Select an account to start a clean switch."
        self._logs: List[dict] = []
        self._last_result: Optional[dict] = None

    def accounts_payload(self) -> List[dict]:
        markers_dir = self.config.project_root / "config" / "markers"
        payload = []
        for acc in self.config.accounts:
            has_marker = (markers_dir / f"{acc.id}_settings.png").exists()
            payload.append(
                {
                    "id": acc.id,
                    "label": acc.label,
                    "provider": acc.provider,
                    "masked_email": mask_email(acc.email),
                    "nickname": acc.nickname,
                    "has_marker": has_marker,
                }
            )
        return payload

    def status_payload(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "current_account_id": self._current_account_id,
                "phase": self._phase,
                "message": self._message,
                "logs": list(self._logs[-80:]),
                "last_result": self._last_result,
            }

    def start_switch(self, account_id: str) -> tuple[bool, int, dict]:
        try:
            account = self.config.get_account(account_id)
        except ConfigError:
            return False, 404, {"error": f"Unknown account id: {account_id}"}

        with self._lock:
            if self._running:
                return False, 409, {"error": "An account switch is already running."}
            self._running = True
            self._current_account_id = account.id
            self._phase = "STARTING"
            self._message = f"Starting clean switch to '{account.label}'..."
            self._logs = []
            self._append_log_locked("STARTING", self._message)

        thread = threading.Thread(
            target=self._run_worker,
            args=(account.id,),
            daemon=True,
        )
        thread.start()
        return True, 202, {"status": "accepted", "account_id": account.id}

    def _run_worker(self, account_id: str) -> None:
        def on_progress(phase: str, message: str) -> None:
            safe_msg = redact_text(message)
            with self._lock:
                self._phase = phase
                self._message = safe_msg
                self._append_log_locked(phase, safe_msg)

        result: Optional[SwitchResult] = None
        try:
            if self._switcher_factory is not None:
                switcher = self._switcher_factory(on_progress)
            else:
                logger = setup_logger(
                    self.config.logs_dir,
                    extra_secrets=[a.email for a in self.config.accounts],
                )
                adb = AdbClient(self.config.adb_path, self.config.adb_serial)
                detector = ScreenDetector(self.config.templates_dir)
                switcher = AccountSwitcher(
                    config=self.config,
                    adb=adb,
                    detector=detector,
                    logger=logger,
                    progress_callback=on_progress,
                )
            result = switcher.switch_account(account_id)
            with self._lock:
                self._last_result = result.to_dict()
                self._phase = result.status.value
                self._message = (
                    result.error
                    if result.error
                    else f"Switched cleanly to '{result.account_label}'."
                )
        except Exception as exc:
            safe_err = redact_text(str(exc))
            with self._lock:
                self._phase = "FAILED"
                self._message = safe_err
                self._append_log_locked("ERROR", safe_err)
                self._last_result = {
                    "status": "FAILED",
                    "account_id": account_id,
                    "error": safe_err,
                }
        finally:
            with self._lock:
                self._running = False
                self._current_account_id = None

    def _append_log_locked(self, phase: str, message: str) -> None:
        self._logs.append(
            {
                "time": datetime.now().strftime("%H:%M:%S"),
                "phase": phase,
                "message": message,
            }
        )
        if len(self._logs) > 200:
            self._logs = self._logs[-200:]


def create_app(
    config: AppConfig,
    switcher_factory: Optional[
        Callable[[Callable[[str, str], None]], AccountSwitcher]
    ] = None,
) -> Flask:
    app = Flask(__name__, template_folder="templates")
    coordinator = SwitchCoordinator(config, switcher_factory=switcher_factory)
    app.config["COORDINATOR"] = coordinator

    @app.get("/")
    def index():
        return render_template(
            "index.html",
            accounts=coordinator.accounts_payload(),
            adb_serial=config.adb_serial,
            app_package=config.app_package,
            resolution=f"{config.expected_width}x{config.expected_height}",
        )

    @app.get("/api/accounts")
    def api_accounts():
        return jsonify({"accounts": coordinator.accounts_payload()})

    @app.get("/api/status")
    def api_status():
        return jsonify(coordinator.status_payload())

    @app.post("/api/switch/<account_id>")
    def api_switch(account_id: str):
        _, status_code, payload = coordinator.start_switch(account_id)
        return jsonify(payload), status_code

    return app
