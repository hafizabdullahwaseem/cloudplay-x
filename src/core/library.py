"""Game library manager for CloudPlay X Linux.

Phase 4: lightweight persistence of the user's game catalogue in the
existing SQLite database.  No third-party dependencies.

Public API
----------
add_game(name, cloud_path, executable=None, steam_app_id=None, db_path=None)
    Insert a game and return its generated ``game_id``.
list_games(db_path=None)
    Return every catalogue entry as a dict with keys: game_id, name,
    executable, steam_app_id, size_bytes, cloud_path, created_at,
    updated_at (sorted by insertion order).
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from src.db import database as db  # noqa: F401  (kept for interface parity)

# Column added to the games table for the library (Phase 4).  Existing
# databases are migrated lazily by _ensure_cloud_path_column().
_CLOUD_PATH_COLUMN = "cloud_path"
_CLOUD_PATH_PLACEHOLDER = "<cloud-path-not-set>"


class LibraryError(Exception):
    """Raised for library-related failures."""


@contextmanager
def _db_conn(db_path=None):
    """Scoped SQLite connection with row access, matching src.db conventions.

    If ``db_path`` is None, the module's default database is used.
    """
    if db_path is None:
        db_path = db.DEFAULT_DB_PATH
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        conn.close()


def _ensure_cloud_path_column(db_path: str | Path) -> None:
    """Add the ``cloud_path`` column to ``games`` if it does not exist."""
    with _db_conn(db_path) as conn:
        cols = [
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(games)"
            ).fetchall()
        ]
    if _CLOUD_PATH_COLUMN not in cols:
        with _db_conn(db_path) as conn:
            conn.execute("ALTER TABLE games ADD COLUMN cloud_path TEXT")
            conn.commit()


def add_game(
    name: str,
    cloud_path: str,
    db_path=None,
    executable: str | None = None,
    steam_app_id: int | None = None,
) -> int:
    """Insert a game into the library.

    Returns the generated ``game_id``.  ``cloud_path`` is the location of
    the game's data on its rclone remote (e.g. "gdrive_main:/Games/Foo").
    ``executable`` defaults to *cloud_path* as a placeholder (the client
    updates it when it knows the real binary).
    """
    if executable is None:
        executable = cloud_path
    with _db_conn(db_path) as conn:
        conn.execute(
            """
            INSERT INTO games (name, executable, steam_app_id, size_bytes,
                               cloud_path)
            VALUES (?, ?, ?, 0, ?)
            """,
            (name, executable, steam_app_id, cloud_path),
        )
        conn.commit()
        return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])


def list_games(db_path=None) -> list[dict]:
    """Return every game in the catalogue as a dict (oldest first)."""
    with _db_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT game_id, name, executable, steam_app_id, size_bytes, "
            "cloud_path, created_at, updated_at FROM games "
            "ORDER BY game_id"
        ).fetchall()
    return [dict(row) for row in rows]


def get_game(db_path=None, game_id=None, name=None):
    """Return one game dict by id or name, or None."""
    with _db_conn(db_path) as conn:
        if game_id is not None:
            row = conn.execute(
                "SELECT game_id, name, executable, steam_app_id, size_bytes, "
                "cloud_path, created_at, updated_at FROM games "
                "WHERE game_id = ?", (game_id,)
            ).fetchone()
        elif name is not None:
            row = conn.execute(
                "SELECT game_id, name, executable, steam_app_id, size_bytes, "
                "cloud_path, created_at, updated_at FROM games "
                "WHERE name = ?", (name,)
            ).fetchone()
        else:
            raise LibraryError("provide game_id or name")
    return dict(row) if row else None
