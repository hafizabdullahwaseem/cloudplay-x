"""Identify and manage a running CLOUDPLAY X API instance.

Why: a port that answers HTTP is not proof it is *our* API.  An instance
records ``instance.json`` (0600) in the data directory with a random
instance id and its pid; a client only trusts it when

* the pid is alive, and
* ``GET /api/identity`` on the recorded loopback port returns that same
  instance id and pid.

Two owners exist:

``service``  started by systemd (persistent mode); never stopped by a GUI;
``gui``      started by the desktop launcher (standalone mode); only this
             owner has a shutdown token.
"""
import contextlib
import fcntl
import json
import os
import secrets
import signal
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from src.core import appdirs

REGISTRY_NAME = "instance.json"
LOCK_NAME = "launcher.lock"
APP_ID = "cloudplayx"


def registry_path() -> Path:
    return appdirs.data_dir() / REGISTRY_NAME


def db_id(db_path) -> str:
    """Short stable id of a database *location* (never its content)."""
    import hashlib
    try:
        real = os.path.realpath(str(db_path))
    except (OSError, ValueError):
        real = str(db_path)
    return hashlib.sha256(real.encode("utf-8")).hexdigest()[:16]


def new_instance_id() -> str:
    return uuid.uuid4().hex


def new_shutdown_token() -> str:
    return secrets.token_urlsafe(32)


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True      # exists, owned by someone else
    except (OSError, ValueError, TypeError):
        return False


def write_registry(info: dict) -> None:
    appdirs.atomic_write_text(registry_path(), json.dumps(info, sort_keys=True))


def read_registry():
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def remove_registry_if_mine(instance_id: str) -> None:
    """Remove the registry only if it still describes *this* instance."""
    info = read_registry()
    if info and info.get("instance_id") == instance_id:
        try:
            registry_path().unlink()
        except OSError:
            pass


def public_view(info: dict) -> dict:
    """Registry minus secrets (safe to log or return)."""
    return {k: v for k, v in info.items() if k != "shutdown_token"}


def fetch_identity(port: int, timeout: float = 2.0):
    url = f"http://127.0.0.1:{int(port)}/api/identity"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return None
            data = json.loads(r.read(4096).decode("utf-8", "replace"))
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def verify_instance(info) -> bool:
    """True only for a live instance that proves it is the one recorded."""
    if not isinstance(info, dict):
        return False
    try:
        port = int(info["port"])
        if not (0 < port < 65536):
            return False
    except (KeyError, TypeError, ValueError):
        return False
    if info.get("host", "127.0.0.1") != "127.0.0.1":
        return False
    if not pid_alive(info.get("pid")):
        return False
    ident = fetch_identity(port)
    return bool(ident
                and ident.get("app") == APP_ID
                and ident.get("instance_id") == info.get("instance_id")
                and ident.get("pid") == info.get("pid")
                and ident.get("db_id", "") == info.get("db_id", ""))


def find_running_instance():
    """The verified instance recorded in the registry, or None.

    A stale or forged registry entry is ignored (and, if its pid is dead,
    cleaned up).
    """
    info = read_registry()
    if info is None:
        return None
    if not pid_alive(info.get("pid")):
        with contextlib.suppress(OSError):
            registry_path().unlink()
        return None
    return info if verify_instance(info) else None


@contextlib.contextmanager
def launch_lock():
    """Serialise concurrent launches (two clicks on the menu entry)."""
    appdirs.ensure_private_dir(appdirs.data_dir())
    fd = os.open(str(appdirs.data_dir() / LOCK_NAME),
                 os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def make_info(server, owner: str, instance_id: str, token=None,
              db_id: str = "") -> dict:
    port = server.server_address[1]
    info = {"app": APP_ID, "instance_id": instance_id, "pid": os.getpid(),
            "host": "127.0.0.1", "port": port,
            "url": f"http://127.0.0.1:{port}", "owner": owner,
            "started": int(time.time()), "db_id": db_id}
    if token:
        info["shutdown_token"] = token
    return info


def run_registered(server, owner: str, instance_id: str, db_id: str = "",
                   announce=print, register: bool = True) -> None:
    """serve_forever() with registry upkeep and SIGTERM/SIGINT handling.

    Used by the persistent service (owner="service").  Always removes its
    own registry entry and releases the socket on exit.
    """
    if register:
        write_registry(make_info(server, owner, instance_id, db_id=db_id))

    def _stop(signum, _frame):
        # shutdown() must not be called from the serving thread's own signal
        # context synchronously; hand it to a helper thread.
        import threading
        threading.Thread(target=server.shutdown, daemon=True).start()

    old = {s: signal.signal(s, _stop) for s in (signal.SIGTERM, signal.SIGINT)}
    try:
        server.serve_forever()
    finally:
        for s, h in old.items():
            signal.signal(s, h)
        server.server_close()
        if register:
            remove_registry_if_mine(instance_id)
        announce("API server stopped.")
