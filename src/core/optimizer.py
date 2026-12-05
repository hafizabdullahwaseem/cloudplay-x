"""Optimizer & prefetch engine for CloudPlay X Linux.

Phase 3: integrates the LRU cache, the Markov predictor and a background
"prefetch" simulator around the SQLite access/caching layer.

Design (all stdlib, low-RAM friendly)
--------------------------------------
* A game's data is modelled as a set of fixed-size *files* laid out at
  consecutive byte offsets inside a per-game virtual container:
  file *i* occupies ``[i * FILE_SIZE, (i + 1) * FILE_SIZE)``.
  The on-disk cache layout is abstracted by the existing
  ``LRUCacheManager`` + SQLite tables, so no new storage is introduced.

* Every *file read* event handled by :class:`Optimizer` performs, in
  order:
  a. logs each read block into the ``access_log`` table,
  b. checks the LRU cache; blocks not present are "cached" by registering
     rows in ``cache_blocks`` (the disk fetch itself is simulated),
  c. folds the read sequence into the ``MarkovPredictor`` for the game,
  d. asks the predictor for the next file and launches a background
     prefetch thread that reuses the same cache-registration path.

Public API
----------
BLOCK_SIZE
    Byte granularity of one cached block.
FILE_SIZE
    Byte length of one simulated game file.
Optimizer
    The orchestrator used by the client/prefetch engine.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from src.cache.manager import LRUCacheManager
from src.db import database as db
from src.predictor import markov as markov

# ---------------------------------------------------------------------------
# Tunables (kept small so the engine stays lightweight on low-RAM boxes)
# ---------------------------------------------------------------------------
BLOCK_SIZE = 4096            # cached block granularity
FILE_SIZE = 16 * 1024        # simulated game file size (16 KiB)
PREFETCH_DELAY = 0.01        # simulated download time per block (seconds)

_DEFAULT_CACHE_DIR = Path(
    os.environ.get("CLOUDPLAY_CACHE", str(Path.home() / ".cloudplay" / "cache"))
)


@contextmanager
def _db_conn(db_path: str | Path):
    """Scoped SQLite connection with row access, matching src.db conventions."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        conn.close()


class Optimizer:
    """Manages one simulated read pass: log -> cache -> predict -> prefetch.

    Parameters
    ----------
    db_path:
        SQLite database used for ``access_log`` / ``cache_blocks``.
    cache_dir:
        Directory the LRU cache manager writes its bookkeeping into.
    file_size:
        Byte length of one simulated game file (FILES_* tuning).
    block_size:
        Cached block granularity (BLOCK_SIZE tuning).
    prefetch_delay:
        Simulated download time per block, used by the background
        prefetch worker. Keep tiny on low-RAM devices.
    """

    def __init__(
        self,
        db_path=None,
        cache_dir=None,
        file_size=FILE_SIZE,
        block_size=BLOCK_SIZE,
        prefetch_delay=PREFETCH_DELAY,
    ):
        self.db_path = db_path or db.DEFAULT_DB_PATH
        self.file_size = file_size
        self.block_size = block_size
        self.prefetch_delay = prefetch_delay

        # Cache bookkeeping lives in SQLite (no in-memory state bloat).
        self.cache_dir = Path(cache_dir) if cache_dir else _DEFAULT_CACHE_DIR
        self.cache = LRUCacheManager(self.cache_dir, db_path=self.db_path)

        # Markov model over per-game byte-offset sequences.
        self.predictor = markov.MarkovPredictor(self.db_path)

        # Protects cache write path (cache_blocks inserts) and prefetch queue.
        self._lock = threading.RLock()

        # file_index -> threading.Event set when the corresponding
        # background prefetch finishes, so tests can wait cheaply.
        self._prefetch_done = {}

        self._log(f"Optimizer ready: db={self.db_path} cache={self.cache_dir}")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def read_file(self, game_id: int, file_index: int, block_offsets=None):
        """Simulate one *file read* event for ``game_id``.

        The file occupies ``[file_index * FILE_SIZE, (file_index + 1) * FILE_SIZE)``.
        When ``block_offsets`` is ``None`` the whole file is read block by
        block; otherwise only the supplied offsets are read.

        The read is performed as a pipeline:
        a. every read block is logged into ``access_log``,
        b. blocks not present in the LRU cache are "cached" (row registered
           in ``cache_blocks``),
        c. the read sequence is folded into the ``MarkovPredictor`` so the
           *order of files* is remembered (file-start virtual offsets),
        d. the predictor's next-file estimate triggers a background
           prefetch of that file.

        Returns
        -------
        (read_index, predicted_index)
            ``predicted_index`` is the file the Markov predictor expects the
            client to ask for next.
        """
        path = self._file_path(game_id, file_index)
        offsets = (
            list(range(0, self.file_size, self.block_size))
            if block_offsets is None
            else sorted(int(o) for o in block_offsets)
        )

        with self._lock:
            for off in offsets:
                length = min(self.block_size, self.file_size - off)
                if not self.cache.is_cached(game_id, path, off):
                    # (b) simulate caching: register the block in cache_blocks
                    block_id = self._cache_block(game_id, path, off, length)
                else:
                    block_id = self._block_id(game_id, path, off)
                # (a) log the file access
                self._log_access(game_id, block_id, path, off, length)

            # (c) fold the read sequence into the Markov predictor.
            #      We feed *file-start virtual offsets* (not raw bytes):
            #      [prev_file_start, cur_file_start] teaches the model the
            #      order in which the client moves between files, so that
            #      predict() -- which needs a full transition to be
            #      meaningful -- returns the next file in the pattern.
            cur_start = float(file_index * self.file_size)
            if file_index == 0:
                # First read of a game: seed a start + its expected next
                # state (file 1) so the model has a first transition, and
                # therefore a deterministic "next file" answer right away.
                self.predictor.update(
                    game_id, path, offsets=[cur_start, cur_start + self.file_size]
                )
            else:
                self.predictor.update(
                    game_id, path,
                    offsets=[cur_start - self.file_size, cur_start],
                )

            # (d) ask the predictor for the next file and background-prefetch it
            next_offset = self.predictor.predict(game_id) or 0
            predicted_index = int(next_offset // self.file_size)
            if predicted_index < 0:
                predicted_index = 0

            next_path = self._file_path(game_id, predicted_index)
            if predicted_index != file_index and not self.cache.is_cached(
                game_id, next_path, 0
            ):
                self._schedule_prefetch(game_id, next_path, predicted_index)

        self._log(
            f"read file#{file_index} (game {game_id}) -> "
            f"predicted next file#{predicted_index}"
        )
        return file_index, predicted_index

    # ------------------------------------------------------------------
    # Cache integration helpers
    # ------------------------------------------------------------------
    def _file_path(self, game_id: int, file_index: int) -> str:
        return f"game_{game_id}/file_{file_index}.bin"

    def _block_id(self, game_id: int, path: str, offset: int) -> int:
        with _db_conn(self.db_path) as conn:
            row = conn.execute(
                "SELECT block_id FROM cache_blocks "
                "WHERE game_id = ? AND path = ? AND offset = ?",
                (game_id, path, offset),
            ).fetchone()
        if row is None:
            raise KeyError(f"block {path}:{offset} not registered")
        return int(row["block_id"])

    def _cache_block(self, game_id: int, path: str, offset: int, length: int) -> int:
        """Register a block as cached (INSERT OR REPLACE -> block_id)."""
        self.cache.register_block(game_id, path, None, offset=offset, length=length)
        return self._block_id(game_id, path, offset)

    def _log_access(self, game_id: int, block_id: int, path: str,
                    offset: int, length: int) -> None:
        with _db_conn(self.db_path) as conn:  # SQLite transactions are per-connection
            conn.execute(
                "INSERT INTO access_log (game_id, block_id, offset, length) "
                "VALUES (?, ?, ?, ?)",
                (game_id, block_id, offset, length),
            )
            conn.commit()

    # ------------------------------------------------------------------
    # Background prefetch integration
    # ------------------------------------------------------------------
    def _schedule_prefetch(self, game_id: int, path: str, file_index: int) -> None:
        done = threading.Event()
        with self._lock:
            self._prefetch_done[file_index] = done
        thread = threading.Thread(
            target=self._download_file,
            args=(game_id, path, file_index),
            name=f"cloudplay-prefetch-g{game_id}-f{file_index}",
            daemon=True,
        )
        thread.start()
        self._log(f"prefetch started: game {game_id} file#{file_index} ({path})")

    def _download_file(self, game_id: int, path: str, file_index: int) -> None:
        """Simulated background download: sleep per block, then register the
        blocks in the cache (``cache_blocks`` bookkeeping only - the disk
        fetch itself is simulated).

        Thread-safe: every prefetch worker keeps its own short-lived DB
        connection (the cache manager keeps one connection per process, so
        the worker never touches it).
        """
        import sqlite3

        from src.db import database as db_mod

        with db_mod.get_connection(self.db_path) as conn:
            with self._lock:
                for off in range(0, self.file_size, self.block_size):
                    length = min(self.block_size, self.file_size - off)
                    time.sleep(self.prefetch_delay)  # simulated I/O
                    row = conn.execute(
                        "SELECT block_id FROM cache_blocks "
                        "WHERE game_id = ? AND path = ? AND offset = ?",
                        (game_id, path, off),
                    ).fetchone()
                    if row is None:
                        conn.execute(
                            "INSERT INTO cache_blocks "
                            "(game_id, path, offset, length, cached_at) "
                            "VALUES (?, ?, ?, ?, datetime('now'))",
                            (game_id, path, off, length),
                        )
                        conn.commit()
        with self._lock:
            done = self._prefetch_done.pop(file_index, None)
        if done is not None:
            done.set()

    def prefetch_wait(self, file_index: int, timeout: float = 10.0) -> bool:
        """Wait until the background prefetch for *file_index* finishes."""
        done = None
        with self._lock:
            done = self._prefetch_done.get(file_index)
        if done is None:
            return True
        return done.wait(timeout=timeout)

    # ------------------------------------------------------------------
    # Diagnostics / logging helpers
    # ------------------------------------------------------------------
    def _log(self, message: str) -> None:
        print(f"[optimizer] {message}")

    def cache_stats(self):
        """Small read-only summary used by tests."""
        with _db_conn(self.db_path) as conn:
            used = conn.execute(
                "SELECT COALESCE(SUM(length), 0) AS s FROM cache_blocks"
            ).fetchone()["s"]
            count = conn.execute(
                "SELECT COUNT(*) AS c FROM cache_blocks"
            ).fetchone()["c"]
        return {"blocks": count, "bytes": int(used)}
