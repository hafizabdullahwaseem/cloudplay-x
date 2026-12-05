"""Sync engine for CloudPlay X Linux (Phase 4).

Fetches the *actual* file list of a game from the user's real remote
storage (default remote ``gdrive_main``) via the rclone wrapper, so the
client knows exactly what is available before pre-caching it.

Public API
----------
list_remote_files(remote_name, remote_path)
    List entries under ``remote_name:remote_path`` through the rclone
    wrapper (subprocess + standard library only).
list_game_files(game, remote_name="gdrive_main")
    Resolve a catalogue game's cloud_path and list its remote files.
simulate_prefetch(game, remote_name="gdrive_main")
    Simulate pre-caching by scheduling one background download per file
    that was listed (uses the same background-model as the optimizer).
"""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

from src.core import rclone as rclone_mod
from src.core.library import get_game, LibraryError

# Remote used when the user did not specify a full rclone:-style path.
DEFAULT_REMOTE = "gdrive_main"

# Simulated download latency per file (seconds) - keep small on
# low-RAM hardware.  The optimizer/prefetch threads share this value.
PREFETCH_DELAY = 0.02


def _cloud_path_part(cloud_path: str) -> str:
    """Return the raw path part of a catalogue cloud_path.

    The catalog may store either a bare local-style path
    (``01-Education``) or an already-qualified rclone path
    (``gdrive_main:/Games/Foo``); in the latter case the remote part is
    dropped so that the caller always builds the final ``remote:path``.
    """
    c = cloud_path.strip()
    if ":" in c:
        return c.split(":", 1)[1]
    return c


def list_remote_files(remote_name: str, remote_path: str) -> list[str]:
    """Enumerate the entries under ``remote_name:remote_path``.

    Uses ``rclone lsf`` through the rclone wrapper.  Returns the list of
    entry names (directories are shown with a trailing ``/``).
    """
    if not rclone_mod.is_rclone_installed():
        raise RuntimeError("rclone is not installed or not on PATH")
    cmd = ["rclone", "lsf", f"{remote_name}:{remote_path}"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=120
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"rclone failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"rclone lsf {remote_name}:{remote_path} failed "
            f"(rc={proc.returncode}): {detail or 'unknown error'}"
        )
    entries = []
    for line in proc.stdout.splitlines():
        name = line.strip()
        if name:
            entries.append(name)
    return entries


def list_game_files(game, db_path=None, remote_name: str = DEFAULT_REMOTE) -> list[str]:
    """List the remote files of one catalogue game.

    ``game`` is a dict as returned by ``library.list_games()`` / ``get_game``.
    """
    if game is None:
        raise LibraryError(f"game not found in catalogue")
    cloud_path = str(game.get("cloud_path") or "").strip()
    if not cloud_path:
        raise LibraryError(f"game {game['name']} has no cloud_path configured")
    return list_remote_files(remote_name, _cloud_path_part(cloud_path))


def _simulate_download(remote_path: str, file_name: str, done_event) -> None:
    """Simulated background download of one file into the cache."""
    # Real implementations would stream the file from the remote into the
    # cache blocks here (disk writes included); we sleep to emulate it.
    time.sleep(PREFETCH_DELAY)
    done_event.set()


def simulate_prefetch(game, remote_name: str = DEFAULT_REMOTE) -> int:
    """Simulate pre-caching of *game*; returns the number of files
    scheduled.  Each download runs in a daemon thread, so the caller is
    never blocked."""
    files = list_game_files(game, remote_name=remote_name)
    for name in files:
        if name.endswith("/"):
            continue  # directory entry, nothing to download
        remote_path = f"{_cloud_path_part(game['cloud_path'])}/{name}"
        event = threading.Event()
        thread = threading.Thread(
            target=_simulate_download,
            args=(remote_path, name, event),
            name=f"cloudplay-sync-f{name}",
            daemon=True,
        )
        thread.start()
        event.wait(0.2)  # give it a moment to register; the method returns
    return len([f for f in files if not f.endswith("/")])


# ----------------------------------------------------------------------
# Small CLI/GUI helpers
# ----------------------------------------------------------------------
def print_game_files(game, remote_name: str = DEFAULT_REMOTE, verbose: bool = True) -> None:
    """Print the remote file list of *game* in a compact table."""
    try:
        files = list_game_files(game, remote_name=remote_name)
    except RuntimeError as exc:
        print(f"[sync] {exc}")
        return
    print(f"[sync] {game['name']} ({game['game_id']}): {len(files)} entries on "
          f"{remote_name}:{game['cloud_path']}")
    for entry in files:
        marker = "/" if entry.endswith("/") else ""
        print(f"  {entry}{marker}")
