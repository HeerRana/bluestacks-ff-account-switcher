from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import List

from dotenv import load_dotenv


class ConfigError(RuntimeError):
    """Raised when environment or account configuration is invalid."""


@dataclass(frozen=True)
class AccountConfig:
    id: str
    label: str
    provider: str
    email: str
    nickname: str = ""
    uid: str = ""


@dataclass(frozen=True)
class AppConfig:
    project_root: Path
    adb_path: str
    adb_serial: str
    app_package: str
    expected_width: int
    expected_height: int
    max_retries: int
    action_timeout_sec: float
    poll_interval_sec: float
    accounts_config_path: Path
    templates_dir: Path
    logs_dir: Path
    lock_file: Path
    web_host: str
    web_port: int
    save_debug_screenshots: bool
    accounts: List[AccountConfig]

    def get_account(self, account_id: str) -> AccountConfig:
        for account in self.accounts:
            if account.id == account_id:
                return account
        raise ConfigError(f"Unknown account id: {account_id!r}")


def _resolve_path(root: Path, raw_path: str) -> Path:
    path = Path(raw_path)
    return path if path.is_absolute() else (root / path)


def _get_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _get_float(name: str, default: float, minimum: float = 0.1) -> float:
    raw = os.getenv(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def load_accounts(accounts_path: Path) -> List[AccountConfig]:
    if not accounts_path.exists():
        raise ConfigError(
            f"Accounts config not found: {accounts_path}. "
            "Copy config/accounts.example.json to config/accounts.json and edit it."
        )
    try:
        data = json.loads(accounts_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {accounts_path}: {exc}") from exc

    raw_accounts = data.get("accounts")
    if not isinstance(raw_accounts, list) or not raw_accounts:
        raise ConfigError(f"{accounts_path} must contain a non-empty 'accounts' list.")

    accounts: List[AccountConfig] = []
    seen_ids = set()
    for index, item in enumerate(raw_accounts, start=1):
        if not isinstance(item, dict):
            raise ConfigError(f"Account entry #{index} must be a JSON object.")

        acc_id = str(item.get("id", "")).strip()
        label = str(item.get("label", "")).strip() or acc_id
        provider = str(item.get("provider", "google")).strip().lower()
        email = str(item.get("email", "")).strip()
        nickname = str(item.get("nickname", "")).strip()
        uid = str(item.get("uid", "")).strip()

        if not acc_id:
            raise ConfigError(f"Account entry #{index} is missing 'id'.")
        if acc_id in seen_ids:
            raise ConfigError(f"Duplicate account id in {accounts_path}: {acc_id!r}")
        if provider not in {"google"}:
            raise ConfigError(
                f"Account {acc_id!r} uses unsupported provider {provider!r} "
                "(currently only 'google' is supported)."
            )
        if not email or "@" not in email:
            raise ConfigError(f"Account {acc_id!r} must have a valid 'email'.")

        seen_ids.add(acc_id)
        accounts.append(
            AccountConfig(
                id=acc_id,
                label=label,
                provider=provider,
                email=email,
                nickname=nickname,
                uid=uid,
            )
        )

    return accounts


def save_account_if_missing(
    accounts_path: Path,
    email: str,
    label: str = "",
    nickname: str = "",
) -> AccountConfig:
    """Append a Google account to local accounts.json if not already listed.

    Never stores passwords — only metadata (id, label, provider, email, nickname, uid).
    """
    clean_email = email.strip()
    if not clean_email or "@" not in clean_email:
        raise ConfigError(f"Invalid email address: {email!r}")

    if accounts_path.exists():
        data = json.loads(accounts_path.read_text(encoding="utf-8"))
        raw_accounts = data.get("accounts")
        if not isinstance(raw_accounts, list):
            raw_accounts = []
    else:
        data = {"accounts": []}
        raw_accounts = []

    for item in raw_accounts:
        if str(item.get("email", "")).strip().lower() == clean_email.lower():
            return AccountConfig(
                id=str(item.get("id", "")).strip(),
                label=str(item.get("label", "")).strip() or clean_email,
                provider=str(item.get("provider", "google")).strip().lower(),
                email=clean_email,
                nickname=str(item.get("nickname", "")).strip(),
                uid=str(item.get("uid", "")).strip(),
            )

    existing_ids = {str(item.get("id", "")).strip() for item in raw_accounts}
    next_num = len(raw_accounts) + 1
    while f"account_{next_num}" in existing_ids:
        next_num += 1
    new_id = f"account_{next_num}"
    # Use a safe short fallback label if caller didn't supply one (avoids leaking full email).
    local = clean_email.split("@", 1)[0]
    display_label = label.strip() or f"Account {next_num} ({local[-2:]})"

    new_entry = {
        "id": new_id,
        "label": display_label,
        "provider": "google",
        "email": clean_email,
        "nickname": nickname.strip(),
        "uid": "",
    }
    raw_accounts.append(new_entry)
    data["accounts"] = raw_accounts
    accounts_path.parent.mkdir(parents=True, exist_ok=True)
    accounts_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    return AccountConfig(
        id=new_id,
        label=display_label,
        provider="google",
        email=clean_email,
        nickname=nickname.strip(),
        uid="",
    )


def load_config(project_root: Path | None = None, load_env: bool = True) -> AppConfig:
    root = project_root or Path(__file__).resolve().parent.parent
    if load_env:
        load_dotenv(root / ".env", override=False)

    adb_path = os.getenv(
        "ADB_PATH", r"C:\Program Files\BlueStacks_polar\HD-Adb.exe"
    ).strip()
    adb_serial = os.getenv("ADB_SERIAL", "127.0.0.1:6610").strip()
    app_package = os.getenv("APP_PACKAGE", "com.garena.game.ffi").strip()

    if not adb_path:
        raise ConfigError("ADB_PATH cannot be empty.")
    if not adb_serial:
        raise ConfigError("ADB_SERIAL cannot be empty.")
    if not app_package:
        raise ConfigError("APP_PACKAGE cannot be empty.")

    accounts_path = _resolve_path(
        root, os.getenv("ACCOUNTS_CONFIG_PATH", "config/accounts.json").strip()
    )
    templates_dir = _resolve_path(
        root, os.getenv("TEMPLATES_DIR", "assets/templates").strip()
    )
    logs_dir = _resolve_path(root, os.getenv("LOGS_DIR", "logs").strip())
    lock_file = _resolve_path(root, os.getenv("LOCK_FILE", "logs/switcher.lock").strip())

    save_debug_raw = os.getenv("SAVE_DEBUG_SCREENSHOTS", "1").strip().lower()
    save_debug = save_debug_raw in {"1", "true", "yes", "on"}

    accounts = load_accounts(accounts_path)

    return AppConfig(
        project_root=root,
        adb_path=adb_path,
        adb_serial=adb_serial,
        app_package=app_package,
        expected_width=_get_int("EXPECTED_WIDTH", 1280, minimum=100),
        expected_height=_get_int("EXPECTED_HEIGHT", 720, minimum=100),
        max_retries=_get_int("MAX_RETRIES", 2, minimum=0),
        action_timeout_sec=_get_float("ACTION_TIMEOUT_SEC", 45.0, minimum=1.0),
        poll_interval_sec=_get_float("POLL_INTERVAL_SEC", 1.0, minimum=0.1),
        accounts_config_path=accounts_path,
        templates_dir=templates_dir,
        logs_dir=logs_dir,
        lock_file=lock_file,
        web_host=os.getenv("WEB_HOST", "127.0.0.1").strip(),
        web_port=_get_int("WEB_PORT", 5000, minimum=1),
        save_debug_screenshots=save_debug,
        accounts=accounts,
    )
