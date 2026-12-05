# CLOUDPLAY X — Frontend ⇄ API Mapping (Phase 5 + 5.1)

Status of every UI page against the **real** backend. Everything here was
verified by running the server and making requests (see *Verification* at the end);
nothing is assumed from the progress report.

Legend: ✅ implemented and verified · 🟡 partial · ⛔ missing in backend (UI shows a clear
"not integrated / unavailable" state, never an invented value) · 🆕 added in Phase 5 · 🔒 changed in Phase 5.1 (breaking or behavioural, see §6)

## 0. Findings that change the picture

| # | Finding | Evidence | Action |
|---|---------|----------|--------|
| 1 | `_send_json` **exists** (module function and handler method). The reported issue was stale. | `src/api/server.py` | None needed |
| 2 | The real defect: against any database created before the AI schema existed, **4 of 5 endpoints dropped the connection** (`no such column: local_status`, `asset_type`). `CREATE TABLE IF NOT EXISTS` never alters old tables. | Reproduced against the supplied `cloudplay.db` | 🆕 Migration 3 (`_add_legacy_columns`), idempotent; `make_server` now calls `init_schema` |
| 3 | Unhandled exceptions closed the socket instead of returning JSON. | Reproduced | 🆕 `_dispatch` wrapper → JSON 500/503, redacted, logged |
| 4 | `BUILD_STATUS.md` claimed all tests pass. Actual: **2 failed + 1 error** (rclone not installed in the test env; pytest could not collect `test_integration.py`; `test_ai` leaked `CLOUDPLAY_API_KEY` into later tests). | `pytest tests` | Tests fixed (mocking, fixture, env cleanup). **18 passed** |
| 5 | `evict_lru` unlinked whatever path a `cache_locations` row held, even outside the cache directory. | Code read + new test | 🆕 guard in Phase 5. 🔒 Phase 5.1: the Phase 5 fix still deleted the *bookkeeping* of protected files and reported success; now protected entries are skipped and reported (§6) |
| 6 | `verify_integrity` does **not** compare checksums; `integrity_ok` only means "a cache row exists". | `storage_manager.py` docstring | **Not exposed** as "Verify Integrity" (would give false assurance) |
| 7 | The dashboard returned `"uptime_seconds": 0` hard-coded. | Code | 🆕 Real uptime |

## 1. Conventions

* Same-origin: the Python server serves `frontend/` at `/` and `/assets/*`, so **no CORS** is
  needed and none is sent. `OPTIONS` → 405.
* Local-only policy: when bound to loopback, any `Host` header not in
  `{127.0.0.1, localhost, ::1}` → 403 (DNS-rebinding defence). `POST` with a cross-site `Origin` → 403.
  Binding to a non-loopback address prints a warning.
* Auth: `POST` endpoints require `Authorization: Bearer <CLOUDPLAY_API_KEY>` **only when that env var is set**.
  The UI prompts on 401, keeps the key **in memory only**, and never renders it.
* CSP: `default-src 'self'; script-src 'self'; style-src 'self'` — no inline script, no CDNs.
* Errors are always JSON: `{"error": "...", "detail": "..."}`.
* `null` in a response means **"the backend does not measure this"**; the UI renders it as *Not integrated*.
* Secrets: `cloud_accounts.credentials` and agent `config` are never selected/returned by new endpoints.

## 2. Endpoint catalogue

### Existing (verified)

| Method | Path | Request | Response (verified shape) |
|--------|------|---------|---------------------------|
| GET | `/api/dashboard` | – | `{cache:{used_bytes,blocks,distinct_assets}, storage:{games,models,agents,skills}, uptime_seconds}` + 🆕 additive keys below |
| GET | `/api/games` | – | `{games:[{game_id,name,executable,steam_app_id,size_bytes,cloud_path,virtual_drive_id, 🆕local_status,created_at,updated_at}]}` |
| GET | `/api/models` | – | `{models:[{model_id,name,format,size_bytes,quantization,checksum,local_status,account_id,drive_id, 🆕model_path,created_at}]}` |
| GET | `/api/agents` | – | 🔒 `{agents:[{agent_id,name,agent_type,model_id,config_present:bool,manifest_present:bool,status,local_status,created_at}], skills:[{skill_id,name,agent_id,skill_directory,version,checksum,status,local_status}]}` — **the raw `config` field was removed** (it may hold API keys); `manifest_path` is not returned either |
| GET | `/api/agents/{id}/dependencies` | – | 🔒🆕 `{agent_id,agent_name,dependencies:[{role:"model"\|"skill",asset_type,asset_id,name,state:"cached"\|"ready"\|"unavailable",reason}],note}` · 404 unknown agent. Planning only: no download, nothing executed |
| POST | `/api/pin` | `{asset_id:int, asset_type:"game"\|"ai_model"\|"ai_agent"\|"skill"}` | 200 `{ok,asset_type,asset_id,block_id}` · 400 bad payload · 401 · 404 unknown asset · 409 `{error:"cache conflict",code,detail}` 🔒. `code` ∈ `budget_exceeded`, `insufficient_disk_space`, `size_unknown`, `unsafe_source`, `unsupported_source`, `cache_error`, `storage_error` |
| POST | `/api/evict` | 🔒 **`{block_id:int>=1}`** (preferred) or legacy `{asset_type}` | **By block:** 200 `{ok:true,evicted:1,status:"evicted",block_id,asset_type,asset_id,freed_bytes}` · 200 `{ok:true,evicted:0,status:"stale_record_removed"}` · 409 `{ok:false,status:"protected",detail}` (nothing deleted, records kept) · 404 `not_found` · 500 `failed` (file could not be deleted, records kept) · 400 bad `block_id`. **Legacy:** 200 `{ok,asset_type,evicted:0\|1,stale_removed,skipped_protected,detail}` — evicts the oldest *safely evictable* block; `evicted` is 1 only if a file was really deleted; 409 unknown type |

`/api/dashboard` additive keys 🆕: `cloud:{accounts,drives,drives_mounted_live}`, `cached:{games,models,agents}`,
`active_agents`, `disk:{total_bytes,used_bytes,free_bytes}`, `budget_bytes`, `recent_activity:[{kind,text,at}]`,
`background_tasks:null`, `cache_hit_rate:null`.

### Added in Phase 5 🆕 (read-only unless stated)

| Method | Path | Response |
|--------|------|----------|
| GET | `/api/cloud` | `{accounts:[{account_id,name,provider,remote_path,fallback_to,is_default,created_at}], drives:[{drive_id,account_id,name,mount_path,remote_path,size_bytes,used_bytes,status,mounted_live:bool\|null}], rclone:{installed,version,remotes:[]}, transfers:null}` |
| GET | `/api/cache` | 🔒 `{cache_dir, budget:{bytes,source,used_bytes,over_budget,min_free_bytes,min_free_source,allow_unknown_size,config_errors,enforced_on_pin}, by_type:{…}, disk, entries:[{block_id,asset_type,asset_id,name,file,bytes,cached_at,local_path,file_present,eviction_state:"safe"\|"missing"\|"protected",eviction_reason,evictable}], lru_candidates:[oldest SAFE entry per type], policies:[…], history:null}`. `evictable` ⇔ `eviction_state=="safe"`, computed by the same classifier eviction uses |
| GET | `/api/engine` | `{prediction:{events,resolved,avg_accuracy,distinct_sequences,last_event}, reads:{total,games,last_read}, per_game:[{game_id,name,reads,last_read}], not_integrated:[…]}` |
| GET | `/api/system` | raw cumulative counters: `{ts,cpu:{busy_jiffies,total_jiffies,cores},memory,network:{rx_bytes,tx_bytes},disk_io,disk,loadavg,host_uptime_seconds, read_latency:null,active_transfers:null,game_sessions:null,model_load:null,cache_hit_rate:null}`. Rates are computed in the browser from consecutive samples (the backend stays stateless) |
| GET | `/api/health` | `{app,api,sqlite:{ok,quick_check,schema_version,size_bytes,path},rclone,fuse3,cache_dir,problems:{cache,cloud,models,agents:[{severity,message}]}}` |
| GET | `/api/logs` | `{lines:[redacted strings]}` (last 300) |
| POST | `/api/games` | `{name:str(1-200), cloud_path:str(1-500), executable?:str, steam_app_id?:int}` → 201 `{ok,game_id}`; 400 on invalid |
| POST | `/api/models` | `{name, format:GGUF\|Safetensors\|ONNX\|PyTorch\|other, size_bytes?:int>=0, quantization?, checksum?:hex16-128, model_path?}` → 201 `{ok,model_id}`; 400 on invalid |

Both POSTs only write a catalogue row. They download nothing and execute nothing.

## 3. Per-page mapping

### Page 1 — Dashboard · `GET /api/dashboard`, `GET /api/system`, `GET /api/health`
| UI component | Source | Status |
|---|---|---|
| Cloud Accounts / Mounted Drives | `cloud.accounts`, `cloud.drives_mounted_live` (**live** `/proc/mounts`, not the DB flag) | ✅ 🆕 |
| Cache Usage / Free Disk | `cache.used_bytes ÷ budget_bytes`, `disk.free_bytes` | ✅ 🆕 |
| Cached Games / Models / Agents, Active Agents | `cached.*`, `active_agents` | ✅ 🆕 |
| Network Activity / System Activity chart | rates from `/api/system` counters, history kept in the tab only | ✅ 🆕 |
| Recent Activity | `recent_activity` (cache + read events) | ✅ 🆕 |
| System Health | `/api/health.problems` | ✅ 🆕 |
| Active Background Tasks, Cache Hit Rate | `null` | ⛔ no task runner / hit counters in backend |

### Page 2 — Cloud Storage · `GET /api/cloud` + `/api/cloud/*` (Phase 5.3 — full contract in `docs/PHASE_5_3_API.md`)
| Component | Status | Endpoint(s) |
|---|---|---|
| Connected Accounts table (provider, remote, last test, status) | ✅ | `GET /api/cloud/accounts`, overview `GET /api/cloud` |
| Add Account wizard (Provider → Details → Browser sign-in → Test → Finish) | ✅ (OAuth providers: **not tested against a real provider**) | `GET /api/cloud/providers`, `POST /api/cloud/accounts`, `GET /api/cloud/accounts/{id}/auth` (poll while waiting), `POST …/auth/cancel`, `POST /api/cloud/accounts/test`, `POST …/{id}/finish` |
| Reconnect account (expired sign-in; OAuth providers) | ✅ (real login not tested) | `POST /api/cloud/accounts/{id}/reconnect` then poll `GET …/auth`, `POST …/auth/cancel` |
| Edit / Rename / Disconnect account | ✅ (managed remotes only edit/rename; disconnect never touches cloud data) | `PUT /api/cloud/accounts/{id}`, `POST /api/cloud/remotes/{id}/rename`, `DELETE /api/cloud/accounts/{id}?confirm=yes` |
| Remote Drives (rclone remotes), Import, config status | ✅ | `GET /api/cloud/remotes`, `POST /api/cloud/remotes/import` |
| Mount Manager: wizard, drive cards, Open / Browse / Unmount / Reconnect / Settings / Remove record | ✅ | `POST /api/cloud/mount/check`, `/mount`, `/unmount/check`, `/unmount`, `/reconnect`, `/open`; `GET /api/cloud/drives`; `PUT/DELETE /api/cloud/drives/{id}` |
| "Unmount drives when CLOUDPLAY X quits" | ✅ | `GET/PUT /api/cloud/settings` (`{unmount_on_exit}`; PUT needs the API key when one is set) |
| In-app local folder picker (a browser cannot return filesystem paths) | ✅ | `GET/POST /api/cloud/localdirs` (confined to home, `/mnt`, `/media/<user>`; symlinks not selectable) |
| Cloud File Browser, search, New folder, badges | ✅ | `GET /api/cloud/browse`, `POST /api/cloud/folder` |
| Copy to local cache, Transfer Activity (progress, cancel, retry, history) | ✅ | `POST /api/cloud/sync`, `GET /api/cloud/transfers[/{id}]`, `POST …/{id}/cancel`, `POST …/{id}/retry` |
| Connection Diagnostics | ✅ | `GET /api/cloud/diagnostics` |
| Upload, delete/move cloud files, pause/resume | ⛔ not implemented — UI labels them unavailable | – |
| Storage Usage per account (`rclone about`) | ⛔ not shown in the UI | – |

Contract notes (additions after the contract was written): `GET/PUT /api/cloud/settings`; provider `icon` ids; every provider carries
`tested_with_real_provider:false`; every cloud **write** requires the Bearer key when one is configured; cross-Origin POST/PUT/DELETE are refused.
Frontend files: `frontend/assets/js/pages/cloud.js` (composer) and `pages/cloud/{wizard,accounts,mounts,mountwizard,folderpicker,browser,transfers,diagnostics,dialog,logic}.js`.

### Page 3 — Game Library · `GET /api/games`
| Component | Status | Missing backend |
|---|---|---|
| Cards/list, search, status filter, sort, size, cloud location, cache status | ✅ | – |
| Add Game (from cloud) | ✅ 🆕 `POST /api/games` | – |
| Pin to Cache | ✅ `POST /api/pin` (confirmation dialog; backend 409 text shown verbatim) | – |
| Compatibility, Execution Mode, Last Played | ⛔ shown as *Not tracked* | columns `compatibility`, `execution_mode`, `last_played_at` |
| Provider / Mode filters | omitted (no data) | – |
| Launch, Optimize & Prepare, Install Locally, Game Settings, Remove, Import Game | ⛔ notice only | `POST /api/games/{id}/launch`, `/optimize`, `/install`, `PATCH /api/games/{id}`, `DELETE /api/games/{id}`, upload runner |

### Page 4 — AI Workspace · `GET /api/agents`, `GET /api/models`
| Component | Status | Missing backend |
|---|---|---|
| Agents tab: name, type, required model + its cache state, skills count, status, cache | ✅ | – |
| Skills tab | ✅ | – |
| Pin Dependencies | 🔒 ✅ opens the plan from `GET /api/agents/{id}/dependencies` (model + skills, one state each), then pins each *ready* item with `POST /api/pin` and shows each item's real result | agents/skills need a recorded source path |
| Config column | 🔒 `config_present` → "Configured (hidden)" / "None" | – |
| Export Configuration | ✅ client-side; **omits agent `config` contents** | – |
| Description, Version (agents), Workspace Location | ⛔ | columns on `ai_agents` |
| **Tools & MCP tab** | ⛔ `GET /api/tools` does not exist | `{tools:[{name,command,enabled,last_status}]}` — never secrets |
| **Workspaces tab** | ⛔ `GET /api/workspaces` does not exist | `{workspaces:[{id,name,path,agent_id,cache_status,size_bytes}]}` |
| Add/Import Agent, Add Skill, Configure Tool, Open Workspace | ⛔ notice only | create endpoints + manifest validation. **Imported agents/skills are never executed automatically** |

### Page 5 — Model Library · `GET /api/models`
| Component | Status | Missing backend |
|---|---|---|
| Name, size, format filter (GGUF/Safetensors/ONNX), quant, provider (via account), cloud path, cache status | ✅ | – |
| Add Cloud Model | ✅ 🆕 `POST /api/models` | – |
| Download Model / Pin to Local Cache | ✅ `POST /api/pin` (same endpoint) | – |
| Checksum | shows *Recorded, not verified* | a real SHA-256 verifier (finding #6) |
| Runtime Compatibility, RAM Requirements | ⛔ / "—" (no reliable source; nothing estimated) | runtime registry, model metadata parser |
| Readiness | derived **only** from cache state: *Cached — runtime not connected* / *Not ready — not cached* (mounting alone ≠ ready) | – |
| Pause / Resume Download, Verify Integrity, Connect Runtime, Test Model, Import Model | ⛔ notice only | resumable job runner, verifier, runtime adapter, upload runner |

### Page 6 — Smart Cache · `GET /api/cache`, `POST /api/pin`, `POST /api/evict`
| Component | Status | Notes |
|---|---|---|
| Budget, usage, free disk, per-type usage, cached files, LRU candidates | ✅ 🆕 | `eviction_state`: safe / missing (stale) / protected |
| Pin | 🔒 type (game, model, agent, **skill**) + item picker → `POST /api/pin`; backend refusals (budget, disk, size, source) shown verbatim | |
| Evict (row / LRU table) | 🔒 `POST /api/evict {block_id}` for the **selected** row; result reported from the response status | |
| Unpin | 🔒 picker of exact safe entries → block eviction | |
| Clear Safe Cache | 🔒 evicts only block IDs the backend marked `safe`, one request each; summary reports evicted / stale removed / refused / failed with real counts and freed bytes | protected and stale entries are left alone |
| Cache History | ⛔ (`history:null`) | pin/evict event log table |
| Set Cache Budget, Change Cache Directory | ⛔ explains `CLOUDPLAY_BUDGET_BYTES` / `CLOUDPLAY_CACHE` | `PUT /api/settings/cache` |

Safety guarantees (unit-tested, mutation-checked): eviction only deletes a **regular file** (not a symlink) **inside** the cache directory;
it never touches cloud originals (the backend has no code path that deletes remote files);
the backend has no pending-upload concept, so there is nothing to delete there — if uploads are added, they
must be excluded from `evictable`.

### Page 7 — Intelligent Engine · `GET /api/engine`
Real: prediction events, resolved count, average accuracy (`null` until resolved), recorded reads,
per-game read patterns. ⛔ Useful/Wasted Prefetch, Sequential & Startup Prediction, Prefetch Queue,
Workload Priorities, and **all six control buttons** — the optimizer runs in-process and is not exposed.
Proposed: `GET /api/engine/state`, `POST /api/engine/control {action: enable|disable|start|pause|reset}`,
`PUT /api/engine/priorities`.

### Page 8 — Performance Monitor · `GET /api/system`
Real: CPU %, RAM, disk read/write, network down/up (non-loopback), load, uptime; interval selectable
(2/5/10/30 s, stored in the browser); Start/Stop; Export (JSON of the in-tab history).
⛔ Cache hit rate, read latency, active transfers, game sessions, model load (`null`).

### Page 9 — Settings
No settings API exists. Editable and persisted **in the browser only**: live-refresh interval, default
Game Library view. All other categories are **read-only views of real backend values** plus the exact
environment variable that controls them. Browse Directories is ⛔ (a web page cannot browse server folders).
Secrets are never displayed. Proposed: `GET/PUT /api/settings` with an allow-listed schema.

### Page 10 — Diagnostics · `GET /api/health`, `GET /api/logs`
All real: app/API/SQLite (`PRAGMA quick_check`, schema version)/rclone/FUSE3/cache dir, grouped problem
lists (cache files missing or outside cache, mounts recorded but not live, models marked cached with no block
or no checksum, agents missing their model, orphan skills), redacted logs. Export Sanitized Report is
client-side and redacts again (tokens, bearer, home path → `~`).

## 4. Proposed next endpoints (minimum set, priority order)
1. `POST /api/cloud/mount` · `/unmount` (needs confirmation token + audit log).
2. `GET /api/jobs` + job table → unlocks Transfer Activity, Pause/Resume, Active Tasks.
3. `POST /api/models/{id}/verify` **with real SHA-256 comparison** (finding #6).
4. `GET/PUT /api/settings`.
5. `GET /api/engine/state`, `POST /api/engine/control`.
6. `GET /api/tools`, `GET /api/workspaces`.
7. cache event log → Cache History and Cache Hit Rate counters.

## 5. Verification performed
Superseded by the matrix and test report in `BUILD_STATUS.md` (Phase 5.1). Summary: `pytest -q tests` → 57 passed
(rclone mocked, not installed), `compileall` clean, 10 Node tests for `api.js`, Chromium run against a seeded server.
Not verified: real rclone transfers, `lsjson --stat` on a real remote, FUSE.

## 6. Phase 5.1 contract changes (read before upgrading a client)

1. **`GET /api/agents` no longer returns `config`** (security). Use `config_present` / `manifest_present`.
   Verified with a synthetic secret across every GET endpoint, logs, static assets and error bodies.
2. **`POST /api/evict`** accepts `{block_id}`. Statuses: `evicted`, `stale_record_removed`, `protected` (409),
   `not_found` (404), `failed` (500). The legacy `{asset_type}` form is unchanged in shape (`evicted` 0/1) but now
   skips protected entries instead of deleting their bookkeeping, and returns 0 when nothing could be evicted.
3. **`POST /api/pin`** 409 bodies now carry a machine-readable `code`. Pins are refused *before* download when they exceed
   `CLOUDPLAY_BUDGET_BYTES`, leave less than `CLOUDPLAY_MIN_FREE_BYTES` free, have an unknown size
   (unless `CLOUDPLAY_ALLOW_UNKNOWN_SIZE=1`), or have no valid single-file source. Budget is checked at pin time only.
4. **Sources are no longer invented.** Agent/skill sources come from `ai_agents.manifest_path` / `skills.skill_directory`
   (relative paths join the drive of the agent's model). The former hard-coded `gdrive_main:/AI/...` is gone.
5. **`cache_blocks.path` is now `<type>/<id>/<file>`** for new rows (two assets with the same file name from different
   remotes used to fail with a UNIQUE error). Re-pinning no longer adds duplicate `cache_locations` rows.
6. **Migration 4** adds `ai_agents.manifest_path` (idempotent).
7. `GET /api/cache` entries add `eviction_state` / `eviction_reason`; `lru_candidates` lists only safe entries.


## Phase 5.2 additions

| Method | Path | Notes |
|---|---|---|
| GET | `/api/identity` | `{instance_id, pid, db_id, owner, version}`; used by the launcher to verify an instance before attaching. No secrets |
| GET | `/api/ping` | `{ok:true}`; the browser-fallback keep-alive (every 120 s, only when a shutdown token is held) |
| POST | `/api/shutdown` | Header `X-CloudPlay-Shutdown: <token>` required (constant-time compare) + Host/Origin checks. **404 when the server has no token** (systemd service mode). The token reaches the page only via the URL fragment `#cpx=…`, is kept in memory, and is stripped from the address bar |
| GET | `/api/cache` | adds `physical:{registered_bytes, physical_bytes, temporary_bytes, orphan_bytes, protected_bytes, metadata_bytes, available_disk_bytes, missing_block_ids, size_mismatches, orphans, symlinks_ignored}`; `budget.used_bytes` = max(registered, physical) (`used_basis`); each entry adds `last_accessed_at`, `access_recorded`, `access_count`, `locked`, `sha256_recorded`, `verify_state`, `verified_at`; `evictable` is false for locked blocks; LRU ordering by recency |
| POST | `/api/cache/verify` | `{block_id}` → 200 `{state:"Verified"\|"Failed"\|"Unavailable", reason, sha256, source:"catalogue"\|"baseline"}` (404 unknown block); or `{asset_type, asset_id}` → asset result with `blocks[]`, `integrity_ok`, `problems` |
| POST | `/api/cache/lock` | `{block_id, locked?:bool}` → protects a block from LRU and exact eviction (evict → 409 `locked`) |
| POST | `/api/cache/touch` | `{block_id}` → records an app-level use (LRU recency) |
| POST | `/api/pin/manifest` | `{asset_type, asset_id, manifest?}`; without `manifest` it is built from `rclone lsjson -R`. 200 `{ok, files, bytes, readiness}` · 400 · 404 · 409 (invalid manifest / budget / disk / layout) · 502 `{file, detail, state}` (transfer failed; verified files kept for resume) |
| GET | `/api/transfers/<asset_type>/<id>` | `{transfer: per-file state \| null, readiness:{ready, missing_required, files_present, files_total}}` |

Frontend: Smart Cache page shows *Physical Cache Accounting*, *Last used (est.)*, *Integrity*, Verify / Lock buttons;
Model Library *Verify Integrity* calls `POST /api/cache/verify` with the asset.
