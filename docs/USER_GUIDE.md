# CloudPlay X Linux

Lightweight remote-cache CLI and JSON REST API for managing game libraries, AI models, and cloud storage — built on Python standard library only.

> Status: see [BUILD_STATUS.md](BUILD_STATUS.md) for what is implemented, tested, simulated or not implemented. Real rclone transfers and FUSE streaming have **not** been verified. The optimizer/prefetch engine is **simulated** and not connected to real cloud reads.

## Installation

```bash
# Clone the repository (project files are at the repository root)
git clone <repo-url>
cd <repo-dir>

# No external Python dependencies required (stdlib only)
# System requirements:
#   - Python 3.10+
#   - rclone (for cloud mount/sync operations)
#   - systemd (for user service)
```

## Quick Start

```bash
# 1. Initialise the database
python3 -m src.cli.main init

# 2. Add a game to your library
python3 -m src.cli.main game add "My Game" "gdrive_main:/Games/MyGame"

# 3. Start the JSON REST API (serves the 10-page UI at http://127.0.0.1:8000)
python3 -m src.cli.main serve-api
```

## Running the Dashboard

Two web interfaces are available:

### JSON REST API (10-page UI backend) — port 8000
```bash
# Foreground
python3 -m src.cli.main serve-api --host 127.0.0.1 --port 8000

# Or via systemd user service (see below)
```

### Local web dashboard — port 8080
```bash
python3 -m src.cli.main dashboard
```
Opens a lightweight single-page UI at `http://127.0.0.1:8080/` showing cache usage and game list.

## Systemd User Service (Persistent Service mode)

One canonical unit, `cloudplayx.service`, installed per user:

```bash
cloudplay install-service [--port 8000] [--no-start]   # write unit, daemon-reload, enable, start
systemctl --user status cloudplayx.service
journalctl --user -u cloudplayx.service -f
cloudplay uninstall-service                            # stop -> disable -> remove own unit -> daemon-reload (data kept)
```

* The unit uses `~/.local/share/cloudplayx/cloudplay.db` and `.../cache`, binds `127.0.0.1` only, and never writes inside the install directory.
* `uninstall-service` is idempotent and removes only a unit that carries CloudPlay X's own marker.
* A unit left by an older release under another name is migrated only if it carries that marker.

### Two run modes

| Mode | Who owns the API | `cloudplayx-gui` behaviour |
|---|---|---|
| Standalone Desktop (default) | the GUI starts an API on a free loopback port | stops it when the window closes |
| Persistent Service | `cloudplayx.service` | attaches to the *verified* service (identity + same DB) and never stops it |

## CLI Usage

```
cloudplay - CloudPlay X Linux: lightweight remote-cache CLI

Usage:
  cloudplay init [--db PATH]                    Initialise the SQLite database schema
  cloudplay status [--db PATH]                  Report cache size and budget
  cloudplay mount REMOTE MOUNTPOINT [--flags...] Mount a remote with rclone (background)
  cloudplay game add NAME CLOUD_PATH            Add a game to the catalogue
  cloudplay game list                           List all games in the catalogue
  cloudplay sync NAME [--remote REMOTE]         Sync a catalogue game with its remote file list
  cloudplay model add NAME FORMAT SIZE CHECKSUM [--db PATH]  Register an AI model
  cloudplay model list [--db PATH]              List registered AI models
  cloudplay model pin NAME [--db PATH]          Pin a model into the shared cache
  cloudplay dashboard                           Start the local web dashboard (localhost:8080)
  cloudplay serve-api [--host HOST] [--port PORT] [--db PATH]  Start the JSON REST API
  cloudplay install-service                     Install the API as a systemd user service
  cloudplay uninstall-service                   Stop and disable the systemd user service
  cloudplay diagnose                            Diagnostic report (rclone, database, API port)
  cloudplay version                             Print version
```

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `CLOUDPLAY_DB` | `cloudplay.db` | Path to SQLite database |
| `CLOUDPLAY_CACHE` | `~/.cloudplay/cache` | Cache directory |
| `CLOUDPLAY_BUDGET_BYTES` | `8589934592` (8 GiB) | Cache budget, checked **before each pin** (not continuously) |
| `CLOUDPLAY_MIN_FREE_BYTES` | `1073741824` (1 GiB) | Free-disk reserve a pin must leave untouched |
| `CLOUDPLAY_ALLOW_UNKNOWN_SIZE` | (unset) | `1` = allow a pin whose size cannot be determined (transfer is bounded by rclone `--max-size`); default is to refuse |
| `CLOUDPLAY_API_KEY` | (none) | Bearer token for `/api/pin`, `/api/evict`, `/api/games`, `/api/models` |
| `CLOUDPLAY_FRONTEND` | `frontend/` | Directory served as the UI |

### Example Workflow

```bash
# Set up database
cloudplay init

# Add cloud account (via rclone config first)
rclone config

# Add a game
cloudplay game add "Elden Ring" "gdrive_main:/Games/EldenRing"

# List games
cloudplay game list

# Start API server
cloudplay serve-api

# In another terminal, pin an AI model
cloudplay model add "phi-3-mini" "GGUF" 2147483648 "abc123..."
cloudplay model pin "phi-3-mini"

# Check cache status
cloudplay status
```

## Architecture

- **Database**: SQLite with tables for games, AI models, cloud accounts, cache blocks, and migrations
- **Cache**: Shared block-level cache with LRU eviction, budget enforcement
- **AI Models**: Catalogue with local_status (Not Cached / Cached), pin/evict via API
- **API**: ThreadingHTTPServer (stdlib) serving JSON endpoints + embedded 10-page dark-mode UI
- **Dashboard**: Separate lightweight HTTP server on port 8080

## Cache safety rules

* Eviction is by exact `block_id` (`POST /api/evict {"block_id": N}`); the old `{"asset_type": T}` form still works and
  evicts the oldest *safely evictable* block of that type.
* Only a regular file (not a symlink) inside the cache directory is ever deleted. Anything else is **protected**:
  nothing is deleted, its records are kept, and the API answers 409.
* A record whose file is already gone is reported as `stale_record_removed`, never as an eviction.
* Cloud originals are never deleted: the only rclone verbs used are `copyto` (download) and `lsjson` (size lookup).
* A pin is refused, before any download, if it would exceed the budget or the free-disk reserve, if the size is unknown,
  or if the source looks like an rclone option. Directory assets go through `POST /api/pin/manifest` (per-file
  verification, atomic finalize; the asset is never "Cached" until every file is verified).
* The budget counts the larger of *registered* and *physical* bytes, so orphans and interrupted transfers cannot hide.
  Orphans/temporary files are reported on the Smart Cache page and never deleted automatically.
* LRU eviction orders by `last_accessed_at`; **it only knows uses the app records** (pin, verify, touch), because game
  file reads are not observable without FUSE. Locked blocks are never evicted.
* *Verify* does a real SHA-256: against the catalogue checksum when it is a 64-hex value, otherwise against the hash
  recorded when the file was cached (detects later corruption, not a wrong original); with neither it says `Unavailable`.
* Before any schema upgrade of an existing database a consistent copy is written next to it
  (`cloudplay.db.bak-v<N>-<time>`, mode 0600, newest 3 kept).
* Agent `config` is never returned by the API; `GET /api/agents` exposes `config_present` / `manifest_present` only.
* To pin agents/skills, record their cloud file path: `ai_agents.manifest_path`, `skills.skill_directory`
  (single files; relative paths are joined to the drive of the agent's model).

## Cloud Storage — connect, mount and browse (no terminal)

Everything is done in the app. You never run `rclone config`, a mount command, or edit a config file.

**First run (graphical)**
1. Install: open the `.deb` in your software centre (or `sudo apt install ./cloudplayx_1.2.0-1_all.deb`). This also installs `rclone` and `fuse3`.
   If FUSE was just installed, log out and in once. The page **Cloud Storage → Connection Diagnostics** tells you what is missing, in plain words.
2. Open **CLOUDPLAY X** from the applications menu → **Cloud Storage**.
3. **Add Account** → choose a provider (Google Drive, OneDrive, Dropbox, Box, WebDAV, SFTP, …) → give it a name.
4. Browser providers: **Authorize in Browser** — your normal browser opens the provider's own sign-in page; return to CLOUDPLAY X when it says
   "authorised". Account-details providers (WebDAV, SFTP, FTP, SMB): fill in the form; the password field is masked, is sent once to the local
   backend and is never shown again.
5. **Test Connection** → **Finish**. The account appears under *Connected Accounts*.
6. **Mount Drive** → pick the account → cloud folder (empty = whole drive) → local folder (default `~/CloudPlayX/<name>`, or *Choose folder…*) →
   options (read-only by default; low-resource defaults) → **Mount**. **Open Drive** shows it in your file manager.
7. **Browse Files** (or the *Cloud File Browser* card): browse, search, create folders, tick items → **Copy to local cache** (watch *Transfer Activity*).
8. **Unmount** when done. If a program is still using the drive you get a plain explanation and an optional **Detach now**.

**Safety guarantees**: removing an account or drive record never deletes cloud data; there is no "delete cloud file" action; unmounting only ever touches
mounts CLOUDPLAY X created itself; mount folders must be empty, real (non-symlink) folders inside your home, `/mnt` or `/media/<you>`;
credentials are never put in logs, the database, command lines or browser storage.

**What is verified and what is not** (details in `BUILD_STATUS.md`): tested with real rclone 1.60.1 against a local WebDAV server, with a real FUSE mount and in
real Chromium. **Browser sign-in for Google Drive/OneDrive/Dropbox/Box etc. was not tested against the real providers** — it is rclone's own flow, but nobody here
has logged in to them yet. Not implemented: upload, pause/resume, encrypted rclone configs, custom OAuth client IDs.

## Install as a desktop app (Ubuntu)

```bash
# Option A - .deb (system-wide, appears in the applications menu)
packaging/build_deb.sh                      # -> dist/cloudplayx_<version>-1_all.deb (version from src/version.py)
sudo apt install ./dist/cloudplayx_1.2.0-1_all.deb
cloudplayx-gui                              # or open "CLOUDPLAY X" from the menu

# Option B - per-user script (no sudo)
packaging/install.sh                        # add --systemd for an optional user service
packaging/install.sh --uninstall            # removes the app, keeps your data
```

* Your data lives in `~/.local/share/cloudplayx/` (database + cache), never inside the install directory,
  so removing or upgrading the package does not delete it.
* `cloudplayx-gui` opens a native window (needs `python3-gi` + `gir1.2-webkit2-4.1`, installed automatically by apt as
  recommended packages). Without them it opens your browser instead. `cloudplayx-gui --browser` forces the browser.
* Cloud accounts, mounting and browsing need `rclone` and `fuse3` (apt installs both as recommended packages). FUSE read-through caching for games/models is not integrated.
* The native window itself has not been run on a real desktop yet (see BUILD_STATUS.md).
* Two modes: **Standalone Desktop** (default; the GUI starts its own loopback API and stops it on exit) and
  **Persistent Service** (`cloudplay install-service`; the GUI attaches to the verified service and never stops it).
  `cloudplayx-gui --quit` stops a GUI-owned instance; in browser mode the page has a Quit button and the API stops
  itself after 15 idle minutes (`--idle-timeout`).

### Verify on Ubuntu 24.04

```bash
sudo apt install ./cloudplayx_1.2.0-1_all.deb
cloudplay version                                  # CloudPlayX Linux v1.2.0
cloudplayx-gui --check                             # reports whether the native window can start (exit 0/2/3/4)
cloudplayx-gui                                     # real window; if it fails, the browser fallback opens
# optional persistent service
cloudplay install-service && systemctl --user status cloudplayx.service
curl -s http://127.0.0.1:8000/api/identity
cloudplay uninstall-service                        # data in ~/.local/share/cloudplayx is kept
sudo apt remove cloudplayx                         # data kept; `purge` also keeps ~/.local/share/cloudplayx
```
Please report the results of the native window and systemd steps: they were not run in the build environment.

## Run on Ubuntu

```bash
sudo apt update && sudo apt install -y python3 rclone fuse3     # rclone/fuse3 only needed for real cloud use
python3 -m src.cli.main init                                    # creates/migrates ./cloudplay.db
# optional limits
export CLOUDPLAY_BUDGET_BYTES=$((20*1024**3)) CLOUDPLAY_MIN_FREE_BYTES=$((2*1024**3))
python3 -m src.cli.main serve-api --host 127.0.0.1 --port 8000  # UI + API at http://127.0.0.1:8000
```

## Testing

```bash
python3 -m pytest -q tests            # unit + API tests (no network); real-rclone tests skip if rclone is absent
python3 -m compileall -q src tests
node --test tests/frontend/api.test.mjs   # frontend error handling (Node 18+, optional)
```

All tests use temporary HOME/XDG, databases and directories. `tests/test_rclone_local.py` runs against the real rclone
(local backend, no credentials) when it is installed and otherwise against a small fake CLI; with rclone installed run
`python3 -m pytest -q tests/test_rclone_local.py -rs` and expect 0 skipped. None of this verifies Google Drive.
