# Phase 5.3 — Cloud Manager API contract

Single source of truth for `src/api/cloud_routes.py` (backend) and `frontend/assets/js/pages/cloud*` (GUI).
All routes are JSON, same-origin, loopback-only. Existing protections apply to **every** method:
exact Host check, `Origin` must equal `Host` for POST/PUT/DELETE, Bearer key when `CLOUDPLAY_API_KEY` is set
(all cloud **writes** need it; reads do not, as for the other pages).

Errors: `{"error": "<short>", "detail": "<human sentence>", "code": "<machine_code>", ...extras}`.
Status codes: 400 invalid input · 401 key · 404 unknown id · 409 state conflict · 422 preflight failed ·
502 rclone/provider failure · 503 rclone/FUSE missing · 504 timeout · 500 internal (never a traceback).

## Objects

**Account**
`{account_id, name (display name), remote_name, provider (rclone type, e.g. "drive"), provider_label, state: "pending"|"active",
 managed: bool (CLOUDPLAY X created the rclone remote and may edit/delete it), remote_path ("remote:"), is_default,
 created_at, last_test_at|null, last_test_ok: true|false|null, last_test_error|null,
 config_status: "configured"|"missing"|"auth_incomplete"|"unknown", drives_count}`

**Drive** (a row of `virtual_drives`)
`{drive_id, account_id, account_name, provider, name, remote_path ("remote:sub/folder"), remote_subpath, mount_path,
 managed: bool, status: "mounted"|"unmounted"|"mounting"|"unmounting"|"reconnecting"|"error"|"stale",
 mounted_live: bool|null, read_only: bool, pid|null, started_at|null, last_status_at|null, last_error|null,
 options: {read_only: bool, vfs_cache_mode: "off"|"minimal"|"writes"|"full", vfs_cache_max_size: "1G",
           dir_cache_time_s: int, auto_mount: bool, reconnect: "auto"|"manual"}}`
Legacy rows (`managed:false`) are shown with `mounted_live` only; they cannot be unmounted by the app.

**Transfer**
`{transfer_id, account_id, kind: "copy_to_cache", remote_path, is_dir, dest_display (~ path), status: "queued"|"running"|"succeeded"|"failed"|"cancelled",
 bytes_done|null, bytes_total|null, speed_bps|null, percent|null, progress_known: bool, files_done|null, error|null,
 attempts, retry_of|null, created_at, started_at|null, finished_at|null}`
`percent` is non-null only when `progress_known` (rclone reported a real total). Otherwise show an indeterminate bar.

**Check** `{id, ok: bool, severity: "error"|"warn"|"info", message}`

## Providers & remotes

| Method / path | Body / query | Response |
|---|---|---|
| GET `/api/cloud` | – | existing keys `{accounts, drives, rclone}` (additive fields, accounts = active only) + `transfers: {active, queued, recent:[Transfer]}` |
| GET `/api/cloud/providers` | – | `{rclone:{installed,version}, providers:[{id, label, description, icon, auth:"browser"|"credentials", featured: bool, fields:[Field], tested_with_real_provider: false}]}` where `Field = {name,label,help,type:"string"|"bool"|"int"|"enum"|"password",required,advanced,default,choices:[{value,help}]}`. Only providers the **installed rclone** reports AND the app can authenticate safely are returned. 503 if rclone missing |
| GET `/api/cloud/remotes` | – | `{config_file, encrypted: bool, remotes:[{remote_name,type,registered:bool,account_id|null,managed:bool,config_status}]}` (names/types only – never values) |
| POST `/api/cloud/remotes/import` | `{remote_name, display_name?}` | 201 `{account}` – registers an **existing** rclone remote (`managed:false`; removing it later never edits rclone's config) |
| POST `/api/cloud/remotes/{account_id}/rename` | `{new_remote_name}` | 200 `{account}`; 409 if the name is taken, the remote is not managed, has drives/transfers, or catalogue rows (games/models) reference the old name |

## Account wizard (steps 2–5)

| Method / path | Body | Response |
|---|---|---|
| POST `/api/cloud/accounts` | `{provider, remote_name, display_name, options:{k:v}, secrets:{k:v}}` | **browser providers**: 202 `{account(state pending), auth:{required:true, session:AuthSession}}`. **credentials providers**: 201 `{account(state pending), auth:{required:false}}` (remote created). 400 on invalid/duplicate name (`code: "duplicate_remote"` → 409) |
| GET `/api/cloud/accounts/{id}/auth` | – | `AuthSession = {session_id, state:"starting"|"waiting_for_browser"|"succeeded"|"failed"|"cancelled"|"timeout", auth_url|null, message, expires_at}` |
| POST `/api/cloud/accounts/{id}/auth/cancel` | `{}` | 200 `{account|null}` – stops the app-owned rclone auth process, deletes the pending account **and** its half-created remote |
| POST `/api/cloud/accounts/test` | `{account_id}` | 200 `{ok, account_id, remote_name, provider, accessible, latency_ms, root_entries|null, quota:{total,used,free}|null, error:{code,message,hint}|null, tested_at}` – real read-only `lsjson`/`about`; `ok:false` is still HTTP 200 |
| POST `/api/cloud/accounts/{id}/finish` | `{}` | 200 `{account(state active)}`; 409 `code:"not_tested"` unless the latest test succeeded |
| GET `/api/cloud/accounts` | – | `{accounts:[Account]}` (active) |
| PUT `/api/cloud/accounts/{id}` | `{display_name?, options?, secrets?}` | 200 `{account}`; options/secrets only for `managed` remotes (else 409) |
| DELETE `/api/cloud/accounts/{id}?confirm=yes` | – | 200 `{ok, removed_remote: bool, note}`; 409 `code:"mounted"` while a drive is mounted; never touches cloud data. Without `confirm=yes` → 400 |

## Mounts

| Method / path | Body / query | Response |
|---|---|---|
| GET `/api/cloud/localdirs?path=` | – | `{path, parent|null, writable, roots:[{label,path}], dirs:[{name,path,writable}]}` – graphical folder picker data; only inside home, `/mnt`, `/media/<user>`; symlinks listed as not selectable |
| POST `/api/cloud/localdirs` | `{parent, name}` | 201 `{path}` – creates one folder (0700) |
| GET `/api/cloud/drives` | – | `{drives:[Drive], fuse:{ok,message,details:[…]}, supervisor:{running,managed_mounts}}` |
| POST `/api/cloud/mount/check` | `{account_id, remote_subpath?, mount_path?, options?}` | 200 `{ok, checks:[Check], mount_path, default_mount_path, defaults:{…options}}` |
| POST `/api/cloud/mount` | `{account_id, name?, remote_subpath?, mount_path?, options?}` **or** `{drive_id}` (re-mount a saved drive) | 201 `{drive:Drive}` only after `/proc/mounts` shows the mount **and** the root is listable; 422 `{checks}` when preflight fails; 502 with rclone's redacted last log lines |
| POST `/api/cloud/unmount/check` | `{drive_id}` | `{active, managed, warnings:[str], open_files:[{pid,name}], safe}` |
| POST `/api/cloud/unmount` | `{drive_id, confirm: true, lazy?: bool}` | 200 `{drive}` after verifying the mount is gone; 409 `code:"busy"` with `detail` + `howto:[str]`; 400 without `confirm:true` |
| POST `/api/cloud/reconnect` | `{drive_id}` | 200 `{drive}` (unmount stale + mount again) |
| PUT `/api/cloud/drives/{id}` | `{name?, options?}` | 200 `{drive, restart_required: bool}` |
| DELETE `/api/cloud/drives/{id}` | – | 200 `{ok}`; 409 while mounted |
| POST `/api/cloud/open` | `{drive_id}` | 200 `{ok}` – opens a **managed, live** mount in the desktop file manager; 409 otherwise; 501 when there is no desktop session |

## Browser, transfers, diagnostics

| Method / path | Body / query | Response |
|---|---|---|
| GET `/api/cloud/browse?account_id=&path=&q=&deep=0|1` | – | `{account_id,path,parent|null,breadcrumbs:[{name,path}],entries:[{name,path,is_dir,size|null,modified|null,mime|null,cloud_original:true,cached:bool,mounted_path:str|null,pinned:bool}],count,truncated}`; directories first; capped at 5000 entries |
| POST `/api/cloud/folder` | `{account_id, path, name}` | 201 `{path}`; 409 if it exists |
| POST `/api/cloud/sync` | `{account_id, items:[{path,is_dir}]}` (≤200) | 202 `{transfers:[Transfer]}` – queued copy **from cloud into the local cache** (never uploads, never deletes) |
| GET `/api/cloud/transfers?limit=` | – | `{transfers:[Transfer], active:int, queued:int}` |
| GET `/api/cloud/transfers/{id}` | – | `{transfer:Transfer}` |
| POST `/api/cloud/transfers/{id}/cancel` | `{}` | 200 `{transfer}`; 409 if already finished |
| POST `/api/cloud/transfers/{id}/retry` | `{}` | 202 `{transfer}` (new row, `retry_of` set); 409 unless failed/cancelled |
| GET `/api/cloud/diagnostics` | – | `{rclone:{installed,version,config_file,config_permissions_ok,config_encrypted}, fuse:{…}, auth_port:{port,free}, supervisor:{…}, problems:[{severity,message}], events:[{at,level,message}]}` |

**Not implemented (by design in 5.3):** upload, delete-cloud-file, pause/resume of transfers (cancel + retry only), moving files.
Pause is not offered because `rclone copy` cannot be suspended safely across providers.

## Amendments after implementation
* `GET /api/cloud/settings` → `{settings:{unmount_on_exit:bool}}`; `PUT` (key required) accepts only that boolean (400 otherwise).
* Provider objects carry an `icon` id and `tested_with_real_provider:false`.
* `GET/POST /api/cloud/localdirs` is the server-backed folder picker (home, `/mnt`, `/media/<user>`; symlinks listed but not selectable).
* `PUT /api/cloud/accounts/{id}` is a partial update (required provider fields are not re-demanded).
