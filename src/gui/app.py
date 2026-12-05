"""CLOUDPLAY X desktop launcher.

Two explicit operating modes
----------------------------
Standalone Desktop Mode (default)
    The launcher *owns* a private API server on a free loopback port.
    Closing the window (or SIGTERM/SIGINT, or the Quit action in browser
    mode) stops that server, joins its thread and releases the socket.

Persistent Service Mode
    If a verified ``cloudplayx.service`` API (or an API owned by another
    launcher) is already running for the same database, the launcher
    *attaches* to it and never stops it.  "Verified" means: live pid and
    ``/api/identity`` returning the instance id recorded in the registry;
    a port that merely answers is never trusted.

The window is GTK3 + WebKit2 (Ubuntu packages).  If it cannot be created
(no python3-gi / WebKit / display, or any construction failure) the
launcher falls back to the system browser with a clear message.
"""
import argparse
import atexit
import json
import logging
import logging.handlers
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from src.core import appdirs, instance
from src.gui import native
from src.gui.origin import parse_origin

APP_NAME = "CLOUDPLAY X"
log = logging.getLogger("cloudplayx.gui")

EXIT_OK, EXIT_BACKEND, EXIT_HEALTH, EXIT_NATIVE, EXIT_BROWSER = 0, 1, 2, 3, 4
DEFAULT_BROWSER_IDLE_SECONDS = 900      # CLOUDPLAY_IDLE_TIMEOUT / --idle-timeout
POLL_SECONDS = 5.0                      # browser-mode supervision interval

# ---------------------------------------------------------------------------
# Logging (no credentials, ever)
# ---------------------------------------------------------------------------
_SECRETS = set()
_PATTERNS = [
    (re.compile(r"(cpx=)[^&\s\"']+"), r"\1[redacted]"),
    (re.compile(r"(?i)(token|api[_-]?key|secret|authorization|password)"
                r"([\"']?\s*[:=]\s*[\"']?)(?:bearer\s+)?[^\s\"',}]+"), r"\1\2[redacted]"),
    (re.compile(r"(?i)(bearer\s+)\S+"), r"\1[redacted]"),
]


def register_secret(value) -> None:
    if value:
        _SECRETS.add(str(value))


def redact(text) -> str:
    out = str(text)
    for secret in _SECRETS:
        out = out.replace(secret, "[redacted]")
    for pat, repl in _PATTERNS:
        out = pat.sub(repl, out)
    return out


class _RedactFilter(logging.Filter):
    def filter(self, record):
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


def setup_logging(verbose=False) -> Path:
    """Log to stderr and to a size-limited file in the state directory."""
    path = appdirs.state_dir() / "launcher.log"
    root = logging.getLogger("cloudplayx")
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    root.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handlers = [logging.StreamHandler(sys.stderr)]
    try:
        appdirs.ensure_private_dir(path.parent)
        handlers.append(logging.handlers.RotatingFileHandler(
            path, maxBytes=256 * 1024, backupCount=1, encoding="utf-8"))
        if path.exists():
            os.chmod(path, 0o600)
    except OSError:
        pass                                    # stderr only
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(_RedactFilter())
        root.addHandler(h)
    return path


def notify_error(title: str, message: str, runner=subprocess.run) -> None:
    """Make a failure visible even with Terminal=false: log + desktop
    notification (notify-send) + stderr."""
    log.error("%s: %s", title, message)
    exe = shutil.which("notify-send")
    if exe:
        try:
            runner([exe, "--app-name", APP_NAME, "--urgency", "critical",
                    title, message[:500]], timeout=5, check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            pass


def open_browser(url: str, opener=webbrowser.open) -> bool:
    try:
        return bool(opener(url))
    except Exception as exc:                    # noqa: BLE001
        log.error("webbrowser.open raised %s", type(exc).__name__)
        return False


# ---------------------------------------------------------------------------
# Environment / data directories
# ---------------------------------------------------------------------------
def apply_default_env() -> None:
    """Per-user data lives outside the (read-only) install directory."""
    d = appdirs.ensure_private_dir(appdirs.data_dir())
    appdirs.ensure_private_dir(d / "cache")
    os.environ.setdefault("CLOUDPLAY_DB", str(d / "cloudplay.db"))
    os.environ.setdefault("CLOUDPLAY_CACHE", str(d / "cache"))


# ---------------------------------------------------------------------------
# Backend (owned server or attached instance)
# ---------------------------------------------------------------------------
class Backend:
    def __init__(self, url, owned=False, server=None, thread=None,
                 instance_id="", token=None, registered=False, owner="gui"):
        self.url, self.owned, self.server, self.thread = url, owned, server, thread
        self.instance_id, self.token, self.registered = instance_id, token, registered
        self.owner = owner
        self._stopped = False
        self._lock = threading.Lock()

    @property
    def origin(self):
        return parse_origin(self.url)

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def stop(self) -> None:
        """Idempotent.  Only ever stops a server this process owns."""
        with self._lock:
            if self._stopped or not self.owned:
                return
            self._stopped = True
        atexit.unregister(self.stop)
        log.info("stopping owned API server")
        try:
            if self.thread is not None and self.thread.is_alive():
                self.server.shutdown()
            if self.thread is not None:
                self.thread.join(5)
        finally:
            try:
                self.server.server_close()
            finally:
                if self.registered:
                    instance.remove_registry_if_mine(self.instance_id)


def start_owned(db_path=None, register=True) -> Backend:
    from src.api import server as api_server
    iid, token = instance.new_instance_id(), instance.new_shutdown_token()
    register_secret(token)
    server, storage = api_server.make_server(
        db_path=db_path, host="127.0.0.1", port=0,
        instance_id=iid, owner="gui", shutdown_token=token)
    appdirs.harden_db_files(storage.db_path)
    started = threading.Event()

    def _serve():
        started.set()
        server.serve_forever()

    thread = threading.Thread(target=_serve, name="cloudplay-api", daemon=True)
    thread.start()
    started.wait(5)
    be = Backend(f"http://127.0.0.1:{server.server_address[1]}", owned=True,
                 server=server, thread=thread, instance_id=iid, token=token,
                 registered=register)
    if register:
        instance.write_registry(instance.make_info(
            server, "gui", iid, token, db_id=instance.db_id(storage.db_path)))
    atexit.register(be.stop)
    return be


def resolve_backend(db_path=None) -> Backend:
    """Attach to a verified running instance for this database, else own one."""
    expected = instance.db_id(db_path or os.environ.get("CLOUDPLAY_DB", ""))
    with instance.launch_lock():
        info = instance.find_running_instance()
        if info and info.get("db_id", "") == expected:
            register_secret(info.get("shutdown_token"))
            log.info("attaching to running instance (owner=%s) at %s",
                     info.get("owner"), info.get("url"))
            return Backend(info["url"], owned=False, token=info.get("shutdown_token"),
                           owner=info.get("owner", "service"),
                           instance_id=info.get("instance_id", ""))
        if info:
            log.warning("a running instance uses a different database; "
                        "starting a private one without registering")
        return start_owned(db_path, register=info is None)


def wait_healthy(url, timeout=10.0, interval=0.2, opener=urllib.request.urlopen):
    """Poll /api/health until it reports a healthy app and database."""
    deadline = time.monotonic() + timeout
    detail = "no response"
    while True:
        try:
            with opener(url + "/api/health", timeout=2) as r:
                data = json.loads(r.read(65536).decode("utf-8", "replace"))
            if r.status == 200 and data.get("app", {}).get("ok") \
                    and data.get("sqlite", {}).get("ok"):
                return True, ""
            detail = "health endpoint reports a problem"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            detail = f"{type(exc).__name__}"
        if time.monotonic() >= deadline:
            return False, detail
        time.sleep(interval)
        interval = min(interval * 1.5, 1.0)


# ---------------------------------------------------------------------------
# Quit a running launcher-owned instance (explicit stop mechanism)
# ---------------------------------------------------------------------------
def quit_running(timeout=5.0) -> int:
    info = instance.find_running_instance()
    if not info:
        print("CLOUDPLAY X is not running.")
        return EXIT_OK
    if info.get("owner") != "gui" or not info.get("shutdown_token"):
        print("The running API is managed by systemd (cloudplayx.service); "
              "stop it with: systemctl --user stop cloudplayx")
        return EXIT_OK
    req = urllib.request.Request(
        info["url"] + "/api/shutdown", data=b"{}", method="POST",
        headers={"X-CloudPlay-Shutdown": info["shutdown_token"],
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except (urllib.error.URLError, OSError) as exc:
        print(f"Could not stop CLOUDPLAY X: {type(exc).__name__}", file=sys.stderr)
        return EXIT_BACKEND
    end = time.monotonic() + timeout
    while time.monotonic() < end and instance.pid_alive(info.get("pid")):
        time.sleep(0.1)
    print("CLOUDPLAY X stopped.")
    return EXIT_OK


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def _idle_limit(args) -> int:
    if args.idle_timeout is not None:
        return max(0, args.idle_timeout)
    try:
        return max(0, int(os.environ.get("CLOUDPLAY_IDLE_TIMEOUT",
                                         DEFAULT_BROWSER_IDLE_SECONDS)))
    except ValueError:
        return DEFAULT_BROWSER_IDLE_SECONDS


def run_browser(be: Backend, args, opener=webbrowser.open, stop_event=None) -> int:
    """Browser fallback lifecycle for an owned server: explicit Quit (UI
    button / `cloudplayx-gui --quit`), signals, optional idle timeout."""
    stop_event = stop_event or threading.Event()
    url = be.url + (f"/#cpx={be.token}" if be.token else "/")
    if not open_browser(url, opener):
        notify_error("Could not open a web browser",
                     f"Open {be.url} manually, or install/choose a default browser "
                     f"(xdg-settings set default-web-browser ...).")
        be.stop()
        return EXIT_BROWSER
    log.info("CLOUDPLAY X running at %s (browser mode)", be.url)
    if not be.owned:
        return EXIT_OK                          # attached: nothing to own
    limit = _idle_limit(args)
    from src.api import server as api_server
    old = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        old[sig] = signal.signal(sig, lambda *_: stop_event.set())
    try:
        while not stop_event.wait(POLL_SECONDS):
            if not be.alive():
                log.info("API server stopped (Quit requested)")
                break
            if limit and time.monotonic() - api_server.last_activity() > limit:
                log.info("no activity for %ss; stopping", limit)
                break
    finally:
        for sig, h in old.items():
            signal.signal(sig, h)
        be.stop()
    return EXIT_OK


def main(argv=None, *, toolkit_loader=native.load_toolkit,
         opener=webbrowser.open) -> int:
    ap = argparse.ArgumentParser(prog="cloudplayx-gui",
                                 description="CLOUDPLAY X desktop application")
    ap.add_argument("--browser", action="store_true",
                    help="use the web browser instead of a native window")
    ap.add_argument("--no-fallback", action="store_true",
                    help="fail instead of opening the browser if the window cannot be created")
    ap.add_argument("--check", action="store_true",
                    help="report which mode would be used, then exit")
    ap.add_argument("--quit", action="store_true",
                    help="stop a running launcher-owned CLOUDPLAY X")
    ap.add_argument("--idle-timeout", type=int, default=None, metavar="SECONDS",
                    help="browser mode: stop after this many idle seconds (0 = never)")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args(argv)

    setup_logging(args.verbose)
    apply_default_env()

    if args.quit:
        return quit_running()

    # ---- decide on the front end (before any resource is created) --------
    tk, napp, native_reason = None, None, None
    if not args.browser:
        try:
            tk = toolkit_loader()
        except native.NativeUnavailable as exc:
            native_reason = exc.reason
    if args.check:
        print("native window:", "available" if tk else f"unavailable - {native_reason or 'not requested'}")
        print("mode:", "native window" if tk else "browser fallback")
        return EXIT_OK
    if native_reason:
        log.warning("native window unavailable: %s", native_reason)
        if args.no_fallback:
            notify_error("CLOUDPLAY X window unavailable", native_reason)
            return EXIT_NATIVE

    if tk is not None:
        napp = native.NativeApp(tk)
        try:
            if napp.register():                 # another window already runs
                log.info("already running; raised the existing window")
                return EXIT_OK
        except native.NativeUnavailable as exc:
            native_reason, tk, napp = exc.reason, None, None
            log.warning("native window unavailable: %s", native_reason)

    # ---- backend ---------------------------------------------------------
    try:
        be = resolve_backend()
    except Exception as exc:                    # noqa: BLE001
        notify_error("CLOUDPLAY X could not start its local service",
                     f"{type(exc).__name__}: {exc}")
        return EXIT_BACKEND
    log.info("backend ready at %s (%s)", be.url,
             "owned" if be.owned else f"attached, owner={be.owner}")

    # Owned servers are always released, whatever happens below.
    try:
        ok, detail = wait_healthy(be.url)
        if not ok:
            notify_error("CLOUDPLAY X service is not healthy", detail)
            return EXIT_HEALTH

        if napp is not None:
            try:
                napp.run(be.url, be.origin,
                         health_check=lambda u: wait_healthy(u, timeout=10),
                         open_external=lambda u: open_browser(u, opener))
                return EXIT_OK
            except native.NativeUnavailable as exc:
                log.warning("native window failed: %s", exc.reason)
                if args.no_fallback:
                    notify_error("CLOUDPLAY X window unavailable", exc.reason)
                    return EXIT_NATIVE
                notify_error("CLOUDPLAY X opened in your browser",
                             f"Native window unavailable: {exc.reason}")
        return run_browser(be, args, opener)
    finally:
        be.stop()


if __name__ == "__main__":
    sys.exit(main())
