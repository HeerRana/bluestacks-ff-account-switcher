from __future__ import annotations

import re
import subprocess
import time
from typing import Optional, Tuple
import xml.etree.ElementTree as ET

import cv2
import numpy as np


class AdbError(RuntimeError):
    """Raised when an ADB command fails or returns unexpected output."""


_WM_SIZE_RE = re.compile(r"(?:Override|Physical) size:\s*(\d+)x(\d+)")
_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
_FOCUS_RE = re.compile(r"([A-Za-z0-9_.]+)/[A-Za-z0-9_.$]+")
_TASK_MODE_RE = re.compile(r"Task\{[^}]*mode=(\w+)")


class AdbClient:
    """Thin, safe wrapper around BlueStacks HD-Adb.exe (no shell=True)."""

    def __init__(self, adb_path: str, serial: str, command_timeout: float = 20.0) -> None:
        self.adb_path = adb_path
        self.serial = serial
        self.command_timeout = command_timeout

    def _run(
        self,
        args: list[str],
        use_serial: bool = True,
        binary: bool = False,
        timeout: Optional[float] = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess:
        cmd = [self.adb_path]
        if use_serial:
            cmd.extend(["-s", self.serial])
        cmd.extend(args)

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=not binary,
                timeout=timeout or self.command_timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise AdbError(f"ADB executable not found: {self.adb_path}") from exc
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"ADB command timed out: {' '.join(args)}") from exc

        if check and proc.returncode != 0:
            err = (
                proc.stderr.decode("utf-8", errors="replace").strip()
                if binary
                else (proc.stderr or proc.stdout).strip()
            )
            raise AdbError(
                f"ADB command failed ({proc.returncode}): {' '.join(args)} | {err}"
            )
        return proc

    def connect(self) -> None:
        proc = self._run(["connect", self.serial], use_serial=False, check=False)
        output = f"{proc.stdout}\n{proc.stderr}".strip().lower()
        if proc.returncode != 0 or ("connected" not in output and "already" not in output):
            raise AdbError(
                f"Could not connect to BlueStacks at {self.serial}. "
                f"Make sure BlueStacks is running and ADB is enabled. Details: {output}"
            )

    def ensure_connected(self) -> None:
        if not self.is_connected():
            self.connect()
        if not self.is_connected():
            raise AdbError(f"Device {self.serial} is not online in ADB.")

    def is_connected(self) -> bool:
        proc = self._run(["devices"], use_serial=False, check=False)
        if proc.returncode != 0:
            return False
        for line in proc.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) >= 2 and parts[0] == self.serial and parts[1] == "device":
                return True
        return False

    def shell(self, *args: str, timeout: Optional[float] = None, check: bool = True) -> str:
        proc = self._run(["shell", *args], timeout=timeout, check=check)
        return proc.stdout.strip()

    def get_screen_size(self) -> Tuple[int, int]:
        output = self.shell("wm", "size")
        # Prefer Override size if present; otherwise Physical size.
        matches = list(_WM_SIZE_RE.finditer(output))
        if not matches:
            raise AdbError(f"Could not parse screen size from: {output!r}")
        override = [m for m in matches if m.group(0).startswith("Override")]
        chosen = override[-1] if override else matches[-1]
        return int(chosen.group(1)), int(chosen.group(2))

    def verify_resolution(self, expected_width: int, expected_height: int) -> None:
        width, height = self.get_screen_size()
        if (width, height) != (expected_width, expected_height):
            raise AdbError(
                f"BlueStacks screen size is {width}x{height}, "
                f"expected {expected_width}x{expected_height}. "
                "Update Display settings inside BlueStacks and restart it."
            )

    def is_app_running(self, package: str) -> bool:
        proc = self._run(["shell", "pidof", package], check=False)
        return proc.returncode == 0 and bool(proc.stdout.strip())

    def get_foreground_package(self) -> Optional[str]:
        output = self.shell("dumpsys", "window", timeout=10.0, check=False)
        for line in output.splitlines():
            if "mCurrentFocus" in line or "mFocusedApp" in line or "mFocusedWindow" in line:
                match = _FOCUS_RE.search(line)
                if match:
                    return match.group(1)
        return None

    def get_app_window_mode(self, package: str) -> Optional[str]:
        """Return Android task windowing mode ('fullscreen', 'freeform', etc.) for package."""
        output = self.shell("dumpsys", "activity", "activities", timeout=10.0, check=False)
        for line in output.splitlines():
            if "Task{" in line and package in line:
                match = _TASK_MODE_RE.search(line)
                if match:
                    return match.group(1).lower()
        return None

    def launch_app(self, package: str) -> None:
        self.shell(
            "monkey",
            "-p",
            package,
            "-c",
            "android.intent.category.LAUNCHER",
            "1",
            timeout=20.0,
        )

    def force_stop_app(self, package: str) -> None:
        # Uses force-stop (NOT pm clear) so downloaded Free Fire maps/packs stay intact.
        self.shell("am", "force-stop", package, timeout=15.0)

    def tap(self, x: int, y: int) -> None:
        self.shell("input", "tap", str(int(x)), str(int(y)))

    def visible_tap(self, x: int, y: int, hold_ms: int = 350) -> None:
        """Send a stationary short press so Android shows the touch dot & ripple."""
        ix, iy = str(int(x)), str(int(y))
        self.shell("input", "swipe", ix, iy, ix, iy, str(int(hold_ms)))

    def set_show_touches(self, enabled: bool) -> None:
        """Toggle Android's built-in 'Show taps' visual dot on screen."""
        self.shell("settings", "put", "system", "show_touches", "1" if enabled else "0")

    def input_text(self, text: str) -> None:
        """Type text into the focused Android input field safely (never logs text)."""
        escaped = escape_android_input_text(text)
        # Do not include raw text in any raised AdbError message.
        cmd = [self.adb_path, "-s", self.serial, "shell", "input", "text", escaped]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.command_timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise AdbError(f"ADB executable not found: {self.adb_path}") from exc
        except subprocess.TimeoutExpired as exc:
            raise AdbError("ADB input_text command timed out.") from exc
        if proc.returncode != 0:
            raise AdbError(f"ADB input_text failed with exit code {proc.returncode}.")

    def press_enter(self) -> None:
        self.shell("input", "keyevent", "66")

    def open_accounts_settings(self) -> None:
        """Open Android's Accounts settings page (native UI)."""
        self.shell("am", "start", "-a", "android.settings.SYNC_SETTINGS", timeout=15.0)

    def remove_google_accounts(self, max_removals: int = 8) -> int:
        """Remove signed-in Google accounts via Android Settings UI XML.

        Handles Android 16 (BlueStacks Polaris) floating Settings windows where
        accounts sit below 'Preferred service' and require scrolling.
        Returns the number of accounts removed. Safe no-op if none exist.
        """
        self.open_accounts_settings()
        self.wait_seconds(2.0)
        removed = 0

        for _ in range(max_removals):
            account_pos = self._find_email_with_scroll(max_scrolls=4)
            if account_pos is None:
                break
            self.visible_tap(*account_pos, hold_ms=200)
            self.wait_seconds(1.5)

            remove_btn = self._find_text_with_scroll("remove account", max_scrolls=3)
            if remove_btn is None:
                self.press_back()
                self.wait_seconds(1.0)
                break
            self.visible_tap(*remove_btn, hold_ms=200)
            self.wait_seconds(1.2)

            try:
                confirm_xml = self.dump_ui_xml()
            except AdbError:
                break
            confirm_btn = (
                find_text_center_in_xml(confirm_xml, "remove account")
                or find_text_center_in_xml(confirm_xml, "ok", exact=True)
            )
            if confirm_btn is not None:
                self.visible_tap(*confirm_btn, hold_ms=200)
                self.wait_seconds(2.0)
                removed += 1
            else:
                self.press_back()
                self.wait_seconds(1.0)
                break

        self.press_home()
        self.wait_seconds(1.0)
        return removed

    def _find_email_with_scroll(self, max_scrolls: int = 4) -> Optional[Tuple[int, int]]:
        """Look for a Google email row, scrolling inside Settings if below the fold."""
        for attempt in range(max_scrolls + 1):
            try:
                xml_text = self.dump_ui_xml()
            except AdbError:
                return None
            pos = find_first_email_node_center(xml_text)
            if pos is not None:
                return pos
            if attempt < max_scrolls:
                self.swipe(640, 480, 640, 220, 350)
                self.wait_seconds(0.8)
        return None

    def _find_text_with_scroll(
        self, target_text: str, max_scrolls: int = 3
    ) -> Optional[Tuple[int, int]]:
        """Look for a button label, scrolling down inside Settings if needed."""
        for attempt in range(max_scrolls + 1):
            try:
                xml_text = self.dump_ui_xml()
            except AdbError:
                return None
            pos = find_text_center_in_xml(xml_text, target_text)
            if pos is not None:
                return pos
            if attempt < max_scrolls:
                self.swipe(640, 480, 640, 240, 350)
                self.wait_seconds(0.8)
        return None

    def swipe(
        self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300
    ) -> None:
        self.shell(
            "input",
            "swipe",
            str(int(x1)),
            str(int(y1)),
            str(int(x2)),
            str(int(y2)),
            str(int(duration_ms)),
        )

    def press_back(self) -> None:
        self.shell("input", "keyevent", "4")

    def press_home(self) -> None:
        self.shell("input", "keyevent", "3")

    def screenshot(self) -> np.ndarray:
        """Capture the current BlueStacks screen as an OpenCV BGR image."""
        proc = self._run(["exec-out", "screencap", "-p"], binary=True, check=False)
        raw = proc.stdout if proc.returncode == 0 else b""
        image = self._decode_png(raw)

        # Fallback for older ADB builds where exec-out is unavailable or altered.
        if image is None:
            fallback = self._run(["shell", "screencap", "-p"], binary=True, check=True)
            fixed = fallback.stdout.replace(b"\r\n", b"\n")
            image = self._decode_png(fixed)

        if image is None:
            raise AdbError("Failed to decode screenshot PNG returned by ADB.")
        return image

    @staticmethod
    def _decode_png(raw: bytes) -> Optional[np.ndarray]:
        if not raw:
            return None
        # Strip any leading daemon text before the PNG signature.
        png_sig = b"\x89PNG\r\n\x1a\n"
        idx = raw.find(png_sig)
        if idx > 0:
            raw = raw[idx:]
        arr = np.frombuffer(raw, dtype=np.uint8)
        image = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        return image

    def dump_ui_xml(self, remote_path: str = "/sdcard/firearena_ui.xml") -> str:
        """Dump native Android UI hierarchy (useful for Google account picker popups)."""
        self.shell("uiautomator", "dump", remote_path, timeout=15.0)
        xml_text = self.shell("cat", remote_path, timeout=10.0)
        if "<hierarchy" not in xml_text:
            raise AdbError("UI dump did not return valid XML hierarchy.")
        return xml_text

    def find_text_center(self, target_text: str, exact: bool = False) -> Optional[Tuple[int, int]]:
        """Find a native Android UI node matching target_text and return its center (x, y)."""
        xml_text = self.dump_ui_xml()
        return find_text_center_in_xml(xml_text, target_text, exact=exact)

    def wait_seconds(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))


def escape_android_input_text(text: str) -> str:
    """Escape characters for Android's `input text` shell command."""
    result_chars: list[str] = []
    special = set(r"""\&;|()<>"'`$!*?[]{}~#""")
    for ch in text:
        if ch == " ":
            result_chars.append("%s")
        elif ch in special:
            result_chars.append(f"\\{ch}")
        else:
            result_chars.append(ch)
    return "".join(result_chars)


def find_input_field_center_in_xml(xml_text: str) -> Optional[Tuple[int, int]]:
    """Return the center (x, y) of the first enabled EditText node in UI XML."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise AdbError(f"Could not parse UI dump XML: {exc}") from exc
    for node in root.iter("node"):
        cls = (node.attrib.get("class") or "").lower()
        enabled = (node.attrib.get("enabled") or "true").lower() == "true"
        if enabled and ("edittext" in cls):
            match = _BOUNDS_RE.search(node.attrib.get("bounds", ""))
            if match:
                x1, y1, x2, y2 = map(int, match.groups())
                return ((x1 + x2) // 2, (y1 + y2) // 2)
    return None


def find_first_email_node_center(xml_text: str) -> Optional[Tuple[int, int]]:
    """Return the center (x, y) of the first node containing an '@' email string."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise AdbError(f"Could not parse UI dump XML: {exc}") from exc
    for node in root.iter("node"):
        text = (node.attrib.get("text") or "").strip()
        if "@" in text and "." in text and " " not in text:
            match = _BOUNDS_RE.search(node.attrib.get("bounds", ""))
            if match:
                x1, y1, x2, y2 = map(int, match.groups())
                return ((x1 + x2) // 2, (y1 + y2) // 2)
    return None


def is_google_2fa_or_verification(xml_text: str) -> bool:
    """Detect common Google 2FA, OTP, CAPTCHA, or security verification screens."""
    lowered = xml_text.lower()
    keywords = (
        "2-step verification",
        "verify it's you",
        "verify it\u2019s you",
        "enter the code",
        "verification code",
        "check your",
        "tap yes",
        "google authenticator",
        "get a verification code",
        "captcha",
        "confirm your recovery",
        "i'm not a robot",
    )
    return any(word in lowered for word in keywords)


def find_text_center_in_xml(
    xml_text: str, target_text: str, exact: bool = False
) -> Optional[Tuple[int, int]]:
    """Parse UIAutomator XML and return the center (x, y) of a matching text node."""
    needle = target_text.strip().lower()
    if not needle:
        return None
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise AdbError(f"Could not parse UI dump XML: {exc}") from exc

    for node in root.iter("node"):
        candidates = [
            (node.attrib.get("text") or "").strip().lower(),
            (node.attrib.get("content-desc") or "").strip().lower(),
        ]
        matched = any(
            (c == needle if exact else needle in c) for c in candidates if c
        )
        if not matched:
            continue
        bounds = node.attrib.get("bounds", "")
        match = _BOUNDS_RE.search(bounds)
        if match:
            x1, y1, x2, y2 = map(int, match.groups())
            return ((x1 + x2) // 2, (y1 + y2) // 2)
    return None
