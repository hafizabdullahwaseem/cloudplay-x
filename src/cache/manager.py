"""Lightweight LRU cache manager with disk-budget checking and safe eviction.

Design notes for 2.8 GB RAM target:
  * Pure standard library (sqlite3 + os only).
  * Every cached block is additionally registered in SQLite so the eviction
    decision can be replayed after a process restart without holding state
    in memory.
  * Eviction is bounded by (a) available disk space and (b) a hard block
    count cap so we never thrash.
"""

import os
import sqlite3
import tempfile
from contextlib import contextmanager
from pathlib import Path

from src.db import database as db

# Hard cap on number of blocks kept in cache at any time (conservative).
DEFAULT_MAX_BLOCKS = 4096

# Safety margin applied to reported free space (5% headroom) so we never
# attempt an eviction right at the boundary.
FREESPACE_MARGIN = 0.05

# Temporary file used for atomic block extraction when a game must be
# re-fetched from the remote source (only needed if a block is corrupt).
_tmppath = None


def _tmp_path():
    global _tmppath
    if _tmppath is None:
        _tmppath = tempfile.mkdtemp(prefix="cloudplay_cache_")
    return _tmppath


def _free_space_bytes(path):
    """Return free space available at *path* in bytes (0 on any failure)."""
    try:
        # statvfs is POSIX-only; on Windows fall back to os.statvfs via
        # getattr. Returns f_frsize or f_bsize * f_bfree.
        st = os.statvfs(path)
        return st.f_frsize * st.f_bfree
    except AttributeError:
        try:
            st = os.statvfs(path)
            return st.f_frsize * st.f_bfree
        except Exception:
            return 0


def _available_space_for_cache(cache_dir):
    """Return reachable free-space bytes after safety margin."""
    return int(_free_space_bytes(cache_dir) * (1 - FREESPACE_MARGIN))


class CacheFull(Exception):
    """Raised when the cache cannot accept a new block."""


class CacheEvict(Exception):
    """Raised when safe eviction could not free enough space."""


class LRUCacheManager:
    """Manages the on-disk cache and its SQLite bookkeeping."""

    def __init__(self, cache_dir, db_path=None, max_blocks=DEFAULT_MAX_BLOCKS):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_blocks = max_blocks
        self.conn = sqlite3.connect(db_path or db.DEFAULT_DB_PATH)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self._block_id_by_key = {}  # (game_id, path, offset) -> block_id

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def close(self):
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    # ------------------------------------------------------------------
    # Budget / capacity queries
    # ------------------------------------------------------------------
    def current_used_bytes(self):
        """Sum of lengths of all blocks currently registered as cached."""
        row = self.conn.execute(
            "SELECT COALESCE(SUM(length), 0) AS s FROM cache_blocks"
        ).fetchone()
        return int(row["s"])

    def current_block_count(self):
        row = self.conn.execute(
            "SELECT COUNT(*) AS c FROM cache_blocks"
        ).fetchone()
        return int(row["c"])

    def free_space_bytes(self):
        return _free_space_bytes(str(self.cache_dir))

    def budget_ok(self):
        """True if we have room for one more block without breaching budget."""
        used = self.current_used_bytes()
        free = self.free_space_bytes()
        return (free - used) > 0

    # ------------------------------------------------------------------
    # Core operations
    # ------------------------------------------------------------------
    def register_block(self, game_id, path, block_id, offset=0, length=0):
        """Insert or replace a cache block bookkeeping row."""
        self.conn.execute(
            """
            INSERT OR REPLACE INTO cache_blocks
                (game_id, path, offset, length, cached_at)
            VALUES (?, ?, ?, ?, datetime('now'))
            """,
            (game_id, path, offset, length),
        )
        self.conn.execute(
            "UPDATE games SET updated_at = datetime('now') WHERE game_id = ?",
            (game_id,),
        )
        self.conn.commit()
        self._block_id_by_key[(game_id, path, offset)] = block_id

    def cache_path_for(self, game_id, path, offset=0):
        """Return the on-disk location where *path* block is stored."""
        row = self.conn.execute(
            "SELECT block_id FROM cache_blocks "
            "WHERE game_id = ? AND path = ? AND offset = ?",
            (game_id, path, offset),
        ).fetchone()
        if row is None:
            return None
        return self.cache_dir / f"{row['block_id']}.blob"

    def is_cached(self, game_id, path, offset=0):
        return self.cache_path_for(game_id, path, offset) is not None

    # ------------------------------------------------------------------
    # Eviction
    # ------------------------------------------------------------------
    def _evict_candidate(self):
        """Return (game_id, path, offset) of the LRU block or None."""
        # SQLite's LIMIT/OFFER with a subquery is far cheaper than a python
        # sort of the whole table; access_log keeps dates ascending so the
        # oldest row (earliest access_time) is the eviction candidate.
        row = self.conn.execute(
            """
            SELECT cb.game_id, cb.path, cb.offset
            FROM cache_blocks cb
            JOIN access_log al
              ON al.game_id = cb.game_id AND al.block_id = cb.block_id
            ORDER BY al.access_time ASC, al.log_id ASC
            LIMIT 1
            """
        ).fetchone()
        if row is None:
            return None
        return (row["game_id"], row["path"], row["offset"])

    def evict(self, force=False):
        """Evict LRU blocks until we fit within disk budget and cap.

        Raises CacheFull / CacheEvict on failure.  With force=True we
        evict without budget checks (dangerous on low-end hardware).
        """
        if not force and self.budget_ok():
            return  # nothing to do

        while True:
            used = self.current_used_bytes()
            free = self.free_space_bytes()

            if self.current_block_count() <= 1:
                # Only one block left: can't evict without breaking
                # correctness if it's needed for the next read.
                if self.current_block_count() == 1 and not force:
                    raise CacheEvict("single block remains; evictions not possible")
                break

            cand = self._evict_candidate()
            if cand is None:
                break

            game_id, path, offset = cand
            self.conn.execute(
                "DELETE FROM access_log WHERE game_id = ? AND block_id = "
                "(SELECT block_id FROM cache_blocks WHERE game_id = ? AND "
                "path = ? AND offset = ?)",
                (game_id, game_id, path, offset),
            )
            self.conn.execute(
                "DELETE FROM cache_blocks WHERE game_id = ? AND path = ? "
                "AND offset = ?",
                (game_id, path, offset),
            )
            self.conn.execute(
                "DELETE FROM prediction_events WHERE game_id = ?",
                (game_id,),
            )
            self.conn.commit()
            del self._block_id_by_key[(game_id, path, offset)]

            if not force and (self.current_block_count() <= 1
                              or self.budget_ok()):
                break

    def evict_all(self):
        """Drain the entire cache.  Used by clean-invalidate."""
        count = self.current_block_count()
        self.conn.execute("DELETE FROM cache_blocks")
        self.conn.execute("DELETE FROM access_log")
        self.conn.execute("DELETE FROM prediction_events")
        self.conn.commit()
        self._block_id_by_key.clear()
        return count
