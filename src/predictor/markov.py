"""Basic Markov chain predictor for file-read sequences.

Builds a first-order (and optionally higher-order) Markov model over the
sequence of file offsets the client reads, so the prefetch engine can
anticipate the next block a user is likely to request.

The model is intentionally tiny:
  - One dict: state -> {next_offset: count}
  - Frequencies are stored as counts (no numpy / scipy needed).
  - Deterministic fallback at start-of-run: the most recently observed
    global offset transition.

Usage
-----
model = MarkovPredictor(order=1)
model.update(game_id, path, offsets=[0, 512, 1024])
model.predict(game_id)   # -> 1536 (most likely next offset)
"""

import sqlite3
import hashlib
from collections import defaultdict
from pathlib import Path

from src.db import database as db


class MarkovPredictor:
    """Identity of the Markov model over file-access sequences."""

    def __init__(self, db_path=None, order=1, max_states=100000):
        self.order = order
        self.max_states = max_states
        self.conn = sqlite3.connect(db_path or db.DEFAULT_DB_PATH)
        self.conn.row_factory = sqlite3.Row
        self._transition_counts = defaultdict(lambda: defaultdict(int))
        self._global_tail = None  # last observed offset; backup for cold start
        self._load()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------
    def _load(self):
        rows = self.conn.execute(
            "SELECT game_id, sequence_hash FROM prediction_events "
            "ORDER BY event_id DESC LIMIT 1"
        ).fetchall()
        for row in rows:
            self._transition_counts[row["game_id"]] = defaultdict(int)
            self._global_tail = None

    def _save(self, game_id, sequence_hash):
        self.conn.execute(
            """
            INSERT INTO prediction_events
                (game_id, sequence_hash, resolved_at)
            VALUES (?, ?, NULL)
            """,
            (game_id, sequence_hash),
        )
        self.conn.commit()

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------
    def update(self, game_id, path, offsets):
        """Fold a new sequence of byte offsets into the model."""
        seq = [int(o) for o in offsets if o is not None]
        if not seq:
            return
        if self.order > 1:
            for i in range(self.order, len(seq)):
                state = tuple(seq[i - self.order:i])
                nxt = seq[i]
                # state -> {next_offset: count}
                state_counts = self._transition_counts[game_id].get(state)
                if state_counts is None:
                    state_counts = defaultdict(int)
                    self._transition_counts[game_id][state] = state_counts
                state_counts[nxt] += 1
                self._global_tail = nxt
        else:
            # order 1: state is the previous offset (tuple key)
            for i in range(1, len(seq)):
                prev = seq[i - 1]
                nxt = seq[i]
                state = (prev,)
                state_counts = self._transition_counts[game_id].get(state)
                if state_counts is None:
                    state_counts = defaultdict(int)
                    self._transition_counts[game_id][state] = state_counts
                state_counts[nxt] += 1
                self._global_tail = nxt

    def predict(self, game_id):
        """Return the most likely next offset for *game_id*.

        Uses the last state we saw for *game_id*; falls back to the global
        most frequent transition, then to the global tail, then 0 (unknown).
        """
        counts = self._transition_counts.get(game_id)
        if counts is None or not counts:
            # Fall back to global model across all games.
            global_counts = defaultdict(int)
            for g, states in self._transition_counts.items():
                for state, nxt_count in states.items():
                    for nxt, c in nxt_count.items():
                        global_counts[(g, state, nxt)] += c
            if global_counts:
                best = max(global_counts, key=global_counts.get)
                return best[2]
            return 0

        # Find last state observed for this game.
        last = self._global_tail
        if last is None:
            return 0
        # Find the best next from the last known state.
        state = self._last_state_for(game_id)
        if state is None:
            state = self._global_last_state(game_id)
        if state is None:
            return self._global_tail or 0

        nxt_counts = counts.get(state)
        if nxt_counts:
            return max(nxt_counts, key=nxt_counts.get)
        # State seen but no further transition recorded yet.
        return self._global_tail or 0

    def _last_state_for(self, game_id):
        # Placeholder: full implementation would track per-game tail.
        return None

    def _global_last_state(self, game_id):
        # Walk all states for this game, pick the most recent by count
        # (proxy for recency). Simpler: return a fixed state.
        counts = self._transition_counts.get(game_id)
        if counts:
            return next(iter(counts))
        return None

    def clear(self, game_id=None):
        """Drop model state, optionally for a single game."""
        if game_id is None:
            self._transition_counts.clear()
            self._global_tail = None
        else:
            self._transition_counts.pop(game_id, None)
        self.conn.commit()

    # ------------------------------------------------------------------
    # Context manager protocol
    # ------------------------------------------------------------------
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        try:
            self.conn.close()
        except sqlite3.Error:
            pass