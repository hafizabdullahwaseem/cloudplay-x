"""Minimal, line-preserving editor for rclone's INI config file.

Used for the few edits ``rclone config`` cannot do without putting secrets on
a command line: storing an *obscured* password (argv is world-readable in
/proc), and renaming a remote while keeping its OAuth token.  Everything is
atomic (temp file + rename), the file stays 0600, and the previous content is
kept once as ``<config>.cloudplayx-bak``.  Values are never logged.
"""
from __future__ import annotations

import os
import re
import threading
from pathlib import Path

from src.core import appdirs

from .errors import CloudError

LOCK = threading.RLock()
_HEADER = re.compile(r"^\s*\[([^\]]+)\]\s*$")
_KEY = re.compile(r"^\s*([^=\s#;][^=]*?)\s*=")
ENCRYPTED_MAGIC = b"RCLONE_ENCRYPT_V0:"


def is_encrypted(path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(len(ENCRYPTED_MAGIC)) == ENCRYPTED_MAGIC
    except OSError:
        return False


def _read(path) -> str:
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        raise CloudError(f"The rclone configuration could not be read ({type(exc).__name__}).",
                         status=500, code="config_unreadable")


def _write(path, text) -> None:
    path = Path(path)
    if path.exists():
        try:                                   # one rolling safety copy, private
            bak = path.with_name(path.name + ".cloudplayx-bak")
            appdirs.atomic_write_text(bak, path.read_text(encoding="utf-8"), mode=0o600)
        except OSError:
            pass
    appdirs.atomic_write_text(path, text, mode=0o600)


def section_names(path) -> list:
    return [m.group(1) for line in _read(path).splitlines()
            if (m := _HEADER.match(line))]


def section_keys(path, name) -> set:
    """Key *names* only (values are never returned)."""
    keys, inside = set(), False
    for line in _read(path).splitlines():
        m = _HEADER.match(line)
        if m:
            inside = m.group(1) == name
            continue
        if inside and (k := _KEY.match(line)):
            keys.add(k.group(1).strip())
    return keys


def _clean_value(value) -> str:
    v = str(value)
    if any(c in v for c in "\r\n\x00"):
        raise CloudError("A configuration value contains a line break.", code="invalid_input")
    return v


def set_keys(path, name, values: dict) -> None:
    """Set ``key = value`` pairs in an EXISTING section (atomic)."""
    with LOCK:
        lines = _read(path).splitlines()
        start = next((i for i, l in enumerate(lines)
                      if (m := _HEADER.match(l)) and m.group(1) == name), None)
        if start is None:
            raise CloudError("That remote does not exist in the rclone configuration.",
                             status=404, code="remote_missing")
        end = next((i for i in range(start + 1, len(lines)) if _HEADER.match(lines[i])), len(lines))
        for key, value in values.items():
            if not re.fullmatch(r"[A-Za-z0-9_]+", key):
                raise CloudError("Invalid configuration key.", code="invalid_input")
            new = f"{key} = {_clean_value(value)}"
            hit = next((i for i in range(start + 1, end)
                        if (k := _KEY.match(lines[i])) and k.group(1).strip() == key), None)
            if hit is not None:
                lines[hit] = new
            else:
                lines.insert(end, new)
                end += 1
        _write(path, "\n".join(lines) + "\n")


def rename_section(path, old, new) -> None:
    with LOCK:
        lines = _read(path).splitlines()
        names = [m.group(1) for l in lines if (m := _HEADER.match(l))]
        if old not in names:
            raise CloudError("That remote does not exist in the rclone configuration.",
                             status=404, code="remote_missing")
        if new in names:
            raise CloudError("A remote with that name already exists.", status=409,
                             code="duplicate_remote")
        out = [f"[{new}]" if (m := _HEADER.match(l)) and m.group(1) == old else l for l in lines]
        _write(path, "\n".join(out) + "\n")


def ensure_private(path) -> None:
    """chmod 0600 an rclone config we own (rclone itself normally does this)."""
    try:
        st = os.lstat(path)
        if not os.path.islink(path) and st.st_uid == os.getuid() and (st.st_mode & 0o077):
            os.chmod(path, 0o600)
    except OSError:
        pass


def permissions_ok(path) -> bool:
    try:
        return (os.stat(path).st_mode & 0o077) == 0
    except OSError:
        return True            # no file yet: nothing is exposed
