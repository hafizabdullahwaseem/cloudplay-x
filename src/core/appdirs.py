"""Per-user directories, permissions and atomic writes.

Everything the application stores for a user lives under
``$XDG_DATA_HOME/cloudplayx`` (data: database, cache) and
``$XDG_STATE_HOME/cloudplayx`` (state: logs, window geometry).  Nothing is
ever written below the install directory.  Directories are private (0700)
and files that may hold sensitive material are 0600.
"""
import os
import tempfile
from pathlib import Path

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600


def _xdg(env_name: str, fallback: str) -> Path:
    base = os.environ.get(env_name)
    if base and os.path.isabs(base):
        return Path(base)
    return Path.home() / fallback


def data_dir() -> Path:
    return _xdg("XDG_DATA_HOME", ".local/share") / "cloudplayx"


def state_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "cloudplayx"


def ensure_private_dir(path, fix_existing: bool = True) -> Path:
    """Create *path* (and parents) and make the leaf 0700.

    Only chmods a directory this user owns, and never follows a symlink
    to change permissions elsewhere.  With ``fix_existing=False`` a
    directory that already exists keeps its permissions (use this for paths
    the user chose, e.g. a custom CLOUDPLAY_DB location).
    """
    p = Path(path)
    existed = p.exists()
    p.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    if existed and not fix_existing:
        return p
    try:
        st = p.lstat()
        if not p.is_symlink() and st.st_uid == os.getuid():
            if (st.st_mode & 0o777) != PRIVATE_DIR_MODE:
                os.chmod(p, PRIVATE_DIR_MODE)
    except OSError:
        pass
    return p


def atomic_write_text(path, text: str, mode: int = PRIVATE_FILE_MODE) -> None:
    """Write *text* to *path* atomically with permissions *mode*.

    The temp file is created exclusively (0600) in the same directory,
    fsynced, then renamed over the target, so readers see the old or the new
    content, never a partial file.
    """
    path = Path(path)
    ensure_private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".",
                               suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def harden_db_files(db_path) -> None:
    """0600 on the SQLite database and its WAL/SHM side files (if any)."""
    base = str(db_path)
    for suffix in ("", "-wal", "-shm", "-journal"):
        f = base + suffix
        try:
            if os.path.isfile(f) and not os.path.islink(f):
                os.chmod(f, PRIVATE_FILE_MODE)
        except OSError:
            pass
