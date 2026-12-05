# CloudPlay X Linux — Build Status (Phase 5.3, v1.2.0)

Single source of truth. Nothing is claimed unless it was run; what could not be run here is listed explicitly.

## Phase 5.3 — Cloud Account, Remote & Mount Manager (GUI only)

Goal: connect an account, mount it and browse files **without a terminal**. Workflow:
*Cloud Storage → Add Account → Select Provider → Authorize in Browser → Test Connection → Finish → Mount Drive → Browse Files*.

### Three-way status

**A. Implemented and tested (automatically, in this repo)**

| Capability | How it was tested |
|---|---|
| Provider discovery limited to what the installed rclone reports; blocked option names (`token`, `client_id`, `client_secret`, `ssh`, `*_command`, `key_pem` …) can never be sent from the GUI | pytest (`test_cloud_core`, `test_cloud_api`) against **real rclone 1.60.1** |
| Account wizard backend for credential providers (create → test → finish), pending-account cleanup, duplicate/invalid names, wrong-password and unreachable-server reporting, finish blocked until a test succeeded (≤ 30 min old) | pytest vs a **real local WebDAV server** (`rclone serve webdav`, user + password) |
| Secrets: passwords go to `rclone obscure -` via stdin and into the 0600 config by an atomic editor; never in argv, env, DB, events, logs, API replies or the page DOM | pytest greps config/DB/events/API output for the unique password; Chromium asserts the page never contains it |
| Remote manager: list, import (unmanaged), rename (managed only, blocked while drives/transfers exist), edit options/password, remove account (**cloud data untouched**, verified on disk), encrypted-config refusal, config-permission warning | pytest vs real rclone |
| Browse (lsjson), search, create folder, path-traversal refusal, badges (cloud original / cached / mounted / pinned) | pytest + Chromium |
| Copy cloud → local cache: staging + atomic replace, honest progress (single file = known %, folder = indeterminate), failure text, retry (new row), cancel queued + running (kills only our own child), restart marks interrupted jobs failed, symlinked cache dir refused | pytest vs real rclone; a real race (cancel just after start) was found and fixed |
| Mount supervisor: preflight (rclone, FUSE, path rules, duplicates, remote readable), verified mount (mount table + listable root), busy unmount with guidance, lazy "Detach now", stale-mount cleanup after restart, adoption of a live mount after restart, auto-reconnect (3 tries, 5/15/45 s) then "gave up", external unmount noticed, auto-mount flag, shutdown policy, never kills unrelated processes | pytest with **fake `rclone`/`fusermount3` + fake mount table** (30 tests) **and one real FUSE test** (real rclone mount, busy unmount while another process holds a file, clean unmount) |
| Mount path rules (inside home non-hidden / `/mnt` / `/media/<user>`; no symlinks, not root, empty, writable, not nested in/over another mount, not over cache/work dirs) | pytest |
| API security: Bearer key on every cloud write, cross-Origin refused on POST/PUT/DELETE, bad Host refused, 404/405/400 mapping, no tracebacks, no command surface, no `shell=True` (static test), folder picker confined to safe roots, symlinks not selectable | pytest |
| Frontend: logic + API client (64 Node tests) and a **Chromium end-to-end test** against the real backend: wizard → test → finish → browse → copy to cache → mount (real FUSE) → unmount, with checks for `[object …]`/`null`/`undefined` text and 0 console errors | `tests/frontend/*.mjs`, `tests/test_cloud_ui.py` |
| `.deb` 1.2.0-1 builds; recommends `rclone`, `fuse3` | `build_deb.sh` run; see packaging below |

**B. Implemented but NOT tested against a real provider**

* **Browser (OAuth) sign-in for Google Drive, OneDrive, Dropbox, Box, pCloud, Yandex, HiDrive, put.io, premiumize.me.** The flow is delegated to rclone
  (`rclone config create` runs its own loopback server on port 53682; the token never passes through CLOUDPLAY X). What *was* run: session start →
  auth URL parsed → waiting state → cancel → child stopped, port released, half-created remote removed. What was **not** run: an actual login at any provider.
  Every provider is returned with `tested_with_real_provider: false` and the wizard says so.
* **SFTP, FTP, SMB** credential forms (only WebDAV was exercised end to end).
* Real-provider quirks: rate limits, shared drives, quota (`rclone about`) display, token refresh during long mounts.
* The wizard on the **native GTK/WebKit window** (the tests drive Chromium; the same page is served to both).

**C. Not implemented (the UI says so — no fake buttons)**

* **Upload** to the cloud (button is shown disabled and labelled unavailable) · **delete cloud files** (deliberately never) · **move/rename cloud files**.
* **Pause/resume** of transfers (rclone cannot suspend a copy safely; Cancel and Retry exist).
* **Encrypted rclone configs** (`RCLONE_ENCRYPT_V0`): refused with an explanation; the user must decrypt outside the app.
* **Custom OAuth client id/secret** (blocked by design; rclone's built-in app credentials are used).
* A **GUI-launched auto-start at login** for "auto-mount": the flag mounts flagged drives whenever the API starts (app start or the existing systemd service); a separate login hook was not added.
* FUSE read-through cache integration with the game/model cache (still Phase 6 design only).

### Environment differences from Phase 5.2

Phase 5.2 had **no rclone**. Phase 5.3 was developed with **rclone 1.60.1 (Ubuntu 24.04 apt version) and working FUSE** in the container, so
local-WebDAV and real-FUSE behaviour *were* exercised. Still no real cloud account, no GTK window, no systemd, no E8400 timing.

### Bugs found by the real-rclone / Chromium runs and fixed in 5.3

`--max-size` made `copyto` skip files (now `--max-transfer`) · cancel racing process start left a copy running · auto-reconnect stopped after one failed try ·
busy unmount waited 6 s before reporting · `PUT` account edit demanded required fields again · diagnostics crashed without a config file · wizard fields,
file-browser and drive-card rendered `[object HTMLDivElement]` / `null` text (native `append` given arrays/`null`) · stray "Unknown" config badge ·
cache audit treated `cache/cloud/` copies as orphans (now reported as bookkeeping) · SIGTERM left mounts behind.

### Phase 5.3.1 — expired sign-in + readability pass (after first user screenshot)
* An expired/revoked OAuth token (`invalid_grant`) is now classified `auth_expired` and shown as a plain sentence; rclone's terminal advice
  ("rclone config reconnect …") is stripped and kept only under *Technical detail*. A one-click **Reconnect account** button appears on the account row,
  in the Mount wizard check, and in the file browser (`POST /api/cloud/accounts/{id}/reconnect`, rclone does the browser sign-in; works for imported remotes too).
  Tested with real rclone: session start → URL → cancel (the real login at Google was NOT tested). Offline machines are classified `network`, not "expired".
* Rendering/clarity: removed blur shadows, drop-shadows, text-shadow, brightness filters and the page gradient (they tore/garbled text on weak GPUs and
  software rendering); dialogs are flat, header/footer fixed with a scrolling body; base font 14→15 px, small sizes +1 px, higher-contrast muted text, Linux font stack.
  Verified in Chromium screenshots only — not on the native GTK/WebKit window.

### Known cosmetic/limits
* `rclone config` ordering may leave one blank line before `pass =`.
* Mount paths must be under the home folder (non-hidden), `/mnt` or `/media/<user>`.
* One transfer runs at a time (low-resource default).

## Legend

| Label | Meaning |
|---|---|
| **Unit-tested** | pytest/Node, temporary HOME/XDG/DB/cache; rclone mocked or replaced by a local fake |
| **Run for real** | Executed in this environment against the real thing (real `dpkg`, real `sh`, real Chromium, real HTTP server, real files) |
| **Not verified** | Code exists but was **not** run against the real target (reason given) |
| **Not implemented** | No working code |

## Verification environment (and what it cannot prove)

*(Phase 5.2 snapshot, kept for the rows below.)* Headless container, no display, no GTK/WebKit, no systemd. In 5.2 there was no rclone;
see the Phase 5.3 section for what changed. Still not verified: real GTK window, real systemd, any real cloud account, timing on the E8400 target.

## Feature matrix

| Area | Status | Evidence / limits |
|---|---|---|
| Launcher: exact-origin policy, external links → system browser, `javascript:`/`file:`/custom schemes rejected | Unit-tested (table incl. prefix attacks) | `tests/test_gui.py` |
| Launcher: staged GTK/WebKit failure recovery + browser fallback, no orphaned API server | Unit-tested with a **fake toolkit** | **Native GTK window: Not verified** (no display). `src/gui/native.py` has never run against real GTK |
| Browser fallback lifecycle: Quit button, shutdown token (URL fragment → memory only), idle timeout (900 s default), signals, visible failure if no browser | Unit-tested + real Chromium run | Token is never logged (redaction tested) |
| Single-instance / attach policy: registry + `/api/identity` (instance id, pid, DB id); imposters rejected; service never stopped by the GUI | Unit-tested incl. real `serve-api --register` subprocess | |
| Window geometry (1280×720 target, 92 % cap, min 720×480, remembered) | Unit-tested | Applied only in the native window → not verified on screen |
| One canonical `cloudplayx.service` (`cloudplay install-service / uninstall-service`) | Unit-tested with a fake systemd (24 tests) | **Real systemd: Not verified** |
| `.deb` (`packaging/build_deb.sh`, now 1.2.0-1) | Run for real | `dpkg -i`, upgrade over itself, `cloudplay version` → 1.2.0, `dpkg -r`, `dpkg -P`; no `.db`/secrets in package; Ubuntu 24.04 itself not available here |
| Per-user installer `packaging/install.sh` (staged, rollback, idempotent uninstall, data kept) | Run for real, repeated install/upgrade/uninstall under temp HOME | `tests/test_packaging.py` |
| DB: migration 5 + automatic pre-migration backup (0600, newest 3 kept; a failed backup aborts the migration) | Unit-tested; also run on a **copy** of the supplied DB | The supplied `cloudplay.db` itself was not touched (sha256 `03393c4c…` unchanged) |
| True LRU (`last_accessed_at`, deterministic ties, per-type filter), block lock | Unit-tested | Recency = what the app records (pin / verify / touch). **Reads by games are not observable without FUSE → "last used" is labelled an estimate** |
| Physical accounting: registered / physical / temporary / orphan / protected / available disk; symlinks never followed; orphans reported, never auto-deleted | Unit-tested + Chromium | Budget checks use `max(registered, physical)` |
| SHA-256 verification: `Verified` / `Failed` / `Unavailable`; catalogue checksum is authoritative, else the baseline recorded at pin time | Unit-tested (tamper, truncate, missing, symlink, catalogue mismatch) | A *baseline* detects later corruption; it cannot prove the original download was right (UI says which was used) |
| Multi-file assets: manifest validation, traversal/symlink safety, per-file size+SHA-256, resume at file granularity, atomic finalize with rollback, `Partial` after member eviction, readiness only when all required files verified | Unit-tested (42 tests, downloader = local copy) | **Resume is per file** (rclone `copyto` cannot continue a half file). API only (`POST /api/pin/manifest`, `GET /api/transfers/<type>/<id>`); **no UI for per-file progress yet** |
| rclone integration tests, local backend (`tests/test_rclone_local.py`) | **real-rclone variants SKIPPED (6)**; same tests pass against `tests/tools/fake_rclone.py` (6) | The fake checks our subprocess handling only. **Real rclone behaviour and Google Drive: Not verified** |
| FUSE read-through cache | **Not implemented** | Design only: `docs/PHASE_6_FUSE_CACHE_ARCHITECTURE.md`. The `rclone mount` wrapper gives no read-through caching integrated with the cache |
| Optimizer / predictor / prefetch | Simulated | Not connected to real reads |
| Mount/unmount/browse/copy UI and job tracking | **Implemented in Phase 5.3** (see top) | Engine control still not implemented |

## Security (Priority D)

Loopback binding; exact Host validation; cross-origin write protection; `POST /api/shutdown` needs a per-launch token
(`hmac.compare_digest`, 404 when no token); log redaction; no credentials in frontend storage; data/cache dirs 0700, DB and
registry files 0600, atomic config writes; imported agent/skill content is never executed; manifest path traversal and
symlinks rejected; destructive cache operations never follow symlinks; DB backup before migrations.
Limits: permissions of an existing user-chosen DB directory are left as the user set them.

## Test report (final run, Phase 5.3)

| Command | Result |
|---|---|
| `python3 -m pytest -q tests` | **359 passed, 1 skipped** |
| `node --test tests/frontend/*.mjs` | 64 passed |
| `python3 -m compileall -q src tests` | clean |
| `sh packaging/build_deb.sh` | builds `cloudplayx_1.2.0-1_all.deb` |

Per file: cloud_core 82 · gui 65 · manifest 42 · cache_safety 32 · cloud_mounts 30 (incl. 1 real-FUSE test) · cloud_api 28 · service 24 ·
cache_engine 19 · rclone_local 12 · api 10 · security 7 · packaging 3 · ai 3 · integration 1 · frontend_js 1 · cloud_ui 1 (Chromium).
The 1 skipped test (`test_cloud_core.py:260`) checks a permission refusal and cannot run as root. The Chromium and real-FUSE tests skip (never "pass") when
Playwright, rclone or `/dev/fuse` is missing.
