"""Secret / home-directory redaction shared by the API, logs and the cloud manager.

Anything that may reach a log, an error message, the audit table or a
response goes through :func:`redact`.  It removes bearer tokens, ``key=value``
style secrets (also inside JSON, including JSON that is itself quoted), OAuth
``state=`` / ``code=`` URL parameters, and replaces the home directory by ``~``.
"""
from __future__ import annotations

import os
import re

_SECRET_RE = re.compile(
    r"(?i)(bearer\s+)[^\s\"']+"
    r"|(\b(?:[a-z_]*token|[a-z_]*secret|password|passwd|pass|api[_-]?key|authorization)"
    r"\\*[\"']?\s*[=:]\s*\\*[\"']?(?:bearer\s+)?)[^\s\\\"',;}&]+"
    r"|([?&#]?\b(?:state|code)=)[A-Za-z0-9_\-.~%]{6,}")


def _home() -> str:
    return os.path.expanduser("~")


def redact(text) -> str:
    """Strip secrets and the user's home directory from *text*."""
    text = str(text)
    home = _home()
    if home and home != "/":
        text = text.replace(home, "~")
    return _SECRET_RE.sub(
        lambda m: (m.group(1) or m.group(2) or m.group(3)) + "[REDACTED]", text)
