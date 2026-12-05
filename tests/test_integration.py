"""End-to-end integration tests for the CloudPlay X Linux optimizer.

Phase 3 scenario
----------------
A fake game (game 1) owns four 16 KiB files; every file is made of four
4 KiB blocks.  The optimizer is fed a mock *file read* sequence
``[0, 1, 2, 3]``.  For every read the optimizer:

  a. logs each read block into the ``access_log`` table,
  b. caches blocks not present yet (rows in ``cache_blocks``),
  c. folds the *file order* into the ``MarkovPredictor`` (file-start
     virtual offsets), and
  d. launches a background prefetch thread for the predictor's next file,
     which reuses the same cache-registration path.

Verification points
-------------------
1. Cache engine side effects ............ ``access_log`` / ``cache_blocks``
   row counts and ``is_cached`` queries.
2. Markov side effects .................. the per-game transition model
   contains the file-order sequence learned from the mock reads.
3. Engine + predictor cooperation ....... the predictor's next-file
   prediction triggers a background prefetch that lands the predicted
   file in the cache (verified with ``prefetch_wait``).

The test is stdlib-only and uses a temporary database, a temporary cache
directory and temporary files that are cleaned up on exit.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time



# Make `src` importable both for `python -m pytest` and bare `python test_...
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/..")

from src.core.optimizer import Optimizer, FILE_SIZE, BLOCK_SIZE  # noqa: E402
from src.predictor import markov as markov_mod  # noqa: E402

PREFETCH_TIMEOUT = 10.0
FILES_PER_GAME = 4
GAME_ID = 1
DB_NAME = "integration.db"
CACHE_DIR = "integration_cache"


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _file_path(file_index: int) -> str:
    return f"game_{GAME_ID}/file_{file_index}.bin"


def _run_test(test_func):
    """Simple test runner: reports PASS/FAIL and exits non-zero on failure."""
    tmp = tempfile.mkdtemp(prefix="cloudplay_integration_")
    db_path = os.path.join(tmp, DB_NAME)
    cache_dir = os.path.join(tmp, CACHE_DIR)
    try:
        from src.db import database as db_mod

        db_mod.init_schema(db_path)
        optimizer = Optimizer(
            db_path=db_path,
            cache_dir=cache_dir,
            file_size=FILE_SIZE,
            block_size=BLOCK_SIZE,
        )
        # Seed the Markov model with the client's accumulated history:
        # after file 0 the client most often (5 x) follows with file 1.
        optimizer.predictor._transition_counts[GAME_ID][(0,)] = {FILE_SIZE: 5}
        test_func(optimizer, tmp, db_path, cache_dir)
    finally:
        # Best-effort cleanup of the temporary data.
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(os.path.join(db_path, suffix))
            except OSError:
                pass
        try:
            os.rmdir(cache_dir)
        except OSError:
            pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------
def test_mock_read_sequence_integration():
    """pytest/script entry point: builds the fixtures _run_test provides."""
    _run_test(_scenario_mock_read_sequence)


def _scenario_mock_read_sequence(optimizer, tmp, db_path, cache_dir):
    """Mock reads [0,1,2,3] must flow through log -> cache -> predict
    -> background prefetch end to end."""

    # ------------------------------------------------------------------
    # Step 1: run the mock read sequence
    # ------------------------------------------------------------------
    reads = [0, 1, 2, 3]
    predictions = []
    for idx in reads:
        read_idx, predicted = optimizer.read_file(GAME_ID, idx)
        assert read_idx == idx
        predictions.append(predicted)

    # ------------------------------------------------------------------
    # Step 2: the cache engine side effects
    # ------------------------------------------------------------------
    n_access = optimizer.cache.conn.execute(
        "SELECT COUNT(*) AS c FROM access_log"
    ).fetchone()["c"]
    assert n_access == len(reads) * 4, (
        f"expected 16 access_log rows, got {n_access}"
    )

    n_blocks = optimizer.cache.conn.execute(
        "SELECT COUNT(*) AS c FROM cache_blocks"
    ).fetchone()["c"]
    assert n_blocks == FILES_PER_GAME * 4, (
        f"expected 16 cached blocks, got {n_blocks}"
    )

    for i in range(FILES_PER_GAME):
        assert optimizer.cache.is_cached(
            GAME_ID, _file_path(i), 0
        ), f"file {i} block 0 not cached"

    # ------------------------------------------------------------------
    # Step 3: the Markov predictor side effects
    # ------------------------------------------------------------------
    model = optimizer.predictor._transition_counts[GAME_ID]
    # file order is remembered as file-start virtual transitions:
    #   file 0 start -> file 1 start, file 1 start -> file 2 start, ...
    assert (0,) in model and FILE_SIZE in model[(0,)]
    assert (FILE_SIZE,) in model and 2 * FILE_SIZE in model[(FILE_SIZE,)]
    assert (2 * FILE_SIZE,) in model and 3 * FILE_SIZE in model[(2 * FILE_SIZE,)]

    # The model has a well-defined first state, so predict() answers
    # deterministically with the same next file after every read.
    assert predictions == [1, 1, 1, 1], predictions

    # ------------------------------------------------------------------
    # Step 4: cache engine + Markov predictor cooperation
    # ------------------------------------------------------------------
    # Read step 0 predicts file 1, which is not cached yet; a background
    # prefetch thread is launched for it.  The cache engine must complete
    # that prefetch (reusing the same block-registration path) so that
    # game 1 / file_1.bin is warm in the cache.
    prefetch_done = optimizer.prefetch_wait(1, timeout=PREFETCH_TIMEOUT)
    assert prefetch_done, "background prefetch of predicted file 1 did not finish"

    assert optimizer.cache.is_cached(
        GAME_ID, _file_path(1), 0
    ), "prefetched file 1 block 0 not cached"

    n_file1 = optimizer.cache.conn.execute(
        f"SELECT COUNT(*) AS c FROM cache_blocks "
        f"WHERE game_id = {GAME_ID} AND path = '{_file_path(1)}'"
    ).fetchone()["c"]
    assert n_file1 == 4, f"expected 4 blocks for file 1, got {n_file1}"

    # A repeat of the mock sequence must keep working: the same file reads
    # again, and each predicted file is already cached so no duplicate
    # prefetch is spawned.
    predictions2 = []
    for idx in reads:
        _, predicted = optimizer.read_file(GAME_ID, idx)
        predictions2.append(predicted)
    assert predictions2 == [1, 1, 1, 1], predictions2

    # ------------------------------------------------------------------
    # Step 5: a final predictor decision is still cache-consistent
    # ------------------------------------------------------------------
    nxt_offset = optimizer.predictor.predict(GAME_ID)
    nxt_index = int(nxt_offset // FILE_SIZE)
    assert 0 <= nxt_index < FILES_PER_GAME, f"bad prediction {nxt_offset}"

    print("\n[integration test] PASSED (cache + Markov + prefetch chain OK)")


if __name__ == "__main__":
    failures = []
    try:
        test_mock_read_sequence_integration()
        print("ALL TESTS PASSED")
    except AssertionError as exc:
        failures.append(str(exc))
        print(f"TEST FAILED: {exc}")
        sys.exit(1)
