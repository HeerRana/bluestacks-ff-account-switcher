from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Iterable


_EMAIL_PATTERN = re.compile(r"\b([A-Za-z0-9._%+-])([A-Za-z0-9._%+-]*)(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")


def mask_email(email: str) -> str:
    """Redact an email while keeping accounts distinguishable.

    Examples:
        'player.one257@example.com' -> 'pl***57@example.com'
        'player.two96@example.com'  -> 'pl***96@example.com'
        'ab@example.com'            -> 'a***@example.com'
    """
    if "@" not in email:
        return "***"
    local, domain = email.split("@", 1)
    # Leave already-masked emails untouched so log filters don't double-redact them.
    if "***" in local:
        return f"{local}@{domain}"
    if len(local) >= 5:
        return f"{local[:2]}***{local[-2:]}@{domain}"
    if len(local) <= 2:
        return f"{local[:1]}***@{domain}"
    return f"{local[:2]}***@{domain}"


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Mask email addresses and any explicitly supplied sensitive strings."""
    # Match optional '*' inside local part so already-masked addresses stay intact.
    redacted = re.sub(
        r"\b([A-Za-z0-9._%+-])([A-Za-z0-9._%+*-]*)(@[A-Za-z0-9.-]+\.[A-Za-z]{2,})\b",
        lambda m: mask_email(f"{m.group(1)}{m.group(2)}{m.group(3)}"),
        text,
    )
    for secret in extra_secrets:
        if secret and secret in redacted:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


class RedactionFilter(logging.Filter):
    """Logging filter that automatically masks emails and secret values."""

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._extra_secrets = tuple(s for s in extra_secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = redact_text(message, self._extra_secrets)
        record.args = ()
        return True


def setup_logger(
    logs_dir: Path,
    name: str = "firearena",
    level: int = logging.INFO,
    extra_secrets: Iterable[str] = (),
) -> logging.Logger:
    """Create or reconfigure the application logger with console + file output."""
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "switcher.log"

    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    # Clear existing handlers if reconfigured in tests or restarts
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redaction_filter = RedactionFilter(extra_secrets=extra_secrets)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.addFilter(redaction_filter)
    logger.addHandler(console_handler)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    file_handler.addFilter(redaction_filter)
    logger.addHandler(file_handler)

    return logger
