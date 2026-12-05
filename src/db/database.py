"""SQLite database schema for CloudPlay X Linux.

Upgraded "Intelligent Cloud Storage & Cache Platform" schema supporting
both the legacy Gaming workflow and the new AI feature set.

Tables
------
Gaming
~~~~~~
games
    Catalogue of installed games (name, executable, steam_app_id,
    size_bytes, cloud_path, virtual drive binding).
cache_blocks
    One row per cached byte-range.  Extended with ``asset_type`` so the
    same table now serves games *and* AI assets; only the default value
    is game-specific, legacy rows keep ``game``.
access_log
    Read/access history used for LRU decisions and the Markov predictor.
prediction_events
    Sequence hashes recorded by the Markov predictor.

AI
~~
cloud_accounts
    User cloud-provider accounts (provider, remote path, credentials).
virtual_drives
    Mount points / logical drives that bind one or more cloud accounts.
ai_models
    AI model manifests (GGUF / Safetensors / ONNX / other): format,
    size, quantization, checksum, local status.
ai_agents
    AI agent entries (role, base model, config) referencing ai_models.
skills
    Agent skills / plugins (name, directory, agent binding).
cache_policies
    Named cache policies per asset_type with LRU/pinned/adaptive
    strategy and budget caps.

Shared
~~~~~~
cache_blocks + access_log double as the *Shared Intelligent Cache*.
The cache does not know about "games" vs "AI": every cached asset is a
row in cache_blocks with an asset_type tag, so a single eviction pass
can evict a game texture and an AI model block in the same LRU order.
"""

import os
import sqlite3
from datetime import datetime, timezone
from contextlib import contextmanager
from pathlib import Path

# Default database location next to the executable / config dir.
DEFAULT_DB_PATH = Path(os.environ.get("CLOUDPLAY_DB", "cloudplay.db"))


class DatabaseError(Exception):
    """Raised for database-related failures."""


@contextmanager
def get_connection(db_path=DEFAULT_DB_PATH):
    """Yield a scoped SQLite connection configured for low-end hardware.

    - WAL mode for concurrent access
    - Brief busy timeout to avoid lock stalls
    - Row factory for dict-like row access
    """
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        conn.close()


LATEST_MIGRATION = 6
KEEP_BACKUPS = 3


def _pending_from(db_path):
    """Return the stored schema version if *db_path* is an existing
    database that still has migrations to apply, else None."""
    p = Path(str(db_path))
    if str(db_path) == ":memory:" or not p.is_file() or p.stat().st_size == 0:
        return None
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            if not tables:
                return None                      # empty file: nothing to lose
            v = (conn.execute("SELECT COALESCE(MAX(version), 0) FROM "
                              "schema_migrations").fetchone()[0]
                 if "schema_migrations" in tables else 0)   # legacy DB with data
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return v if v < LATEST_MIGRATION else None


def backup_before_migration(db_path):
    """Copy an existing database before a schema upgrade touches it.

    Uses SQLite's online backup API (consistent even with WAL), writes
    ``<db>.bak-v<old>-<UTC stamp>`` with mode 0600 next to the database and
    keeps only the newest KEEP_BACKUPS.  Returns the backup path or None.
    A backup failure aborts the migration: no upgrade without a safety copy.
    """
    old = _pending_from(db_path)
    if old is None:
        return None
    src = Path(str(db_path))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    dest = src.with_name("%s.bak-v%d-%s" % (src.name, old, stamp))
    try:
        a = sqlite3.connect("file:%s?mode=ro" % src, uri=True)
        b = sqlite3.connect(str(dest))
        try:
            a.backup(b)
        finally:
            b.close()
            a.close()
        os.chmod(dest, 0o600)
    except (sqlite3.Error, OSError) as exc:
        try:
            dest.unlink()
        except OSError:
            pass
        raise DatabaseError("could not back up the database before migrating: %s" % exc)
    olds = sorted(src.parent.glob(src.name + ".bak-v*"))
    for extra in olds[:-KEEP_BACKUPS]:
        try:
            extra.unlink()
        except OSError:
            pass
    return dest


def init_schema(db_path=DEFAULT_DB_PATH):
    """Create all tables if they do not already exist and upgrade old DBs."""
    backup_before_migration(db_path)
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA)
        _run_migrations(conn)
        conn.commit()


def _add_local_status_column(conn):
    """Backwards-compatible upgrade: ai_agents/skills gained
    ``local_status`` in a later schema revision."""
    col_def = "local_status TEXT NOT NULL DEFAULT 'Not Cached'"
    for table in ("ai_agents", "skills"):
        existing = {row[1] for row in conn.execute(
            "PRAGMA table_info(%s)" % table)}
        if "local_status" not in existing:
            conn.execute("ALTER TABLE %s ADD COLUMN %s"
                         % (table, col_def))

def _run_migrations(conn):
    """Apply pending schema migrations.  Safe on fresh and already-upgraded
    databases (old-game + new-AI columns are added in-place)."""
    version = conn.execute(
        "SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations"
    ).fetchone()["v"]

    def note(v):
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at) "
            "VALUES (?, datetime('now'))", (v,))

    if version < 1:
        # Phase 2 shared-cache extension: tag cached blocks with an asset.
        conn.execute(
            "ALTER TABLE cache_blocks ADD COLUMN asset_id INTEGER "
            "NOT NULL DEFAULT 0")
        note(1)

    # Phase 3 extension: AI workspace catalogue rows track local status.
    if version < 2:
        _add_local_status_column(conn)
        note(2)

    # Phase 4 repair: databases created before the AI/shared-cache schema
    # keep their original ``games`` / ``cache_blocks`` shape because
    # CREATE TABLE IF NOT EXISTS never alters an existing table.  Add the
    # columns the API and storage manager query.
    if version < 3:
        _add_legacy_columns(conn)
        note(3)

    # Phase 5.1: agents get an explicit, user-supplied cloud manifest path.
    # Previously the source was fabricated from a hard-coded remote.
    if version < 4:
        _add_legacy_columns(conn)
        note(4)

    # Phase 5.2: true-LRU access time, LRU lock and SHA-256 baseline/state.
    if version < 5:
        _add_legacy_columns(conn)
        note(5)

    # Phase 5.3: GUI cloud manager (account/remote metadata, managed mounts,
    # transfers, audit events).  New tables come from SCHEMA; columns are
    # added in place and legacy account rows get their remote name backfilled.
    if version < 6:
        _add_legacy_columns(conn)
        conn.execute("UPDATE cloud_accounts SET remote_name = substr(remote_path, 1, instr(remote_path, ':') - 1) "
                     "WHERE remote_name IS NULL AND instr(remote_path, ':') > 1")
        note(6)


def _add_legacy_columns(conn):
    """Idempotently add columns missing from pre-AI databases."""
    wanted = {
        "games": [
            ("virtual_drive_id", "INTEGER"),
            ("local_status", "TEXT NOT NULL DEFAULT 'Not Cached'"),
        ],
        "cache_blocks": [
            ("asset_type", "TEXT NOT NULL DEFAULT 'game'"),
            ("last_accessed_at", "TEXT"),
            ("access_count", "INTEGER NOT NULL DEFAULT 0"),
            ("lru_locked", "INTEGER NOT NULL DEFAULT 0"),
            ("sha256", "TEXT"),
            ("sha256_source", "TEXT"),
            ("verify_state", "TEXT"),
            ("verified_at", "TEXT"),
        ],
        "ai_agents": [
            ("manifest_path", "TEXT"),
        ],
        "cloud_accounts": [
            ("remote_name", "TEXT"),
            ("managed", "INTEGER NOT NULL DEFAULT 0"),
            ("state", "TEXT NOT NULL DEFAULT 'active'"),
            ("last_test_at", "TEXT"),
            ("last_test_ok", "INTEGER"),
            ("last_test_error", "TEXT"),
        ],
        "virtual_drives": [
            ("managed", "INTEGER NOT NULL DEFAULT 0"),
            ("mount_options", "TEXT NOT NULL DEFAULT '{}'"),
            ("pid", "INTEGER"),
            ("pid_start", "TEXT"),
            ("started_at", "TEXT"),
            ("last_status_at", "TEXT"),
            ("last_error", "TEXT"),
            ("auto_mount", "INTEGER NOT NULL DEFAULT 0"),
        ],
    }
    for table, columns in wanted.items():
        existing = {row[1] for row in conn.execute(
            "PRAGMA table_info(%s)" % table)}
        for name, definition in columns:
            if name not in existing:
                conn.execute("ALTER TABLE %s ADD COLUMN %s %s"
                             % (table, name, definition))


def migrate_database(db_path=DEFAULT_DB_PATH):
    """Public entry point for one-time upgrades of existing databases."""
    backup_before_migration(db_path)
    with get_connection(db_path) as conn:
        _run_migrations(conn)
        conn.commit()


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------
SCHEMA = """
-- -------------------------
-- Gaming tables (existing)
-- -------------------------

CREATE TABLE IF NOT EXISTS games (
    game_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    executable     TEXT NOT NULL,
    steam_app_id   INTEGER,
    size_bytes     INTEGER NOT NULL DEFAULT 0,
    cloud_path     TEXT,
    -- Bind each game to a virtual drive / cloud account (nullable for
    -- games that are not yet attached to the cloud tier).
    virtual_drive_id INTEGER,
    -- Local availability of the game artefact: 'Cached' | 'Not Cached'
    -- | 'Partial', mirroring the AI model cache status.
    local_status   TEXT NOT NULL DEFAULT 'Not Cached',
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS cache_blocks (
    block_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    -- asset_type tags the owner so one shared table serves both games
    -- and AI assets.  Defaults to 'game' for zero-downtime upgrades of
    -- already-created databases.
    asset_type     TEXT NOT NULL DEFAULT 'game',
    game_id        INTEGER NOT NULL REFERENCES games(game_id),
    path           TEXT NOT NULL,
    offset         INTEGER NOT NULL DEFAULT 0,
    length         INTEGER NOT NULL,
    cached_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    -- Phase 5.2: recency used by LRU (app-recorded use, not OS file reads),
    -- a user lock that protects the block from LRU/exact eviction, and the
    -- SHA-256 baseline with its last verification result.
    last_accessed_at TEXT,
    access_count   INTEGER NOT NULL DEFAULT 0,
    lru_locked     INTEGER NOT NULL DEFAULT 0,
    sha256         TEXT,
    sha256_source  TEXT,
    verify_state   TEXT,
    verified_at    TEXT,
    UNIQUE(game_id, path, offset)
);

CREATE TABLE IF NOT EXISTS access_log (
    log_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id        INTEGER NOT NULL REFERENCES games(game_id),
    block_id       INTEGER REFERENCES cache_blocks(block_id),
    offset         INTEGER NOT NULL,
    length         INTEGER NOT NULL,
    access_time    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_game_time ON access_log (game_id, access_time);

CREATE TABLE IF NOT EXISTS prediction_events (
    event_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id        INTEGER NOT NULL REFERENCES games(game_id),
    sequence_hash  TEXT NOT NULL,
    predicted_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    resolved_at    TEXT,
    accuracy       REAL
);

-- -------------------------
-- AI tables
-- -------------------------

CREATE TABLE IF NOT EXISTS cloud_accounts (
    account_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    provider     TEXT NOT NULL DEFAULT 'generic',
    -- Rclone-style remote specification, e.g. "gdrive_main:/AI"
    remote_path  TEXT NOT NULL,
    credentials  TEXT NOT NULL DEFAULT '{}',
    -- The account this one mirrors / fails over to.
    fallback_to  INTEGER,
    is_default   INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    FOREIGN KEY (fallback_to) REFERENCES cloud_accounts(account_id)
);

CREATE TABLE IF NOT EXISTS virtual_drives (
    drive_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id     INTEGER NOT NULL REFERENCES cloud_accounts(account_id),
    name           TEXT NOT NULL,
    -- Where the drive appears on the local filesystem.
    mount_path     TEXT NOT NULL,
    remote_path    TEXT NOT NULL,
    size_bytes     INTEGER NOT NULL DEFAULT 0,
    used_bytes     INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'mounted',
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_virtual_drive_account
    ON virtual_drives (account_id);

-- Each AI model can live in one cloud account and/or one virtual drive.
CREATE TABLE IF NOT EXISTS ai_models (
    model_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    -- Asset identity: the human readable model name.
    name           TEXT NOT NULL,
    -- Format discriminator: GGUF, Safetensors, ONNX, PyTorch, other.
    format         TEXT NOT NULL,
    -- Model size in bytes.
    size_bytes     INTEGER NOT NULL DEFAULT 0,
    -- Quantization: Q4_0, Q4_1, Q5_0, Q8_0, F16, Q6_K, EXL2, none...
    quantization   TEXT,
    -- SHA-256 (or equivalent) checksum of the downloaded artefact.
    checksum       TEXT,
    -- Local availability: 'Cached' | 'Not Cached' | 'Partial'.
    local_status   TEXT NOT NULL DEFAULT 'Not Cached',
    -- Optional binding to a cloud account / virtual drive.
    account_id     INTEGER,
    drive_id       INTEGER,
    -- Path of the model inside the drive (e.g. models/my-llm.gguf).
    model_path     TEXT,
    -- Arbitrary JSON metadata (vocab size, context window, layers...).
    metadata       TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    FOREIGN KEY (account_id) REFERENCES cloud_accounts(account_id),
    FOREIGN KEY (drive_id) REFERENCES virtual_drives(drive_id)
);

CREATE INDEX IF NOT EXISTS idx_ai_model_account
    ON ai_models (account_id);

CREATE TABLE IF NOT EXISTS ai_agents (
    agent_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    -- Agent type: text, vision, reasoning, embedding, tool...
    agent_type     TEXT NOT NULL DEFAULT 'text',
    -- Model this agent is built on.
    model_id       INTEGER NOT NULL REFERENCES ai_models(model_id),
    -- Serialized agent config (system prompt, tools, temperature...).
    config              TEXT NOT NULL DEFAULT '{}',
    -- Local availability of the agent artefact in the shared cache.
    local_status        TEXT NOT NULL DEFAULT 'Not Cached',
    -- Agent lifecycle status (inactive, active, paused...).
    status              TEXT NOT NULL DEFAULT 'inactive',
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE TABLE IF NOT EXISTS skills (
    skill_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    -- Binding agent (nullable = global skill).
    agent_id       INTEGER,
    -- Directory on the virtual drive where the skill lives.
    skill_directory TEXT NOT NULL,
    -- SemVer string.
    version        TEXT NOT NULL DEFAULT '0.1.0',
    -- SHA-256 of the skill package.
    checksum       TEXT,
    -- Local availability of the skill artefact in the shared cache.
    local_status   TEXT NOT NULL DEFAULT 'Not Cached',
    -- Skill lifecycle status (available, deprecated, archived...).
    status         TEXT NOT NULL DEFAULT 'available',
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    FOREIGN KEY (agent_id) REFERENCES ai_agents(agent_id)
);

CREATE INDEX IF NOT EXISTS idx_skills_agent
    ON skills (agent_id);

-- -------------------------
-- Cache policies (Shared Intelligent Cache)
-- -------------------------

CREATE TABLE IF NOT EXISTS cache_policies (
    policy_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    -- Asset type this policy governs: game, ai_model, ai_agent, skill.
    asset_type     TEXT NOT NULL,
    strategy       TEXT NOT NULL DEFAULT 'lru',
    -- LRU | pinned | adaptive | manual.
    -- Adaptive: promote/demote based on access frequency.
    max_bytes      INTEGER NOT NULL DEFAULT 0,
    -- 0 = unlimited for this policy.
    max_blocks     INTEGER NOT NULL DEFAULT 0,
    -- 0 = unlimited for this policy.
    enabled        INTEGER NOT NULL DEFAULT 1,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now')),
    UNIQUE (name, asset_type)
);

CREATE INDEX IF NOT EXISTS idx_cache_policy_type
    ON cache_policies (asset_type);

-- Migration bookkeeping: tracks pending schema bumps applied to an
-- existing cloudplay.db so upgrades never run twice.
CREATE TABLE IF NOT EXISTS schema_migrations (
    version      INTEGER PRIMARY KEY AUTOINCREMENT,
    applied_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

-- -------------------------
-- Phase 2 shared-cache extention
-- -------------------------

-- Job ID for pin-to-cache bookkeeping (per-asset, per-request).  Used by
-- the CLI `model pin` to report progress and to allow pinning the same
-- asset twice without creating duplicate blocks.
CREATE TABLE IF NOT EXISTS cache_jobs (
    job_id         INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_type     TEXT NOT NULL,
    asset_id       INTEGER NOT NULL,
    block_path     TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending',
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_cache_jobs_asset
    ON cache_jobs (asset_type, asset_id);

-- Resolved virtual location of a cached block, so the UI can show a
-- display path and local path regardless of whether the block came from
-- the game table or an AI asset table.
CREATE TABLE IF NOT EXISTS cache_locations (
    location_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    block_id       INTEGER NOT NULL REFERENCES cache_blocks(block_id),
    asset_type     TEXT NOT NULL,
    asset_id       INTEGER NOT NULL,
    display_path   TEXT NOT NULL,
    local_path     TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_cache_location_block
    ON cache_locations (block_id);

-- -------------------------
-- Phase 5.3: cloud manager
-- -------------------------
CREATE TABLE IF NOT EXISTS cloud_transfers (
    transfer_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id     INTEGER NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'copy_to_cache',
    remote_path    TEXT NOT NULL,
    is_dir         INTEGER NOT NULL DEFAULT 0,
    dest_rel       TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'queued',
    bytes_done     INTEGER,
    bytes_total    INTEGER,
    speed_bps      INTEGER,
    progress_known INTEGER NOT NULL DEFAULT 0,
    files_done     INTEGER,
    error          TEXT,
    attempts       INTEGER NOT NULL DEFAULT 1,
    retry_of       INTEGER,
    created_at     TEXT NOT NULL,
    started_at     TEXT,
    finished_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_cloud_transfers_status ON cloud_transfers (status);

CREATE TABLE IF NOT EXISTS cloud_events (
    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    at         TEXT NOT NULL,
    level      TEXT NOT NULL,
    kind       TEXT NOT NULL,
    message    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cloud_settings (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
"""
