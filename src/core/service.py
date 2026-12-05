"""Install / uninstall the canonical ``cloudplayx.service`` systemd user unit.

One service name everywhere.  The legacy ``hermes-cloudplayx.service`` unit
(written by earlier versions) is migrated away, but only if its content
proves it belongs to this application - unrelated units are never touched.
"""
import os
import shutil
import subprocess
from pathlib import Path

from src.core import appdirs

SERVICE_NAME = "cloudplayx.service"
LEGACY_NAME = "hermes-cloudplayx.service"
OWN_MARKER = "Description=CloudPlay X Linux JSON REST API"
TEMPLATE = Path(__file__).resolve().parent / "services" / SERVICE_NAME
APP_ROOT = Path(__file__).resolve().parents[2]


class ServiceError(Exception):
    """A user-presentable failure (message says what to do)."""


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".config"
    return root / "systemd" / "user"


def _esc(value: str) -> str:
    """Make *value* safe inside a unit file (no newlines, %-specifiers off)."""
    if any(c in value for c in "\n\r\x00") or '"' in value:
        raise ServiceError(f"unsafe character in path: {value!r}")
    return value.replace("%", "%%")


def default_python() -> str:
    for cand in ("/usr/bin/python3", shutil.which("python3") or ""):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise ServiceError("python3 not found; install it with: sudo apt install python3")


def render_unit(app_root=None, python=None, data_dir=None, port=8000) -> str:
    try:
        template = TEMPLATE.read_text(encoding="utf-8")
    except OSError as exc:
        raise ServiceError(f"service template not found: {TEMPLATE} ({exc})")
    if not (isinstance(port, int) and 1 <= port <= 65535):
        raise ServiceError(f"invalid port: {port!r}")
    python = python or default_python()
    if any(c.isspace() for c in python):
        raise ServiceError("the python3 path must not contain whitespace")
    return (template
            .replace("@APP_ROOT@", _esc(str(app_root or APP_ROOT)))
            .replace("@PYTHON@", _esc(python))
            .replace("@DATA_DIR@", _esc(str(data_dir or appdirs.data_dir())))
            .replace("@PORT@", str(port)))


class _Systemctl:
    def __init__(self, runner=subprocess.run, which=shutil.which):
        self.runner, self.which = runner, which

    @property
    def available(self) -> bool:
        return self.which("systemctl") is not None

    def run(self, *args):
        try:
            return self.runner(["systemctl", "--user", *args],
                               capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ServiceError(f"systemctl could not be run: {exc}")

    def reachable(self) -> bool:
        return self.run("show-environment").returncode == 0

    def active(self, name) -> bool:
        return self.run("is-active", name).returncode == 0

    def enabled(self, name) -> bool:
        r = self.run("is-enabled", name)
        return r.returncode == 0 and (r.stdout or "").strip() in (
            "enabled", "enabled-runtime", "linked", "linked-runtime", "alias")


def _own_unit(path: Path) -> bool:
    try:
        return OWN_MARKER in path.read_text(encoding="utf-8")
    except OSError:
        return False


def _retire(sc, name, say) -> bool:
    """Stop, disable and remove one of *our* units.  Returns True if it
    existed.  A same-named unit that is not ours is left alone."""
    path = unit_dir() / name
    exists = path.is_file()
    if exists and not _own_unit(path):
        say(f"{name}: not created by CloudPlay X; left untouched")
        return False
    if sc is not None:
        if sc.active(name):
            r = sc.run("stop", name)
            if r.returncode != 0:
                raise ServiceError(f"could not stop {name}: {(r.stderr or '').strip()}")
            say(f"stopped {name}")
            exists = True
        if sc.enabled(name):
            r = sc.run("disable", name)
            if r.returncode != 0:
                raise ServiceError(f"could not disable {name}: {(r.stderr or '').strip()}")
            say(f"disabled {name}")
            exists = True
    if path.is_file():
        try:
            path.unlink()
        except OSError as exc:
            raise ServiceError(f"cannot remove {path}: {exc}")
        say(f"removed {path}")
        exists = True
    return exists


def install(port=8000, start=True, runner=subprocess.run, which=shutil.which,
            say=print, app_root=None) -> Path:
    """Write ``cloudplayx.service``, then enable (and optionally start) it."""
    sc = _Systemctl(runner, which)
    content = render_unit(app_root=app_root, port=port)
    appdirs.ensure_private_dir(appdirs.data_dir())
    udir = unit_dir()
    try:
        udir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ServiceError(f"cannot create {udir}: {exc}")
    if not sc.available:
        raise ServiceError("systemd is not available (systemctl not found); "
                           "run the API with: cloudplay serve-api")
    if not sc.reachable():
        raise ServiceError("the systemd user manager is not reachable (no login "
                           "session?). Log in graphically or run: loginctl enable-linger $USER")
    if _retire(sc, LEGACY_NAME, say):
        say(f"migrated the legacy {LEGACY_NAME} to {SERVICE_NAME}")
    path = udir / SERVICE_NAME
    if path.exists() and not _own_unit(path):
        raise ServiceError(f"{path} exists and was not created by CloudPlay X; not overwriting")
    appdirs.atomic_write_text(path, content, mode=0o644)
    for args in (("daemon-reload",), ("enable", SERVICE_NAME)):
        r = sc.run(*args)
        if r.returncode != 0:
            raise ServiceError(f"systemctl --user {' '.join(args)} failed: {(r.stderr or '').strip()}")
    if start:
        r = sc.run("restart", SERVICE_NAME)       # restart: picks up an upgraded install
        if r.returncode != 0:
            raise ServiceError(f"could not start {SERVICE_NAME}: {(r.stderr or '').strip()} "
                               f"(see: journalctl --user -u cloudplayx)")
    say(f"installed {path}" + (" - enabled and started" if start else " - enabled (not started)"))
    return path


def uninstall(runner=subprocess.run, which=shutil.which, say=print) -> bool:
    """Idempotent.  Keeps the database and cache.  Returns True if anything
    was removed."""
    sc = _Systemctl(runner, which)
    if not sc.available:
        say("systemd is not available; only the unit files are removed")
        use = None
    elif not sc.reachable():
        say("the systemd user manager is not reachable; only the unit files are removed")
        use = None
    else:
        use = sc
    removed = False
    for name in (SERVICE_NAME, LEGACY_NAME):
        removed |= _retire(use, name, say)
    if removed and use is not None:
        r = use.run("daemon-reload")
        if r.returncode != 0:
            raise ServiceError(f"systemctl --user daemon-reload failed: {(r.stderr or '').strip()}")
        say("reloaded the systemd user manager")
    if not removed:
        say("cloudplayx.service is not installed; nothing to do")
    say(f"your data in {appdirs.data_dir()} was kept")
    return removed
