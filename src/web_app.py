from __future__ import annotations

import threading
from datetime import datetime
from typing import Callable, List, Optional

from flask import Flask, jsonify, render_template, request

from src.account_switcher import AccountSwitcher, SwitchResult
from src.adb_client import AdbClient
from src.config import AppConfig, ConfigError, load_accounts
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
        self._continue_event = threading.Event()
        self._cancel_event = threading.Event()

    def _current_accounts(self):
        if self.config.accounts_config_path.exists():
            try:
                return load_accounts(self.config.accounts_config_path)
            except ConfigError:
                pass
        return self.config.accounts

    def accounts_payload(self) -> List[dict]:
        markers_dir = self.config.project_root / "config" / "markers"
        payload = []
        for acc in self._current_accounts():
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
                "waiting_for_2fa": self._running and self._phase == "WAITING_FOR_2FA",
                "message": self._message,
                "logs": list(self._logs[-80:]),
                "last_result": self._last_result,
            }

    def signal_continue(self) -> dict:
        self._continue_event.set()
        return {"status": "continue_sent"}

    def signal_cancel(self) -> dict:
        self._cancel_event.set()
        return {"status": "cancel_sent"}

    def start_fresh_login(
        self,
        email: str,
        password: Optional[str] = None,
        remove_old_accounts: bool = False,
    ) -> tuple[bool, int, dict]:
        clean_email = (email or "").strip()
        if not clean_email or "@" not in clean_email or "." not in clean_email.split("@")[-1]:
            return False, 400, {"error": "Please provide a valid Google email address."}

        masked = mask_email(clean_email)
        with self._lock:
            if self._running:
                return False, 409, {"error": "Another login/switch is already running."}
            self._running = True
            self._current_account_id = "dynamic"
            self._phase = "STARTING"
            self._message = f"Starting fresh Google login for {masked}..."
            self._logs = []
            self._continue_event.clear()
            self._cancel_event.clear()
            self._append_log_locked("STARTING", self._message)

        thread = threading.Thread(
            target=self._run_fresh_worker,
            args=(clean_email, password, bool(remove_old_accounts)),
            daemon=True,
        )
        thread.start()
        return True, 202, {"status": "accepted", "masked_email": masked}

    def _run_fresh_worker(
        self,
        email: str,
        password: Optional[str],
        remove_old_accounts: bool,
    ) -> None:
        secrets = tuple(s for s in (email, password) if s)

        def on_progress(phase: str, message: str) -> None:
            safe_msg = redact_text(message, extra_secrets=secrets)
            with self._lock:
                self._phase = phase
                self._message = safe_msg
                self._append_log_locked(phase, safe_msg)

        try:
            if self._switcher_factory is not None:
                switcher = self._switcher_factory(on_progress)
            else:
                logger = setup_logger(
                    self.config.logs_dir,
                    extra_secrets=[a.email for a in self.config.accounts] + list(secrets),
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
            result = switcher.fresh_login(
                email=email,
                password=password,
                remove_old_accounts=remove_old_accounts,
                continue_event=self._continue_event,
                cancel_event=self._cancel_event,
            )
            with self._lock:
                self._last_result = result.to_dict()
                self._phase = result.status.value
                self._message = (
                    result.error
                    if result.error
                    else f"Fresh login completed for {result.account_label}."
                )
        except Exception as exc:
            safe_err = redact_text(str(exc), extra_secrets=secrets)
            with self._lock:
                self._phase = "FAILED"
                self._message = safe_err
                self._append_log_locked("ERROR", safe_err)
                self._last_result = {
                    "status": "FAILED",
                    "account_id": "dynamic",
                    "error": safe_err,
                }
        finally:
            with self._lock:
                self._running = False
                self._current_account_id = None
                self._continue_event.clear()
                self._cancel_event.clear()

    def start_switch(self, account_id: str) -> tuple[bool, int, dict]:
        accounts = self._current_accounts()
        account = next((a for a in accounts if a.id == account_id), None)
        if account is None:
            return False, 404, {"error": f"Unknown account id: {account_id}"}

        with self._lock:
            if self._running:
                return False, 409, {"error": "An account switch is already running."}
            self._running = True
            self._current_account_id = account.id
            self._phase = "STARTING"
            self._message = f"Starting clean switch to '{account.label}'..."
            self._logs = []
            self._continue_event.clear()
            self._cancel_event.clear()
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
            accounts = self._current_accounts()
            if self._switcher_factory is not None:
                switcher = self._switcher_factory(on_progress)
            else:
                from dataclasses import replace

                live_config = replace(self.config, accounts=accounts)
                logger = setup_logger(
                    live_config.logs_dir,
                    extra_secrets=[a.email for a in live_config.accounts],
                )
                adb = AdbClient(live_config.adb_path, live_config.adb_serial)
                detector = ScreenDetector(live_config.templates_dir)
                switcher = AccountSwitcher(
                    config=live_config,
                    adb=adb,
                    detector=detector,
                    logger=logger,
                    progress_callback=on_progress,
                )
            try:
                result = switcher.switch_account(
                    account_id,
                    continue_event=self._continue_event,
                    cancel_event=self._cancel_event,
                )
            except TypeError:
                # Backward compatibility for simple fake switchers in tests.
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

    @app.post("/api/login")
    def api_login():
        body = request.get_json(silent=True) or {}
        email = body.get("email", "")
        password = body.get("password") or None
        remove_old = bool(body.get("remove_old_accounts", False))
        _, status_code, payload = coordinator.start_fresh_login(
            email=email,
            password=password,
            remove_old_accounts=remove_old,
        )
        return jsonify(payload), status_code

    @app.post("/api/continue")
    def api_continue():
        return jsonify(coordinator.signal_continue())

    @app.post("/api/cancel")
    def api_cancel():
        return jsonify(coordinator.signal_cancel())

    return app
