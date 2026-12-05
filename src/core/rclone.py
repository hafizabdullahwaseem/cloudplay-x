"""Lightweight rclone command wrapper.

CloudPlay X Linux talks to remote / cloud storage through the ``rclone``
CLI, exposed here via the standard-library ``subprocess`` module. No
third-party packages are required.

API
---
is_rclone_installed()     -> bool
rclone_version()          -> (installed: bool, summary: str)
list_remotes()            -> list[str]   (remote names, '' on failure)
mount(remote, mount_point, flags=())   -> subprocess.Popen
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from src.core.redact import redact

RCLONE_BINARY = "rclone"
_DEFAULT_TIMEOUT = 15


def is_rclone_installed() -> bool:
    """Return True when an ``rclone`` executable is available on PATH."""
    return shutil.which(RCLONE_BINARY) is not None


def _find_rclone() -> str | None:
    """Resolve the rclone executable without touching the shell."""
    return shutil.which(RCLONE_BINARY)


def rclone_version() -> tuple[bool, str]:
    """Probe ``rclone version`` and return ``(installed, first-line)``."""
    exe = _find_rclone()
    if exe is None:
        return False, ""
    try:
        proc = subprocess.run(
            [exe, "version"],
            capture_output=True,
            text=True,
            timeout=_DEFAULT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return False, ""
    if proc.returncode == 0:
        lines = proc.stdout.strip().splitlines()
        return True, (lines[0] if lines else exe)
    detail = proc.stderr.strip().splitlines()
    return False, (detail[-1] if detail else "rclone exited with an error")


def list_remotes() -> list[str]:
    """Run ``rclone listremotes`` and return the discovered remote names.

    Returns an empty list when rclone is missing or the command fails.
    """
    exe = _find_rclone()
    if exe is None:
        return []
    try:
        proc = subprocess.run(
            [exe, "listremotes"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    remotes: list[str] = []
    for raw in proc.stdout.splitlines():
        name = raw.strip().rstrip(":")
        if name:
            remotes.append(name)
    return remotes


def _log_file() -> Path:
    """Persistent log location for background mount output."""
    log = Path.home() / ".cloudplay" / "rclone-mount.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    return log


def mount(
    remote: str,
    mount_point: str | Path,
    flags: tuple[str, ...] = (),
) -> subprocess.Popen:
    """Mount *remote* at *mount_point* in the background.

    The rclone process is detached (stdin from /dev/null, stdout/stderr
    appended to ~/.cloudplay/rclone-mount.log) so the caller does not
    block.  Returns the ``Popen`` handle, which can be terminated with
    ``proc.terminate()`` / ``proc.wait()``.

    Raises ``FileNotFoundError`` when rclone is not installed.
    """
    exe = _find_rclone()
    if exe is None:
        raise FileNotFoundError(
            "rclone is not installed or not on PATH; run 'rclone mount "
            f"remote:path {mount_point}' manually"
        )
    cmd = [exe, "mount", remote, str(Path(mount_point).expanduser())] + list(flags)
    with _log_file().open("a") as log:
        # argv is constructed explicitly above; no shell is involved.
        return subprocess.Popen(  # noqa: S603
            cmd,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )


def stat_remote(source: str, timeout: int = 60) -> dict:
    """Read-only metadata for one remote object (``rclone lsjson --stat``).

    Returns ``{"size": int|None, "is_dir": bool, "error": str|None}``.
    Never downloads anything.  ``size`` is None when it cannot be learned.
    """
    exe = _find_rclone()
    if exe is None:
        return {"size": None, "is_dir": False, "error": "rclone is not installed"}
    import json as _json
    try:
        proc = subprocess.run(
            [exe, "lsjson", "--stat", "--no-modtime", "--no-mimetype", "--", source],
            capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"size": None, "is_dir": False, "error": type(exc).__name__}
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        return {"size": None, "is_dir": False,
                "error": detail[-1] if detail else f"rclone exited {proc.returncode}"}
    try:
        item = _json.loads(proc.stdout)
        size = item.get("Size")
        is_dir = bool(item.get("IsDir"))
        # rclone reports -1 when a backend cannot tell the size.
        size = int(size) if isinstance(size, int) and size >= 0 else None
        return {"size": size, "is_dir": is_dir, "error": None}
    except (ValueError, AttributeError):
        return {"size": None, "is_dir": False, "error": "unreadable rclone output"}


def list_remote_files(source: str, timeout: int = 300) -> list:
    """Recursive, read-only file listing (``rclone lsjson -R --files-only``)."""
    exe = _find_rclone()
    if exe is None:
        raise RuntimeError("rclone is not installed")
    import json as _json
    proc = subprocess.run(
        [exe, "lsjson", "-R", "--files-only", "--no-modtime", "--no-mimetype",
         "--", source], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()
        raise RuntimeError(tail[-1] if tail else f"rclone exited {proc.returncode}")
    return _json.loads(proc.stdout)



# ----------------------------------------------------------------------
# Phase 5.3: controlled rclone runner and read-only helpers
# ----------------------------------------------------------------------
class RcloneError(Exception):
    """rclone failed.  ``code`` is a stable machine code, the message is
    already redacted and safe to show."""

    def __init__(self, message, code="rclone_error", returncode=None):
        super().__init__(message)
        self.code = code
        self.returncode = returncode
        self.detail = ""


def classify(text: str) -> str:
    """Map rclone's error text to a stable code (heuristic, documented)."""
    t = (text or "").lower()
    if any(k in t for k in ("invalid_grant", "expired or revoked", "token has expired", "token expired",
                            "failed to refresh token")):
        return "auth_expired"
    if "couldn't fetch token" in t and not any(k in t for k in (
            "no such host", "dial tcp", "network is unreachable", "i/o timeout", "connection refused",
            "temporary failure in name resolution", "no route to host")):
        return "auth_expired"            # token refresh was refused (not an offline machine)
    if any(k in t for k in ("no such host", "dial tcp", "network is unreachable", "i/o timeout",
                            "connection refused", "no route to host", "temporary failure in name resolution")):
        return "network"                 # offline beats a generic "oauth2"/"couldn't fetch token" mention
    if any(k in t for k in ("401", "403", "unauthorized", "couldn't fetch token", "oauth2", "authentication failed",
                            "permission denied (publickey", "login failed", "bad credentials",
                            "failed to authenticate", "invalid credentials", "access denied")):
        return "auth_failed"
    if any(k in t for k in ("no such host", "dial tcp", "connection refused", "network is unreachable",
                            "i/o timeout", "tls handshake", "connection reset", "no route to host",
                            "temporary failure in name resolution")):
        return "network"
    if any(k in t for k in ("directory not found", "object not found", "not found", "no such file",
                            "404")):
        return "not_found"
    if "timeout" in t or "deadline exceeded" in t:
        return "timeout"
    return "unknown"


FRIENDLY = {
    "auth_expired": "The sign-in for this account has expired or was revoked. Reconnect the account to continue.",
}
_CLI_ADVICE = re.compile(r"\s*[-–]?\s*(maybe it has expired\?)?\s*[-–]?\s*refresh with \"rclone config[^\"]*\"", re.I)


def friendly(code: str, raw: str) -> str:
    """User-facing text: a plain sentence for known codes; otherwise rclone's last line with
    any terminal-command advice removed (the GUI offers buttons instead)."""
    if code in FRIENDLY:
        return FRIENDLY[code]
    return _CLI_ADVICE.sub("", raw).strip()[:400]


def _last_line(text: str) -> str:
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    err = [l for l in lines if "ERROR" in l or "Failed" in l or "failed" in l]
    return redact((err or lines or ["rclone exited with an error"])[-1])[:400]


def run(args, *, timeout=30, input_text=None, env_extra=None):
    """Run rclone with an argument ARRAY (never a shell).  Returns the
    CompletedProcess; raises RcloneError for a missing binary or a timeout."""
    exe = _find_rclone()
    if exe is None:
        raise RcloneError("rclone is not installed. Install it with your software centre "
                          "(package: rclone) and restart CLOUDPLAY X.", code="rclone_missing")
    env = dict(os.environ)
    env.update(env_extra or {})
    kw = {"input": input_text} if input_text is not None else {"stdin": subprocess.DEVNULL}
    try:
        return subprocess.run([exe, "--ask-password=false", *map(str, args)],
                              capture_output=True, text=True, timeout=timeout, env=env, **kw)
    except subprocess.TimeoutExpired:
        raise RcloneError(f"rclone did not answer within {timeout} seconds.", code="timeout")
    except OSError as exc:
        raise RcloneError(f"rclone could not be started ({type(exc).__name__}).", code="rclone_missing")


def run_checked(args, **kw):
    proc = run(args, **kw)
    if proc.returncode != 0:
        raw = _last_line(proc.stderr or proc.stdout)
        code = classify(proc.stderr or proc.stdout)
        err = RcloneError(friendly(code, raw), code=code, returncode=proc.returncode)
        err.detail = raw                                  # redacted technical line, shown only under "Technical detail"
        raise err
    return proc


def config_path():
    """Path of the rclone configuration file (it may not exist yet)."""
    proc = run_checked(["config", "file"], timeout=15)
    lines = [l.strip() for l in proc.stdout.splitlines() if l.strip()]
    return Path(lines[-1]) if lines else None


_prov_cache = {"at": 0.0, "exe": None, "value": None}


def providers_raw(max_age=300.0):
    """``rclone config providers`` (the backends THIS rclone supports)."""
    exe = _find_rclone()
    now = time.monotonic()
    if _prov_cache["value"] is not None and _prov_cache["exe"] == exe and now - _prov_cache["at"] < max_age:
        return _prov_cache["value"]
    data = json.loads(run_checked(["config", "providers"], timeout=30).stdout)
    _prov_cache.update(at=now, exe=exe, value=data)
    return data


def remotes_long():
    """``[(name, type)]`` of every remote in the config (no values)."""
    proc = run_checked(["listremotes", "--long"], timeout=30)
    out = []
    for raw in proc.stdout.splitlines():
        if ":" not in raw:
            continue
        name, _, typ = raw.partition(":")
        if name.strip():
            out.append((name.strip(), typ.strip()))
    return out


def obscure(secret: str) -> str:
    """Obscure a password via stdin (never on the command line)."""
    return run_checked(["obscure", "-"], input_text=secret, timeout=15).stdout.strip()


def lsjson(spec, *, recursive=False, max_depth=None, dirs_only=False, stat=False,
           files_only=False, timeout=60):
    """Read-only listing.  Returns a list (or a dict for ``stat``)."""
    args = ["lsjson", "--no-mimetype=false"] if False else ["lsjson"]
    if stat:
        args.append("--stat")
    if recursive:
        args.append("-R")
    if max_depth is not None:
        args += ["--max-depth", str(int(max_depth))]
    if dirs_only:
        args.append("--dirs-only")
    if files_only:
        args.append("--files-only")
    args += ["--timeout", "30s", "--contimeout", "15s", "--low-level-retries", "2",
             "--retries", "1", "--", spec]
    proc = run_checked(args, timeout=timeout)
    try:
        return json.loads(proc.stdout or ("{}" if stat else "[]"))
    except ValueError:
        raise RcloneError("rclone returned an unreadable listing.", code="unknown")


def about(spec, timeout=30):
    """Quota information, or None when the backend cannot report it."""
    try:
        proc = run(["about", "--json", "--timeout", "20s", "--contimeout", "10s",
                    "--low-level-retries", "1", "--retries", "1", "--", spec], timeout=timeout)
    except RcloneError:
        return None
    if proc.returncode != 0:
        return None
    try:
        d = json.loads(proc.stdout)
    except ValueError:
        return None
    return {"total": d.get("total"), "used": d.get("used"), "free": d.get("free")}


def mkdir(spec, timeout=60):
    run_checked(["mkdir", "--timeout", "30s", "--contimeout", "15s", "--retries", "1", "--", spec],
                timeout=timeout)


def delete_remote_config(name):
    """Remove one remote's section from rclone's config.  Cloud data is not touched."""
    run_checked(["config", "delete", name], timeout=30)
