from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import cv2
import numpy as np


class ScreenState(str, Enum):
    LOGIN = "LOGIN"
    LOGIN_MORE = "LOGIN_MORE"
    GOOGLE_PICKER = "GOOGLE_PICKER"
    TAP_TO_BEGIN = "TAP_TO_BEGIN"
    LOBBY = "LOBBY"
    SETTINGS = "SETTINGS"
    LOGOUT_CONFIRM = "LOGOUT_CONFIRM"
    PROFILE = "PROFILE"
    POPUP = "POPUP"
    VERIFICATION_REQUIRED = "VERIFICATION_REQUIRED"
    LOADING = "LOADING"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class MatchResult:
    name: str
    score: float
    center: Tuple[int, int]
    box: Tuple[int, int, int, int]  # (x, y, w, h)


class ScreenDetector:
    """OpenCV template-matching detector for Free Fire screens (1280x720)."""

    def __init__(
        self,
        templates_dir: Path,
        default_threshold: float = 0.80,
    ) -> None:
        self.templates_dir = templates_dir
        self.default_threshold = default_threshold
        self._cache: Dict[str, np.ndarray] = {}

    def clear_cache(self) -> None:
        self._cache.clear()

    def load_template(self, relative_path: str) -> Optional[np.ndarray]:
        """Load a template PNG relative to templates_dir (cached)."""
        key = relative_path.replace("\\", "/")
        if key in self._cache:
            return self._cache[key]

        full_path = self.templates_dir / key
        if not full_path.exists():
            return None
        image = cv2.imread(str(full_path), cv2.IMREAD_COLOR)
        if image is None:
            return None
        self._cache[key] = image
        return image

    def match(
        self,
        screen: np.ndarray,
        relative_path: str,
        threshold: Optional[float] = None,
        roi: Optional[Tuple[int, int, int, int]] = None,
    ) -> Optional[MatchResult]:
        """Find a template inside screen (or optional (x, y, w, h) region)."""
        template = self.load_template(relative_path)
        if template is None:
            return None

        th, tw = template.shape[:2]
        offset_x, offset_y = 0, 0
        search = screen
        if roi is not None:
            rx, ry, rw, rh = roi
            rx = max(0, rx)
            ry = max(0, ry)
            search = screen[ry : ry + rh, rx : rx + rw]
            offset_x, offset_y = rx, ry

        sh, sw = search.shape[:2]
        if sh < th or sw < tw:
            return None

        result = cv2.matchTemplate(search, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)

        min_score = self.default_threshold if threshold is None else threshold
        if float(max_val) < min_score:
            return None

        x = int(max_loc[0] + offset_x)
        y = int(max_loc[1] + offset_y)
        center = (x + tw // 2, y + th // 2)
        return MatchResult(
            name=relative_path,
            score=float(max_val),
            center=center,
            box=(x, y, tw, th),
        )

    def match_any(
        self,
        screen: np.ndarray,
        relative_paths: Iterable[str],
        threshold: Optional[float] = None,
    ) -> Optional[MatchResult]:
        """Return the highest-scoring match among candidate templates."""
        best: Optional[MatchResult] = None
        for rel_path in relative_paths:
            found = self.match(screen, rel_path, threshold=threshold)
            if found is not None and (best is None or found.score > best.score):
                best = found
        return best

    def list_templates(self, subfolder: str) -> List[str]:
        """Return relative PNG paths inside a template subfolder."""
        target = self.templates_dir / subfolder
        if not target.exists():
            return []
        return sorted(
            f"{subfolder}/{p.name}"
            for p in target.iterdir()
            if p.is_file() and p.suffix.lower() == ".png"
        )

    def detect_state(
        self,
        screen: np.ndarray,
        foreground_package: Optional[str] = None,
    ) -> Tuple[ScreenState, Optional[MatchResult]]:
        """Identify the current game screen state in priority order."""
        # Native Google account picker overlay (outside Unity canvas).
        # Do NOT include Chrome/browsers here so a Facebook web login is never
        # mistaken for the Google account picker.
        if foreground_package and "com.google.android.gms" in foreground_package:
            return (ScreenState.GOOGLE_PICKER, None)

        # Priority order avoids mistaking popups/confirm dialogs for the lobby behind them.
        checks: List[Tuple[ScreenState, List[str], float]] = [
            (ScreenState.LOGOUT_CONFIRM, ["settings/logout_confirm_ok.png"], 0.80),
            (ScreenState.SETTINGS, ["settings/logout_btn.png"], 0.80),
            (ScreenState.PROFILE, ["lobby/profile_marker.png"], 0.78),
            (ScreenState.LOGIN_MORE, ["login/google_btn.png"], 0.78),
            (
                ScreenState.LOGIN,
                ["login/more_btn.png", "login/facebook_btn.png", "login/guest_btn.png"],
                0.78,
            ),
            (
                ScreenState.TAP_TO_BEGIN,
                ["login/prelobby_logout_btn.png", "login/tap_to_begin.png"],
                0.78,
            ),
        ]
        for state, paths, threshold in checks:
            found = self.match_any(screen, paths, threshold=threshold)
            if found is not None:
                return (state, found)

        # Check popup close/confirm buttons BEFORE LOBBY so semi-transparent
        # overlays (e.g. "LV. 2 REACHED", "YOU'VE UNLOCKED") are never mistaken
        # for a clean clickable Lobby.
        popup_templates = self.list_templates("popups")
        if popup_templates:
            found = self.match_any(screen, popup_templates, threshold=0.80)
            if found is not None:
                return (ScreenState.POPUP, found)

        lobby_match = self.match_any(screen, ["lobby/settings_icon.png"], threshold=0.80)
        if lobby_match is not None:
            x, y, w, h = lobby_match.box
            patch = screen[y : y + h, x : x + w]
            # Behind a dark translucent popup or tooltip, the gear icon drops below ~80 max brightness.
            if patch.size > 0 and int(patch.max()) >= 120:
                return (ScreenState.LOBBY, lobby_match)

        return (ScreenState.UNKNOWN, None)
