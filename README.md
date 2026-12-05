<div align="center">

# ☁️ CLOUDPLAY X

**Connect, mount and browse your cloud storage on Linux — entirely from a GUI, no terminal.**

![Python](https://img.shields.io/badge/Python-3.10+-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Linux-Ubuntu%2024.04-E95420?logo=ubuntu&logoColor=white)
![Version](https://img.shields.io/badge/version-1.2.0-2f7bff)
![License](https://img.shields.io/badge/license-MIT-green)

</div>

CLOUDPLAY X is a lightweight desktop cloud manager built on [rclone](https://rclone.org). You never run `rclone config`, a mount command or edit a config file:
add an account, sign in through your browser, test it, mount it as a normal folder and browse your files from one page.

**Workflow:** Cloud Storage → Add Account → Select Provider → Authorize in Browser → Test Connection → Finish → Mount Drive → Browse Files

## Screenshots

> Captured from the real app against a local WebDAV test server (no personal cloud account is shown).

| Choose a provider | Account details |
|---|---|
| ![Choose provider](docs/screenshots/01-choose-provider.png) | ![Account details](docs/screenshots/02-account-details.png) |

| Test connection | Mount wizard |
|---|---|
| ![Test connection](docs/screenshots/03-test-connection.png) | ![Mount wizard](docs/screenshots/04-mount-wizard.png) |

**Accounts, mounted drive, file browser and transfers**

![Cloud Storage overview](docs/screenshots/05-cloud-storage-overview.png)

## Features

- **5-step account wizard** for Google Drive, OneDrive, Dropbox, Box, WebDAV, SFTP and other providers your installed rclone supports.
- **Real mounting** (FUSE 3) with safety checks, a folder picker, safe unmount, auto-reconnect and recovery of stale mounts.
- **Cloud file browser** with badges (cloud original / cached / mounted / pinned) and **copy to local cache** with honest progress, cancel and retry.
- **Reconnect account** in one click when a provider sign-in expires — no terminal advice, no raw errors.
- Lightweight: Python standard-library backend, vanilla JavaScript frontend, SQLite. Low-resource defaults for older PCs.

## Security

Loopback-only API with Host/Origin checks and optional API key · no `shell=True`, only validated argument arrays · OAuth tokens never pass through the app ·
passwords go to rclone through stdin and are stored obscured in a `0600` config · secrets never reach logs, the database, the frontend or browser storage ·
removing an account never deletes cloud data and there is no "delete cloud file" action · mounts only touch folders CLOUDPLAY X created.

## Install (Ubuntu 24.04)

Download `cloudplayx_1.2.0-1_all.deb` from the Releases page (or build it with `sh packaging/build_deb.sh`), open it in your software centre, then start
**CLOUDPLAY X** from the applications menu. It installs `rclone` and `fuse3` as recommended packages. Full first-run guide: [docs/USER_GUIDE.md](docs/USER_GUIDE.md).

## Honest status

| | |
|---|---|
| ✅ **Tested** | Real rclone 1.60.1 against a local WebDAV server; a real FUSE mount, busy unmount and auto-reconnect; the whole UI flow in Chromium; 362 Python + 64 frontend tests. |
| ⚠️ **Implemented, not tested with a real provider** | Browser sign-in for Google Drive, OneDrive, Dropbox, Box and similar (rclone's own flow); SFTP/FTP/SMB forms; the native GTK window. |
| ⛔ **Not implemented** | Upload, pause/resume of transfers, encrypted rclone configs, custom OAuth client IDs, delete/move cloud files (deliberately never). |

Details: [BUILD_STATUS.md](BUILD_STATUS.md) · API: [docs/PHASE_5_3_API.md](docs/PHASE_5_3_API.md) · UI ↔ API map: [docs/FRONTEND_API_MAPPING.md](docs/FRONTEND_API_MAPPING.md)

## Run from source

```bash
sudo apt install rclone fuse3 python3
python3 -m src.api.server --port 8080      # then open http://127.0.0.1:8080
python3 -m pytest -q                        # tests
```

## Author

**Hafiz Abdullah Waseem** — [GitHub](https://github.com/hafizabdullahwaseem) · Lahore, Pakistan · NextGen Tech Lab

## License

MIT — see [LICENSE](LICENSE).
