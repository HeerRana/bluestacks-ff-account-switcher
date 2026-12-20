from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Optional


class LockBusyError(RuntimeError):
    """Raised when another account-switch operation already holds the lock."""


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class SwitcherLock:
    """Simple file-based lock so two switches cannot run at the same time."""

    def __init__(self, lock_file: Path, stale_after_sec: float = 300.0) -> None:
        self.lock_file = lock_file
        self.stale_after_sec = stale_after_sec
        self._acquired = False

    def acquire(self) -> None:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if self._is_stale():
                    try:
                        self.lock_file.unlink(missing_ok=True)
                    except OSError:
                        pass
                    continue
                holder = self._read_pid()
                detail = f" (pid={holder})" if holder else ""
                raise LockBusyError(
                    f"Another account switch is already running{detail}."
                )
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {"pid": os.getpid(), "created_at": time.time()},
                    handle,
                )
            self._acquired = True
            return

        raise LockBusyError("Could not acquire switcher lock; please try again.")

    def release(self) -> None:
        if not self._acquired:
            return
        try:
            self.lock_file.unlink(missing_ok=True)
        finally:
            self._acquired = False

    def _read_metadata(self) -> Optional[dict]:
        try:
            return json.loads(self.lock_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def _read_pid(self) -> Optional[int]:
        meta = self._read_metadata()
        if not meta:
            return None
        pid = meta.get("pid")
        return int(pid) if isinstance(pid, int) else None

    def _is_stale(self) -> bool:
        meta = self._read_metadata()
        if not meta:
            try:
                age = time.time() - self.lock_file.stat().st_mtime
                return age > self.stale_after_sec
            except OSError:
                return True
        pid = meta.get("pid")
        created_at = meta.get("created_at", 0.0)
        if isinstance(pid, int) and not _pid_is_alive(pid):
            return True
        return (time.time() - float(created_at)) > self.stale_after_sec

    def __enter__(self) -> "SwitcherLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.release()
