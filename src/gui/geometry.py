"""Window geometry: responsive default, sane minimum, remembered size."""
import json
from pathlib import Path

from src.core import appdirs

TARGET_W, TARGET_H = 1280, 720         # design target
MIN_W, MIN_H = 720, 480                # smallest useful window
SCREEN_FRACTION = 0.92                 # leave room for panels/title bars
FILE_NAME = "window.json"


def _clamp(v, lo, hi):
    return max(lo, min(v, hi))


def compute_geometry(screen_w, screen_h, saved=None) -> dict:
    """Return ``{"width","height","min_width","min_height","maximized"}``.

    Never larger than the usable screen (so a 1366x768 or smaller display
    is respected); the minimum shrinks below MIN_* on tiny screens.
    """
    try:
        sw, sh = int(screen_w), int(screen_h)
    except (TypeError, ValueError):
        sw, sh = TARGET_W, TARGET_H
    if sw < 320 or sh < 240:
        sw, sh = TARGET_W, TARGET_H          # nonsense report: assume target
    max_w, max_h = int(sw * SCREEN_FRACTION), int(sh * SCREEN_FRACTION)
    min_w, min_h = min(MIN_W, max_w), min(MIN_H, max_h)
    w, h, maximized = TARGET_W, TARGET_H, False
    if isinstance(saved, dict):
        try:
            w, h = int(saved["width"]), int(saved["height"])
            maximized = bool(saved.get("maximized", False))
        except (KeyError, TypeError, ValueError):
            w, h, maximized = TARGET_W, TARGET_H, False
    return {"width": _clamp(w, min_w, max_w), "height": _clamp(h, min_h, max_h),
            "min_width": min_w, "min_height": min_h, "maximized": maximized}


def load_saved(state_dir=None):
    path = Path(state_dir or appdirs.state_dir()) / FILE_NAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def save(width, height, maximized=False, state_dir=None) -> None:
    """Best effort: a failure to remember the size must never break exit."""
    path = Path(state_dir or appdirs.state_dir()) / FILE_NAME
    try:
        appdirs.atomic_write_text(path, json.dumps(
            {"width": int(width), "height": int(height),
             "maximized": bool(maximized)}), mode=0o600)
    except (OSError, ValueError, TypeError):
        pass
