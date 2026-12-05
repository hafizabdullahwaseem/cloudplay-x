# CloudPlay X Linux — Architecture

**Project:** CloudPlay X Linux (upgraded to an *Intelligent Cloud Storage & Cache Platform*)
**Phase 1:** Architecture upgrade · **Status:** Backend & schema complete; UI deferred to the frontend team

---

## 1. What changed

The product scope has expanded from a *gaming-only remote cache* to an
**Intelligent Cloud Storage & Cache Platform** that manages four asset
classes through one shared cache:

| Asset class | New tables |
|---|---|
| Gaming assets (legacy) | `games`, `cache_blocks`, `access_log`, `prediction_events` (existing) |
| AI models (GGUF, Safetensors, ONNX, …) | `ai_models` |
| AI agents | `ai_agents` |
| Skills / plugins | `skills` |
| Cloud accounts & virtual drives | `cloud_accounts`, `virtual_drives` |
| Cache policies | `cache_policies`, `cache_locations` |

The old skeleton (SQLite storage, rclone remote access, LRU eviction,
Markov prefetch) is preserved unchanged.  Everything now routes through
the new unified interface `src/core/storage_manager.py` so the 10-page
UI can be built against one API instead of four different code paths.

---

## 2. Package layout (after this phase)

```
linux-app/
├── src/
│   ├── db/
│   │   └── database.py      # schema: all tables (see §3)
│   ├── core/
│   │   ├── rclone.py        # unchanged: rclone CLI wrapper
│   │   ├── library.py       # gaming catalogue (unchanged shape)
│   │   ├── sync.py          # unchanged: remote file enumeration
│   │   ├── optimizer.py     # unchanged: Markov prefetch engine
│   │   ├── storage_manager.py   # NEW: unified game+AI cache interface
│   │   └── __init__.py
│   ├── cache/               # unchanged: LRU bookkeeping
│   ├── predictor/           # unchanged: Markov model
│   ├── cli/main.py          # unchanged CLI surface (add more subcommands later)
│   └── ui/dashboard.py      # UI — deferred to the frontend team
├── tests/                   # updated to cover the new schema
└── docs/
    └── ARCHITECTURE.md      # this document
```

**Constraints carried over and enforced here:**
- Pure standard library only (`sqlite3`, `os`, `subprocess`, …). No
  third-party packages.
- SQLite WAL mode, `synchronous=NORMAL`, 5 s busy timeout.
- Memory target: **< 2.8 GB** — cache state lives in SQLite, never in
  process RAM. `storage_manager` and the LRU engine hold no asset data
  in memory.

---

## 3. New 10-page layout

The desktop UI is a single local web app (localhost).  Each page is a
server-rendered view behind REST-ish endpoints on the dashboard server.

| # | Page | Responsibility | Primary data |
|---|------|----------------|--------------|
| 1 | **Dashboard** | At-a-glance health: cache used, today's cache hits/misses, model count, agent count, quick actions. | `cache_stats`, `ai_models`, `ai_agents` |
| 2 | **Cloud Storage** | Manage cloud accounts (`cloud_accounts`) and virtual drives (`virtual_drives`): add remotes, mount points, default account. | `cloud_accounts`, `virtual_drives` |
| 3 | **Game Library** | Browse installed games, their cloud drives, and *game-side* cache status. | `games`, `cache_blocks` (asset_type='game') |
| 4 | **AI Workspace** | Agents + skills: create/run agents, install & enable skills, view agent-model bindings. | `ai_agents`, `skills` |
| 5 | **Model Library** | Browse AI models: format (GGUF/Safetensors/ONNX), quantization, size, checksum, local cache status. | `ai_models` |
| 6 | **Smart Cache** | Live view of the shared cache: every cached block tagged with its owning asset, one LRU list across games + AI. | `cache_blocks`, `cache_locations` |
| 7 | **Intelligent Engine** | Prefetch policy controls: Markov model status, pre-cache pick (game vs model), eviction strategy. | `prediction_events`, `cache_policies` |
| 8 | **Performance Monitor** | Counters: cache hit ratio, per-type hit ratio, eviction rate, memory headroom, model integrity audit. | `access_log`, `cache_blocks`, `ai_models.checksum` |
| 9 | **Settings** | Account/auth config, cache budget (bytes & block cap), drive mounting, theme. | `cloud_accounts`, `cache_policies` |
| 10 | **Diagnostics** | Logs, schema version, error history, one-click integrity verification for a model, DB rebuild reset. | `schema_migrations`, logs |

Page 6 and Page 8 are the architectural heart of the upgrade: they only
need to talk to `storage_manager`, which normalizes "game id", "model
id", "agent id", "skill id" behind `asset_type`.

---

## 4. Shared Intelligent Cache

**Goal.** One cache that serves both the game pipeline and the AI
pipeline, so e.g. a preload that benefits from predictor feedback can
evict a model block with the same LRU machinery that evicts a game
texture.

### 4.1 How caching works

1. Every cached byte-range is one row in **`cache_blocks`**.
   The `asset_type` column is the discriminator:
   - `'game'`  — legacy gaming assets (default for zero-downtime
     upgrades; existing rows are untouched).
   - `'ai_model'`, `'ai_agent'`, `'skill'` — AI assets.
2. `access_log` records every read with the same `asset_type` concept
   (currently keyed on `game_id` for games).  In Phase 2 the column set
   is extended so AI reads are logged with the proper asset id.
3. **LRU is computed over `cache_blocks` by `asset_type`**, so a
   "smart cache" can keep 2 GiB of hot game data and 500 MiB of hot
   model data with separate, independently sized policies.
4. `cache_locations` maps a `block_id` back to a display path and local
   path so the UI can render `/Smart Cache` without knowing about the
   underlying storage layout.

### 4.2 Cache policies (`cache_policies`)

Each policy governs one `asset_type`:

| strategy | Behaviour |
|---|---|
| `lru` | Evict the least-recently-used block. |
| `pinned` | Never auto-evict; removed only by explicit user action. |
| `adaptive` | Promote frequently re-read blocks, demote cold ones. |
| `manual` | Admin-managed; the UI holds the list. |

Each row carries `max_bytes` and `max_blocks` (0 = unlimited).  The
unified interface reads the policy for `asset_type` before every
eviction, so the Smart Cache page can enforce "games ≤ 8 GiB, AI models
≤ 2 GiB" with the same code path.

### 4.3 One eviction pass

```
evict_lru(asset_type)
  policy = read policy for asset_type (or global default)
  while budget exceeded and blocks remain:
      victim = oldest access_log row for that asset_type
      delete block from cache_blocks (+access_log, +prediction_events)
  update cache_locations rows for the deleted blocks
```

Because `asset_type` is a column, the same function serves games *and*
AI models with no copy-paste.

### 4.4 Integrity verification

`verify_integrity(asset_id, asset_type)` compares the bytes currently in
`cache_blocks` with the stored checksum (`ai_models.checksum`, skills
checksum) and reports `OK / corrupt / partial`.  The Diagnostics page
uses this before offering to re-download an AI model.

---

## 5. Database schema (tables added in this phase)

### Gaming (existing, unchanged shape)

- **games** — game catalogue.  New column `virtual_drive_id` binds a
  game to a cloud drive.
- **cache_blocks** — extended with `asset_type TEXT NOT NULL DEFAULT 'game'`.
- **access_log**, **prediction_events** — unchanged.

### AI

- **cloud_accounts** — name, provider, `remote_path`, credentials blob,
  optional `fallback_to` next-account link, `is_default`.
- **virtual_drives** — one row per mount point: `account_id`, `mount_path`,
  `remote_path`, `size_bytes`, `used_bytes`, `status`.
- **ai_models** — the asset manifest that the frontend pages 4–5 and the
  Smart Cache page read most:
  - `format` — **GGUF**, **Safetensors**, **ONNX**, **PyTorch**, other.
  - `size_bytes` — model artefact size.
  - `quantization` — Q4_0 / Q4_1 / Q5_0 / Q8_0 / F16 / Q6_K / EXL2 / none.
  - `checksum` — SHA-256 of the artefact.
  - `local_status` — **'Cached'** | **'Not Cached'** | **'Partial'**.
  - `account_id`, `drive_id` — optional bindings to cloud storage.
- **ai_agents** — agent definition: `name`, `agent_type`, `model_id`
  FK to `ai_models`, serialised `config`, `status`.
- **skills** — plugin/skills catalogue: `name`, `agent_id` FK
  (nullable = global), `skill_directory`, `version`, `checksum`,
  `status`.
- **cache_policies** — per-asset-type policy (see §4.2).
- **cache_locations** — `block_id → display path / local path`.
- **schema_migrations** — records applied versions so upgrades never
  run twice.

### New constraint enforcement

All FK relationships are declared in SQLite (`REFERENCES`).  The app
code performs application-level checks for the enriched asset tables
(ai_models / agents / skills) since SQLite foreign keys are not
enforced by default.

---

## 6. `storage_manager.py` — unified interface

| Method | Placeholder behaviour (Phase 2 fills in) |
|---|---|
| `pin_to_cache(asset_id, asset_type)` | Records pre-cache intent; returns 0 until Phase 2 streams bytes. |
| `evict_lru(asset_type)` | Deletes the LRU block(s) for `asset_type`; returns count evicted. |
| `verify_integrity(asset_id, asset_type)` | Audits checksums; placeholder result object. |
| `list_cached_blocks(...)`, `cache_stats(...)`, `asset_local_status(...)` | Real read-only helpers built directly on SQLite. |

`asset_type` values are scoped constants in the module
(`ASSET_TYPE_GAME`, `ASSET_TYPE_AI_MODEL`, `ASSET_TYPE_AI_AGENT`,
`ASSET_TYPE_SKILL`) so the UI cannot send a typo'd type.

---

## 7. Upgrade path from the old database

An existing `cloudplay.db` (games / cache_blocks / access_log /
prediction_events) keeps working without conversion:

1. `init_schema()` runs each `CREATE TABLE IF NOT EXISTS` and adds the
   `asset_type` column to `cache_blocks` (default `'game'`).
2. The old rows remain `asset_type='game'`, so gaming behaviour is
   identical.
3. Any AI asset starts as `asset_type='ai_model'` in new rows, so the
   shared cache never sees mixed types in one table without an explicit
   migration decision.
4. Re-run `init_schema()` after the app is upgraded; the schema bump is
   recorded in `schema_migrations`.

---

## 8. What is deliberately out of scope

- No UI implementation (per request; frontend team starts in Phase 2).
- No real streaming of bytes into cache blocks; `pin_to_cache` is a
  placeholder until the I/O layer is written.
- No archive/rclone remote write-back logic; rclone wrapper untouched.
- No model-interpretation runtime (GGUF loads are Phase 3 work).

---

## 9. Phase 2 rollout (backend logic)

These deliverables were added on top of the Phase 1 schema:

- `src/core/storage_manager.py` (257 lines):
  - `pin_to_cache(asset_id, asset_type)` — inserts a real row into
    `cache_blocks` (+ `cache_locations` + `cache_jobs` book-keeping),
    marks ai_models.local_status='Cached'; returns the new block_id.
  - `evict_lru(asset_type)` — deletes the oldest block for an asset
    type from the database (cache_blocks, cache_locations, cache_jobs),
    resets ai_models.local_status back to 'Not Cached'.
  - `verify_integrity(asset_id, asset_type)` — audits existence in the
    catalogue + presence of cached blocks (structured problem list).
  - Helpers: `list_cached_blocks`, `cache_stats`, `asset_local_status`,
    `asset_is_cached`, `cache_block_count`.
- CLI (`src/cli/main.py`): new top-level `model` command group:
  - `model add <name> <format> <size_bytes> <checksum>`
  - `model list`
  - `model pin <name>` (plus `--db` on every subcommand, default
    `$CLOUDPLAY_DB`).
- Tests:
  - `tests/test_ai.py` — full pin → 'Cached' → verify → evict → 'Not
    Cached' cycle, CLI end-to-end (`model add/list/pin`), bad-input
    rejection.
  - `tests/test_db.py` and `tests/test_integration.py` continue to pass
    unchanged.

All phases verified with plain `python3` (no pytest installed): schema
init, seed-row checks, full AI workflow, legacy integration chain, CLI
smoke against a scratch database, and a whole-tree `py_compile`.
