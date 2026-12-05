"""Input validators shared by the cloud modules (all raise CloudError 400)."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from .errors import CloudError

REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def valid_remote_name(name) -> str:
    if not isinstance(name, str) or not REMOTE_NAME_RE.match(name):
        raise CloudError(
            "Remote names must start with a letter or digit and may only contain "
            "letters, digits, '_' and '-' (at most 40 characters).",
            code="invalid_remote_name")
    return name


def clean_text(value, label, *, max_len=80, min_len=1) -> str:
    if not isinstance(value, str):
        raise CloudError(f"{label} must be text.", code="invalid_input")
    v = value.strip()
    if _CTRL.search(v):
        raise CloudError(f"{label} must not contain control characters.", code="invalid_input")
    if not (min_len <= len(v) <= max_len):
        raise CloudError(f"{label} must be {min_len}-{max_len} characters.", code="invalid_input")
    return v


def norm_remote_path(path) -> str:
    """Normalise a path *inside* a remote: no leading '/', no '.'/'..' parts."""
    if path is None:
        return ""
    if not isinstance(path, str) or len(path) > 1024 or _CTRL.search(path):
        raise CloudError("The folder path is invalid.", code="invalid_path")
    parts = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise CloudError("The folder path must not contain '..'.", code="invalid_path")
        parts.append(part)
    return "/".join(parts)


def valid_entry_name(name) -> str:
    """A single file/folder name (no separators)."""
    if not isinstance(name, str):
        raise CloudError("The name must be text.", code="invalid_name")
    n = name.strip()
    if not n or len(n) > 255 or n in (".", "..") or "/" in n or "\\" in n or _CTRL.search(n):
        raise CloudError("Use a name of 1-255 characters without '/' or control characters.",
                         code="invalid_name")
    return n


def slug(text, fallback="drive", max_len=30) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", str(text)).strip("-")[:max_len].strip("-")
    return s or fallback


def int_in(value, label, lo, hi) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise CloudError(f"{label} must be a whole number between {lo} and {hi}.",
                         code="invalid_options")
    return value
