"""CloudManager: accounts, wizard orchestration, connection tests, diagnostics, lifecycle."""
from __future__ import annotations

import json
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from src.core import rclone
from src.core.redact import redact
from src.db import database as db

from . import browser, config_ini, providers
from .auth import AUTH_PORT, AuthSession
from .errors import CloudError
from .mounts import MountSupervisor, fuse_status, is_mounted, normalize_options, DEFAULT_OPTIONS
from .transfers import TransferManager
from .util import clean_text, norm_remote_path, now_iso, valid_remote_name

PENDING_MAX_AGE_S = 2 * 3600
TEST_VALID_S = 1800
HINTS = {
    "auth_expired": "Press Reconnect account and sign in again in your browser. Your files are not affected.",
    "auth_failed": "Sign in again: open Edit on the account, or remove it and add it again.",
    "network": "Check your internet connection (or the server address), then test again.",
    "not_found": "The folder or server could not be found. Check the address or path.",
    "timeout": "The provider is slow to answer. Try again in a moment.",
    "rclone_missing": "Install rclone, then restart CLOUDPLAY X.",
    "unknown": "Open Diagnostics to see recent details.",
}


class CloudManager:
    def __init__(self, db_path, cache_dir):
        self.db_path = str(db_path)
        self.cache_dir = Path(cache_dir)
        self.work_dir = self.cache_dir.parent
        self.mounts = MountSupervisor(self)
        self.transfers = TransferManager(self)
        self._auth = {}                      # account_id -> AuthSession
        self._auth_lock = threading.Lock()
        self._closed = False

    # ------------------------------------------------------------- plumbing
    @contextmanager
    def _db(self):
        with db.get_connection(self.db_path) as c:
            yield c
            c.commit()

    def protected_dirs(self):
        return [self.cache_dir, self.work_dir]

    def log(self, level, kind, message):
        try:
            with self._db() as c:
                c.execute("INSERT INTO cloud_events (at, level, kind, message) VALUES (?,?,?,?)",
                          (now_iso(), level, kind, redact(message)[:500]))
                c.execute("DELETE FROM cloud_events WHERE event_id NOT IN "
                          "(SELECT event_id FROM cloud_events ORDER BY event_id DESC LIMIT 300)")
        except Exception:                    # noqa: BLE001 - logging must never break an operation
            pass

    def events(self, n=30):
        with self._db() as c:
            rows = c.execute("SELECT at, level, message FROM cloud_events ORDER BY event_id DESC LIMIT ?", (n,))
            return [dict(r) for r in rows]

    # -------------------------------------------------------------- settings
    def settings(self):
        with self._db() as c:
            r = c.execute("SELECT value FROM cloud_settings WHERE key='unmount_on_exit'").fetchone()
        return {"unmount_on_exit": (r[0] != "0") if r else True}

    def set_settings(self, body):
        if not isinstance(body, dict) or set(body) - {"unmount_on_exit"} or \
                not isinstance(body.get("unmount_on_exit"), bool):
            raise CloudError("Expected {unmount_on_exit: true|false}.", code="invalid_input")
        with self._db() as c:
            c.execute("INSERT INTO cloud_settings (key, value) VALUES ('unmount_on_exit', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if body["unmount_on_exit"] else "0",))
        return self.settings()

    # ------------------------------------------------------------- rclone cfg
    def _need_rclone(self):
        if not rclone.is_rclone_installed():
            raise CloudError("rclone is not installed. Install the 'rclone' package from your software "
                             "centre and restart CLOUDPLAY X.", status=503, code="rclone_missing")

    def config_file(self):
        try:
            return rclone.config_path()
        except rclone.RcloneError as exc:
            raise CloudError(str(exc), status=503 if exc.code == "rclone_missing" else 502, code=exc.code)

    def _need_writable_config(self):
        self._need_rclone()
        p = self.config_file()
        if p and config_ini.is_encrypted(p):
            raise CloudError("Your rclone configuration is password-protected, which CLOUDPLAY X cannot edit. "
                             "Remove the password protection in rclone, then try again.",
                             status=409, code="config_encrypted")
        return p

    def provider_catalog(self):
        self._need_rclone()
        try:
            return providers.catalog()
        except rclone.RcloneError as exc:
            raise CloudError(str(exc), status=502, code=exc.code)

    # --------------------------------------------------------------- accounts
    def get_account_row(self, account_id):
        with self._db() as c:
            r = c.execute("SELECT * FROM cloud_accounts WHERE account_id=?", (account_id,)).fetchone()
        if r is None:
            raise CloudError("That account does not exist.", status=404, code="account_not_found")
        return dict(r)

    def _config_status(self, row, names, cfg):
        rn = row.get("remote_name")
        if not rn or rn not in names:
            return "missing" if rn else "unknown"
        if row["provider"] in providers.FEATURED and providers.FEATURED[row["provider"]][3] == "browser" \
                or row["provider"] in providers.OTHER and providers.OTHER[row["provider"]][3] == "browser":
            return "configured" if cfg is not None and "token" in config_ini.section_keys(cfg, rn) else "auth_incomplete"
        return "configured"

    def account_view(self, row, names=None, cfg=None, n_drives=None):
        if names is None:
            try:
                names = {n: t for n, t in rclone.remotes_long()}
                cfg = rclone.config_path()
            except rclone.RcloneError:
                names = {}
        if n_drives is None:
            with self._db() as c:
                n_drives = c.execute("SELECT COUNT(*) FROM virtual_drives WHERE account_id=?",
                                     (row["account_id"],)).fetchone()[0]
        label = (providers.FEATURED.get(row["provider"]) or providers.OTHER.get(row["provider"]) or (row["provider"],))[0]
        return {"account_id": row["account_id"], "name": row["name"], "remote_name": row.get("remote_name"),
                "provider": row["provider"], "provider_label": label, "state": row.get("state", "active"),
                "managed": bool(row.get("managed")), "remote_path": row["remote_path"],
                "is_default": bool(row["is_default"]), "created_at": row["created_at"],
                "last_test_at": row.get("last_test_at"),
                "last_test_ok": None if row.get("last_test_ok") is None else bool(row["last_test_ok"]),
                "last_test_error": row.get("last_test_error"),
                "needs_reconnect": row.get("last_test_ok") == 0 and row.get("last_test_error") == rclone.FRIENDLY["auth_expired"],
                "config_status": self._config_status(row, names, cfg), "drives_count": n_drives}

    def list_accounts(self, include_pending=False):
        with self._db() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM cloud_accounts " + ("" if include_pending else "WHERE state='active' ") +
                "ORDER BY account_id")]
        try:
            names = {n: t for n, t in rclone.remotes_long()}
            cfg = rclone.config_path()
        except rclone.RcloneError:
            names, cfg = {}, None
        return [self.account_view(r, names, cfg) for r in rows]

    def list_remotes(self):
        self._need_rclone()
        cfg = self.config_file()
        try:
            remotes = rclone.remotes_long()
        except rclone.RcloneError as exc:
            raise CloudError(str(exc), status=502, code=exc.code)
        with self._db() as c:
            reg = {r["remote_name"]: dict(r) for r in c.execute(
                "SELECT account_id, remote_name, managed, state FROM cloud_accounts WHERE remote_name IS NOT NULL")}
        names = {n: t for n, t in remotes}
        out = []
        for n, t in remotes:
            r = reg.get(n)
            fake = {"remote_name": n, "provider": t}
            out.append({"remote_name": n, "type": t, "registered": bool(r and r["state"] == "active"),
                        "account_id": r["account_id"] if r else None, "managed": bool(r and r["managed"]),
                        "config_status": self._config_status(fake, names, cfg)})
        return {"config_file": redact(str(cfg)), "encrypted": bool(cfg and config_ini.is_encrypted(cfg)),
                "remotes": out}

    def _check_name_free(self, remote_name):
        valid_remote_name(remote_name)
        taken = {n.lower() for n, _ in rclone.remotes_long()}
        with self._db() as c:
            taken |= {(r[0] or "").lower() for r in c.execute("SELECT remote_name FROM cloud_accounts")}
        if remote_name.lower() in taken:
            raise CloudError("A remote with that name already exists. Choose another name.",
                             status=409, code="duplicate_remote")

    def create_account(self, body):
        if not isinstance(body, dict):
            raise CloudError("Expected a JSON object.", code="invalid_input")
        cfg = self._need_writable_config()
        cat = self.provider_catalog()
        prov = cat.get(body.get("provider"))
        if prov is None:
            raise CloudError("That provider is not supported by the installed rclone.", code="unknown_provider")
        display = clean_text(body.get("display_name"), "Display name", max_len=80)
        remote = valid_remote_name(body.get("remote_name"))
        plain, secret = providers.validate_values(prov, body.get("options"), body.get("secrets"))
        if prov["auth"] == "browser" and secret:
            raise CloudError("This provider signs in through the browser; no passwords are accepted.",
                             code="invalid_options")
        with self._auth_lock:
            self._check_name_free(remote)
            if prov["auth"] == "browser" and any(s.running for s in self._auth.values()):
                raise CloudError("Another sign-in is already in progress. Finish or cancel it first.",
                                 status=409, code="auth_in_progress")
            with self._db() as c:
                aid = c.execute(
                    "INSERT INTO cloud_accounts (name, provider, remote_path, remote_name, managed, state) "
                    "VALUES (?,?,?,?,1,'pending')", (display, prov["id"], f"{remote}:", remote)).lastrowid
            row = self.get_account_row(aid)
            if prov["auth"] == "browser":
                sess = AuthSession(uuid.uuid4().hex, aid, remote, prov["id"], plain,
                                   verify=lambda r: "token" in config_ini.section_keys(rclone.config_path(), r))
                sess.on_end = lambda s, aid=aid: self.log(
                    "info" if s.state == "succeeded" else "warn", "auth",
                    f"sign-in for account {aid}: {s.state}")
                self._auth[aid] = sess
                sess.start()
                self.log("info", "account", f"sign-in started for account {aid} ({prov['id']})")
                return {"account": self.account_view(row), "auth": {"required": True, "session": sess.view()}}
        try:                                               # credentials provider
            rclone.run_checked(["config", "create", remote, prov["id"], *[f"{k}={v}" for k, v in plain.items()]],
                               timeout=60)
            if secret:
                config_ini.set_keys(cfg, remote, {k: rclone.obscure(v) for k, v in secret.items()})
            config_ini.ensure_private(cfg)
        except (rclone.RcloneError, CloudError) as exc:
            self._drop_pending(aid, remove_remote=True)
            if isinstance(exc, CloudError):
                raise
            raise CloudError(str(exc), status=502, code=exc.code)
        self.log("info", "account", f"remote created for account {aid} ({prov['id']})")
        return {"account": self.account_view(self.get_account_row(aid)), "auth": {"required": False}}

    def _drop_pending(self, account_id, remove_remote=True):
        try:
            row = self.get_account_row(account_id)
        except CloudError:
            return
        if remove_remote and row.get("managed") and row.get("remote_name"):
            try:
                if row["remote_name"] in [n for n, _ in rclone.remotes_long()]:
                    rclone.delete_remote_config(row["remote_name"])
            except rclone.RcloneError:
                pass
        with self._db() as c:
            c.execute("DELETE FROM cloud_accounts WHERE account_id=? AND state='pending'", (account_id,))

    def auth_status(self, account_id):
        sess = self._auth.get(account_id)
        if sess is None:
            self.get_account_row(account_id)
            raise CloudError("No sign-in is in progress for this account.", status=404, code="no_auth_session")
        return sess.view()

    def reconnect_account(self, account_id):
        """Sign in again for an account whose authorisation expired (OAuth providers only).
        rclone performs the browser flow and rewrites only the token of that remote."""
        self._need_rclone()
        row = self.get_account_row(account_id)
        prov = self.provider_catalog().get(row["provider"])
        if prov is None or prov["auth"] != "browser":
            raise CloudError("This account does not use browser sign-in, so there is nothing to reconnect. "
                             "Use Edit to change its details.", status=409, code="not_oauth")
        self._need_writable_config()
        with self._auth_lock:
            if any(s.running for s in self._auth.values()):
                raise CloudError("Another sign-in is already in progress. Finish or cancel it first.",
                                 status=409, code="auth_in_progress")
            remote = row["remote_name"]
            sess = AuthSession(uuid.uuid4().hex, account_id, remote, prov["id"], {}, mode="reconnect",
                               verify=lambda r: "token" in config_ini.section_keys(rclone.config_path(), r))
            sess.on_end = lambda s, aid=account_id: self.log(
                "info" if s.state == "succeeded" else "warn", "auth", f"reconnect for account {aid}: {s.state}")
            self._auth[account_id] = sess
            sess.start()
        self.log("info", "account", f"reconnect started for account {account_id}")
        return {"account": self.account_view(row), "auth": {"required": True, "session": sess.view()}}

    def cancel_auth(self, account_id):
        row = self.get_account_row(account_id)
        sess = self._auth.pop(account_id, None)
        if sess:
            sess.cancel()
        if row["state"] == "pending":
            self._drop_pending(account_id)
            self.log("info", "account", f"pending account {account_id} cancelled")
            return None
        return self.account_view(row)

    def test_account(self, account_id):
        self._need_rclone()
        row = self.get_account_row(account_id)
        rn = row.get("remote_name")
        if not rn:
            raise CloudError("This account has no rclone remote.", status=409, code="no_remote")
        spec = f"{rn}:"
        t0 = time.monotonic()
        res = {"account_id": account_id, "remote_name": rn, "provider": row["provider"],
               "tested_at": now_iso(), "root_entries": None, "quota": None, "error": None}
        try:
            entries = rclone.lsjson(spec, dirs_only=True, timeout=60)
            res.update(ok=True, accessible=True, root_entries=len(entries))
            res["quota"] = rclone.about(spec)
        except rclone.RcloneError as exc:
            res.update(ok=False, accessible=False,
                       error={"code": exc.code, "message": str(exc), "hint": HINTS.get(exc.code, HINTS["unknown"]),
                              "detail": exc.detail, "can_reconnect": exc.code == "auth_expired"})
        res["latency_ms"] = int((time.monotonic() - t0) * 1000)
        with self._db() as c:
            c.execute("UPDATE cloud_accounts SET last_test_at=?, last_test_ok=?, last_test_error=? WHERE account_id=?",
                      (res["tested_at"], int(res["ok"]), None if res["ok"] else res["error"]["message"][:300], account_id))
        self.log("info" if res["ok"] else "warn", "test", f"connection test for account {account_id}: "
                 f"{'ok' if res['ok'] else res['error']['code']}")
        return res

    def finish_account(self, account_id):
        row = self.get_account_row(account_id)
        if row["state"] == "active":
            return self.account_view(row)
        sess = self._auth.get(account_id)
        if sess and sess.running:
            raise CloudError("The sign-in is not finished yet.", status=409, code="auth_pending")
        fresh = False
        if row.get("last_test_ok") == 1 and row.get("last_test_at"):
            from datetime import datetime, timezone
            try:
                age = (datetime.now(timezone.utc) - datetime.strptime(
                    row["last_test_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds()
                fresh = age <= TEST_VALID_S
            except ValueError:
                fresh = False
        if not fresh:
            raise CloudError("Run Test Connection successfully before finishing.", status=409, code="not_tested")
        with self._db() as c:
            first = c.execute("SELECT COUNT(*) FROM cloud_accounts WHERE state='active'").fetchone()[0] == 0
            c.execute("UPDATE cloud_accounts SET state='active', is_default=?, updated_at=? WHERE account_id=?",
                      (int(first), now_iso(), account_id))
        self._auth.pop(account_id, None)
        self.log("info", "account", f"account {account_id} registered")
        return self.account_view(self.get_account_row(account_id))

    def import_remote(self, body):
        self._need_rclone()
        name = valid_remote_name((body or {}).get("remote_name"))
        remotes = dict(rclone.remotes_long())
        if name not in remotes:
            raise CloudError("That remote is not in the rclone configuration.", status=404, code="remote_missing")
        with self._db() as c:
            if c.execute("SELECT 1 FROM cloud_accounts WHERE remote_name=?", (name,)).fetchone():
                raise CloudError("That remote is already registered.", status=409, code="duplicate_remote")
        display = clean_text((body or {}).get("display_name") or name, "Display name", max_len=80)
        with self._db() as c:
            aid = c.execute("INSERT INTO cloud_accounts (name, provider, remote_path, remote_name, managed, state) "
                            "VALUES (?,?,?,?,0,'active')", (display, remotes[name], f"{name}:", name)).lastrowid
        self.test_account(aid)
        self.log("info", "account", f"existing remote imported as account {aid}")
        return self.account_view(self.get_account_row(aid))

    def update_account(self, account_id, body):
        row = self.get_account_row(account_id)
        if not isinstance(body, dict):
            raise CloudError("Expected a JSON object.", code="invalid_input")
        if "display_name" in body:
            with self._db() as c:
                c.execute("UPDATE cloud_accounts SET name=?, updated_at=? WHERE account_id=?",
                          (clean_text(body["display_name"], "Display name"), now_iso(), account_id))
        if body.get("options") or body.get("secrets"):
            if not row.get("managed"):
                raise CloudError("This remote was not created by CLOUDPLAY X, so its settings are not edited here.",
                                 status=409, code="not_managed")
            cfg = self._need_writable_config()
            prov = self.provider_catalog().get(row["provider"])
            if prov is None:
                raise CloudError("That provider is not supported by the installed rclone.", code="unknown_provider")
            plain, secret = providers.validate_values(prov, body.get("options"), body.get("secrets"), partial=True)
            try:
                if plain:
                    rclone.run_checked(["config", "update", row["remote_name"],
                                        *[f"{k}={v}" for k, v in plain.items()]], timeout=60)
                if secret:
                    config_ini.set_keys(cfg, row["remote_name"], {k: rclone.obscure(v) for k, v in secret.items()})
            except rclone.RcloneError as exc:
                raise CloudError(str(exc), status=502, code=exc.code)
            self.log("info", "account", f"account {account_id} settings changed")
        return self.account_view(self.get_account_row(account_id))

    def rename_remote(self, account_id, new_name):
        row = self.get_account_row(account_id)
        new = valid_remote_name(new_name)
        if not row.get("managed"):
            raise CloudError("Only remotes created by CLOUDPLAY X can be renamed safely.", status=409,
                             code="not_managed")
        old = row["remote_name"]
        with self._db() as c:
            if c.execute("SELECT 1 FROM virtual_drives WHERE account_id=?", (account_id,)).fetchone():
                raise CloudError("Remove this account's drives first; their records mention the old name.",
                                 status=409, code="has_drives")
            if c.execute("SELECT 1 FROM cloud_transfers WHERE account_id=? AND status IN ('queued','running')",
                         (account_id,)).fetchone():
                raise CloudError("Wait for running transfers to finish before renaming.", status=409, code="busy")
            pref = old + ":"
            refs = c.execute(
                "SELECT (SELECT COUNT(*) FROM games WHERE cloud_path LIKE ?) + "
                "(SELECT COUNT(*) FROM ai_models WHERE model_path LIKE ?)", (pref + "%", pref + "%")).fetchone()[0]
            if refs:
                raise CloudError(f"{refs} game/model record(s) refer to '{old}'. Renaming would break them.",
                                 status=409, code="in_use")
        cfg = self._need_writable_config()
        self._check_name_free(new)
        config_ini.rename_section(cfg, old, new)
        with self._db() as c:
            c.execute("UPDATE cloud_accounts SET remote_name=?, remote_path=?, updated_at=? WHERE account_id=?",
                      (new, f"{new}:", now_iso(), account_id))
        self.log("info", "account", f"account {account_id} remote renamed")
        return self.account_view(self.get_account_row(account_id))

    def delete_account(self, account_id, confirm):
        if confirm != "yes":
            raise CloudError("Confirmation is required to disconnect an account.", code="confirm_required")
        row = self.get_account_row(account_id)
        with self._db() as c:
            drives = [dict(r) for r in c.execute("SELECT * FROM virtual_drives WHERE account_id=?", (account_id,))]
            used = c.execute("SELECT (SELECT COUNT(*) FROM games g JOIN virtual_drives d ON d.drive_id=g.virtual_drive_id "
                             "WHERE d.account_id=?) + (SELECT COUNT(*) FROM ai_models m JOIN virtual_drives d "
                             "ON d.drive_id=m.drive_id WHERE d.account_id=?)", (account_id, account_id)).fetchone()[0]
            running = c.execute("SELECT COUNT(*) FROM cloud_transfers WHERE account_id=? AND status IN "
                                "('queued','running')", (account_id,)).fetchone()[0]
        if any(d["status"] in ("mounted", "mounting", "reconnecting", "unmounting") or
               (d["managed"] and is_mounted(d["mount_path"])) for d in drives):
            raise CloudError("Unmount this account's drives before disconnecting it.", status=409, code="mounted")
        if used:
            raise CloudError(f"{used} game/model record(s) use this account's drives; remove them first.",
                             status=409, code="in_use")
        if running:
            raise CloudError("Cancel this account's running transfers first.", status=409, code="busy")
        removed = False
        if row.get("managed") and row.get("remote_name"):
            self._need_rclone()
            try:
                if row["remote_name"] in [n for n, _ in rclone.remotes_long()]:
                    rclone.delete_remote_config(row["remote_name"])
                    removed = True
            except rclone.RcloneError as exc:
                raise CloudError(str(exc), status=502, code=exc.code)
        with self._db() as c:
            c.execute("DELETE FROM virtual_drives WHERE account_id=? AND managed=1", (account_id,))
            c.execute("DELETE FROM cloud_accounts WHERE account_id=?", (account_id,))
        self._auth.pop(account_id, None)
        self.log("info", "account", f"account {account_id} disconnected (remote removed: {removed})")
        return {"ok": True, "removed_remote": removed,
                "note": "The account was removed from CLOUDPLAY X. Your files in the cloud were not touched."
                        + ("" if removed else " The rclone remote was not created by CLOUDPLAY X, so it was kept.")}

    # ------------------------------------------------------------------ drives
    def drive_view(self, d, table=None):
        from .mounts import mount_table
        table = mount_table() if table is None else table
        live = d["mount_path"] in table
        status = d["status"]
        if d["managed"] and status == "mounted" and not live:
            status = "stale"
        opts = dict(DEFAULT_OPTIONS)
        try:
            opts.update(json.loads(d.get("mount_options") or "{}"))
        except ValueError:
            pass
        rp = d["remote_path"] or ""
        with self._db() as c:
            a = c.execute("SELECT name, provider FROM cloud_accounts WHERE account_id=?", (d["account_id"],)).fetchone()
        return {"drive_id": d["drive_id"], "account_id": d["account_id"],
                "account_name": a["name"] if a else None, "provider": a["provider"] if a else None,
                "name": d["name"], "remote_path": rp, "remote_subpath": rp.split(":", 1)[1] if ":" in rp else "",
                "mount_path": redact(d["mount_path"]) if False else d["mount_path"],
                "managed": bool(d["managed"]), "status": status if d["managed"] else ("mounted" if live else "unmounted"),
                "mounted_live": live, "read_only": bool(opts["read_only"]), "pid": d.get("pid"),
                "started_at": d.get("started_at"), "last_status_at": d.get("last_status_at"),
                "last_error": d.get("last_error"), "options": opts}

    def list_drives(self):
        from .mounts import mount_table
        table = mount_table()
        with self._db() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM virtual_drives ORDER BY drive_id")]
        return [self.drive_view(r, table) for r in rows]

    def get_drive(self, drive_id):
        return self.drive_view(self.mounts.drive_row(drive_id))

    def _active_account(self, account_id):
        row = self.get_account_row(account_id)
        if row["state"] != "active":
            raise CloudError("Finish connecting this account first.", status=409, code="account_pending")
        return row

    def mount_check(self, body):
        acc = self._active_account((body or {}).get("account_id"))
        sub = norm_remote_path((body or {}).get("remote_subpath"))
        opts = normalize_options((body or {}).get("options"))
        path = (body or {}).get("mount_path") or self.default_mount_path(acc, sub)
        resolved, checks = self.mounts.preflight(acc, sub, path)
        return {"ok": resolved is not None and all(c["ok"] for c in checks), "checks": checks,
                "mount_path": resolved or path, "default_mount_path": self.default_mount_path(acc, sub),
                "defaults": opts}

    def default_mount_path(self, acc, sub=""):
        import os
        from .util import slug
        base = Path(os.path.expanduser("~")) / "CloudPlayX" / slug(acc["name"] + ("-" + sub if sub else ""))
        cand, i = base, 2
        used = set(self.mounts.managed_paths())
        while str(cand) in used or cand.exists() and any(cand.iterdir()):
            cand = Path(f"{base}-{i}")
            i += 1
        return str(cand)

    def mount(self, body):
        body = body or {}
        if body.get("drive_id") is not None:
            did = self.mounts.mount_existing(body["drive_id"])
        else:
            acc = self._active_account(body.get("account_id"))
            sub = norm_remote_path(body.get("remote_subpath"))
            did = self.mounts.mount_new(
                acc, name=body.get("name"), subpath=sub,
                mount_path=body.get("mount_path") or self.default_mount_path(acc, sub),
                options=body.get("options"))
        return self.get_drive(did)

    def update_drive(self, drive_id, body):
        d = self.mounts.managed_row(drive_id)
        body = body or {}
        live = is_mounted(d["mount_path"])
        sets, args = [], []
        if "name" in body:
            sets.append("name=?"); args.append(clean_text(body["name"], "Name"))
        restart = False
        if "options" in body:
            cur = json.loads(d.get("mount_options") or "{}")
            new = normalize_options(body["options"], cur)
            restart = live and any(new[k] != normalize_options({}, cur)[k] for k in DEFAULT_OPTIONS if k != "auto_mount")
            sets += ["mount_options=?", "auto_mount=?"]; args += [json.dumps(new), int(new["auto_mount"])]
        if sets:
            with self._db() as c:
                c.execute(f"UPDATE virtual_drives SET {', '.join(sets)} WHERE drive_id=?", (*args, drive_id))
        return {"drive": self.get_drive(drive_id), "restart_required": restart}

    def delete_drive(self, drive_id):
        d = self.mounts.managed_row(drive_id)
        if d["status"] in ("mounted", "mounting", "reconnecting") or is_mounted(d["mount_path"]):
            raise CloudError("Unmount the drive before removing its record.", status=409, code="mounted")
        with self._db() as c:
            if c.execute("SELECT 1 FROM games WHERE virtual_drive_id=? UNION SELECT 1 FROM ai_models WHERE drive_id=?",
                         (drive_id, drive_id)).fetchone():
                raise CloudError("Games or models use this drive.", status=409, code="in_use")
            c.execute("DELETE FROM virtual_drives WHERE drive_id=?", (drive_id,))
        return {"ok": True}

    def open_drive(self, drive_id):
        import os, shutil, subprocess
        d = self.mounts.managed_row(drive_id)
        if d["status"] != "mounted" or not is_mounted(d["mount_path"]):
            raise CloudError("The drive is not mounted.", status=409, code="not_mounted")
        if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            raise CloudError("There is no desktop session to open a file manager in. "
                             "Open the folder yourself: " + redact(d["mount_path"]), status=501, code="no_desktop")
        opener = shutil.which("xdg-open")
        if not opener:
            raise CloudError("xdg-open is not installed.", status=501, code="no_opener")
        subprocess.Popen([opener, d["mount_path"]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
        return {"ok": True}

    # --------------------------------------------------------------- browse
    def browse(self, account_id, path, q, deep):
        self._need_rclone()
        return browser.browse(self, self._active_account(account_id), path, q, deep)

    def make_folder(self, account_id, path, name):
        self._need_rclone()
        return browser.make_folder(self._active_account(account_id), path, name)

    def sync(self, account_id, items):
        self._need_rclone()
        return self.transfers.enqueue(self._active_account(account_id), items)

    # ---------------------------------------------------------- diagnostics
    def diagnostics(self):
        inst, ver = rclone.rclone_version()
        info = {"installed": inst, "version": ver or None, "config_file": None,
                "config_permissions_ok": True, "config_encrypted": False}
        problems = []
        if inst:
            try:
                p = rclone.config_path()
                if p is None:
                    raise rclone.RcloneError("no config file yet", code="unknown")
                info.update(config_file=redact(str(p)), config_permissions_ok=config_ini.permissions_ok(p),
                            config_encrypted=config_ini.is_encrypted(p))
                if not info["config_permissions_ok"]:
                    problems.append({"severity": "warn", "message": "The rclone config file is readable by other users."})
                if info["config_encrypted"]:
                    problems.append({"severity": "warn", "message": "The rclone config is password-protected; "
                                     "CLOUDPLAY X cannot add or edit accounts."})
            except rclone.RcloneError:
                pass
        else:
            problems.append({"severity": "error", "message": "rclone is not installed."})
        fs = fuse_status()
        if not fs["ok"]:
            problems.append({"severity": "warn", "message": fs["message"]})
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", AUTH_PORT)); free = True
        except OSError:
            free = False
        finally:
            s.close()
        with self._db() as c:
            bad = c.execute("SELECT name, last_error FROM virtual_drives WHERE managed=1 AND status IN ('error','stale')").fetchall()
        for b in bad:
            problems.append({"severity": "error", "message": f"Drive '{b['name']}': {b['last_error'] or 'needs attention'}"})
        return {"rclone": info, "fuse": fs, "auth_port": {"port": AUTH_PORT, "free": free},
                "supervisor": self.mounts.status_info(), "problems": problems, "events": self.events()}

    # -------------------------------------------------------------- lifecycle
    def start(self):
        """Idempotent; quick.  Auto-mounts run in the background."""
        try:
            self.mounts.recover()
            self.transfers.resume()
            self._cleanup_pending()
        except Exception as exc:             # noqa: BLE001
            self.log("error", "startup", f"startup recovery failed: {type(exc).__name__}")
        threading.Thread(target=self.mounts.auto_mount_all, name="cloud-automount", daemon=True).start()

    def _cleanup_pending(self):
        from datetime import datetime, timezone
        with self._db() as c:
            rows = [dict(r) for r in c.execute("SELECT * FROM cloud_accounts WHERE state='pending'")]
        for r in rows:
            try:
                age = (datetime.now(timezone.utc) - datetime.strptime(
                    r["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).total_seconds()
            except (ValueError, TypeError):
                age = PENDING_MAX_AGE_S + 1
            if age > PENDING_MAX_AGE_S or r["account_id"] not in self._auth:
                self._drop_pending(r["account_id"])

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        for s in list(self._auth.values()):
            if s.running:
                s.cancel()
        self.mounts.shutdown(unmount=self.settings()["unmount_on_exit"])
