"""Exact-origin classification for the desktop window's navigation policy.

``startswith(url)`` is not an origin check (``http://127.0.0.1:8000.evil.com``
and ``http://127.0.0.1:80001`` both start with ``http://127.0.0.1:8000``).
This module parses the URI and compares scheme, hostname and effective port.
"""
from urllib.parse import urlsplit

LOCAL = "local"        # stay in the app window
EXTERNAL = "external"  # legitimate http(s) link: open in the system browser
REJECT = "reject"      # javascript:, file:, data:, custom schemes, malformed

_DEFAULT_PORTS = {"http": 80, "https": 443}
_MAX_URI = 4096


def parse_origin(url: str):
    """(scheme, hostname, effective_port) of an http(s) URL, else None."""
    if not isinstance(url, str) or not url or len(url) > _MAX_URI:
        return None
    if any(ord(c) < 0x21 or ord(c) == 0x7f for c in url):  # spaces/control chars
        return None
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS:
            return None
        host = parts.hostname
        if not host or parts.username is not None or parts.password is not None:
            return None
        port = parts.port or _DEFAULT_PORTS[scheme]
    except ValueError:
        return None
    return scheme, host.lower(), port


def classify(uri: str, local_origin) -> str:
    """Classify *uri* against *local_origin* = (scheme, host, port)."""
    origin = parse_origin(uri)
    if origin is None:
        return REJECT
    return LOCAL if origin == tuple(local_origin) else EXTERNAL
