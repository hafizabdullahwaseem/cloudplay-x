"""Phase 5.3 API tests against REAL rclone 1.5x+ with a LOCAL WebDAV server.

Nothing here talks to Google/OneDrive/Dropbox/Box or any real cloud: the
provider used is ``webdav`` served by ``rclone serve webdav`` on 127.0.0.1.
Skipped (never reported as passed) when rclone is not installed.
"""
import json
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request

import pytest

from tests.helpers import Api, make_env, rows, start_api

pytestmark = pytest.mark.skipif(shutil.which("rclone") is None, reason="rclone not installed")

PASSWORD = "Pw-Plain-9137-UNIQUE"


def _free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"; (home / ".config" / "rclone").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RCLONE_CONFIG", str(home / ".config" / "rclone" / "rclone.conf"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    data = tmp_path / "dav"; (data / "Docs").mkdir(parents=True); (data / "Games").mkdir()
    (data / "Docs" / "readme.txt").write_text("hello")
    (data / "Games" / "save.bin").write_bytes(b"\x01" * 50000)
    port = _free_port()
    dav = subprocess.Popen(["rclone", "serve", "webdav", str(data), "--addr", f"127.0.0.1:{port}",
                            "--user", "alice", "--pass", PASSWORD, "--dir-cache-time", "1ms"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close(); break
        except OSError:
            time.sleep(0.1)
    dbp, cache, _ = make_env(tmp_path)
    server = start_api(dbp, monkeypatch, cache)
    api = Api(server)
    yield type("E", (), {"api": api, "dbp": dbp, "port": port, "data": data, "home": home, "cache": cache,
                         "conf": home / ".config" / "rclone" / "rclone.conf", "tmp": tmp_path,
                         "server": server})
    server.shutdown(); server.server_close()
    dav.terminate(); dav.wait(5)


def J(resp):
    status, text = resp
    return status, (json.loads(text) if text else None)


def create(env, name="dav1", password=PASSWORD, display="Local DAV"):
    return J(env.api.call("POST", "/api/cloud/accounts", {
        "provider": "webdav", "remote_name": name, "display_name": display,
        "options": {"url": f"http://127.0.0.1:{env.port}", "vendor": "other", "user": "alice"},
        "secrets": {"pass": password}}))


def connect(env, **kw):
    s, r = create(env, **kw)
    assert s == 201, r
    aid = r["account"]["account_id"]
    s, t = J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": aid}))
    assert s == 200 and t["ok"], t
    s, f = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/finish", {}))
    assert s == 200 and f["account"]["state"] == "active", f
    return aid


def wait_transfer(env, tid, want=("succeeded", "failed", "cancelled"), timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        _, d = J(env.api.call("GET", f"/api/cloud/transfers/{tid}"))
        if d["transfer"]["status"] in want:
            return d["transfer"]
        time.sleep(0.2)
    raise AssertionError("transfer did not finish")


# ------------------------------------------------------ provider discovery
def test_provider_discovery_reports_installed_rclone_only(env):
    s, d = J(env.api.call("GET", "/api/cloud/providers"))
    assert s == 200 and d["rclone"]["installed"]
    ids = {p["id"] for p in d["providers"]}
    assert {"drive", "onedrive", "dropbox", "box", "webdav", "sftp"} <= ids
    assert not ids & {"local", "s3", "crypt", "alias", "memory"}
    for p in d["providers"]:
        assert p["auth"] in ("browser", "credentials") and p["tested_with_real_provider"] is False
        names = {f["name"] for f in p["fields"]}
        assert not names & {"token", "client_secret", "client_id", "ssh", "key_pem"}
    wd = next(p for p in d["providers"] if p["id"] == "webdav")
    assert any(f["name"] == "pass" and f["type"] == "password" for f in wd["fields"])


# -------------------------------------------------- remote creation + secrets
def test_credentials_account_full_wizard_flow(env):
    s, r = create(env)
    assert s == 201 and r["account"]["state"] == "pending" and r["auth"] == {"required": False}
    aid = r["account"]["account_id"]
    # not active, not listed until tested + finished
    assert J(env.api.call("GET", "/api/cloud/accounts"))[1]["accounts"] == []
    s, e = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/finish", {}))
    assert s == 409 and e["code"] == "not_tested"
    s, t = J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": aid}))
    assert t["ok"] and t["accessible"] and t["root_entries"] == 2 and t["provider"] == "webdav"
    assert t["remote_name"] == "dav1" and t["latency_ms"] >= 0
    s, f = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/finish", {}))
    assert s == 200 and f["account"]["state"] == "active" and f["account"]["is_default"]
    accs = J(env.api.call("GET", "/api/cloud/accounts"))[1]["accounts"]
    assert [a["remote_name"] for a in accs] == ["dav1"] and accs[0]["last_test_ok"] is True
    overview = J(env.api.call("GET", "/api/cloud"))[1]
    assert overview["accounts"][0]["remote_name"] == "dav1" and "transfers" in overview


def test_password_never_stored_logged_or_returned(env):
    s, r = create(env)
    assert PASSWORD not in json.dumps(r)
    conf = env.conf.read_text()
    assert PASSWORD not in conf and "pass = " in conf                  # obscured, not plaintext
    assert oct(env.conf.stat().st_mode & 0o777) == "0o600"
    for path in ("/api/cloud", "/api/cloud/accounts", "/api/cloud/remotes", "/api/cloud/diagnostics",
                 "/api/logs", "/api/health"):
        assert PASSWORD not in env.api.call("GET", path)[1]
    dump = subprocess.run(["sqlite3", env.dbp, ".dump"], capture_output=True, text=True).stdout \
        if shutil.which("sqlite3") else str(rows(env.dbp, "select * from cloud_events"))
    assert PASSWORD not in dump
    assert not rows(env.dbp, "SELECT * FROM cloud_events WHERE message LIKE ?", (f"%{PASSWORD}%",))


def test_duplicate_and_invalid_remote_names_prevented(env):
    assert create(env)[0] == 201
    s, e = create(env)
    assert s == 409 and e["code"] == "duplicate_remote"
    s, e = create(env, name="DAV1")                                    # case-insensitive
    assert s == 409
    for bad in ("bad name", "-x", "a:b", ""):
        s, e = create(env, name=bad)
        assert s == 400 and e["code"] == "invalid_remote_name"
    assert len(rows(env.dbp, "SELECT * FROM cloud_accounts")) == 1


def test_invalid_account_input_rejected(env):
    post = lambda b: J(env.api.call("POST", "/api/cloud/accounts", b))
    assert post({"provider": "nope", "remote_name": "x1", "display_name": "d"})[0] == 400
    assert post({"provider": "webdav", "remote_name": "x1", "display_name": "d", "options": {}})[1]["code"] == "missing_field"
    assert post({"provider": "webdav", "remote_name": "x1", "display_name": "d",
                 "options": {"url": "http://h", "token": "x"}})[0] == 400
    assert post({"provider": "webdav", "remote_name": "x1", "display_name": "d",
                 "options": {"url": "http://h", "ssh": "rm -rf /"}})[0] == 400
    assert post({"provider": "webdav", "remote_name": "x1", "display_name": "\x00",
                 "options": {"url": "http://h"}})[0] == 400
    assert post({"provider": "drive", "remote_name": "x1", "display_name": "d",
                 "secrets": {"pass": "x"}})[0] == 400
    assert rows(env.dbp, "SELECT * FROM cloud_accounts") == []


def test_authentication_failure_is_reported_honestly_and_cannot_finish(env):
    s, r = create(env, password="wrong-password")
    aid = r["account"]["account_id"]
    s, t = J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": aid}))
    assert s == 200 and t["ok"] is False and t["accessible"] is False
    assert t["error"]["code"] == "auth_failed" and t["error"]["hint"]
    assert "wrong-password" not in json.dumps(t)
    s, e = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/finish", {}))
    assert s == 409 and e["code"] == "not_tested"
    assert rows(env.dbp, "SELECT last_test_ok FROM cloud_accounts")[0]["last_test_ok"] == 0


def test_connection_failure_unreachable_server(env):
    s, r = J(env.api.call("POST", "/api/cloud/accounts", {
        "provider": "webdav", "remote_name": "dead", "display_name": "Dead",
        "options": {"url": f"http://127.0.0.1:{_free_port()}", "vendor": "other"}}))
    t = J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": r["account"]["account_id"]}))[1]
    assert t["ok"] is False and t["error"]["code"] in ("network", "unknown", "timeout")


def test_test_unknown_account_is_404(env):
    assert J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": 999}))[0] == 404
    assert J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": "1"}))[0] == 400


# ------------------------------------------------ pending cleanup / OAuth
def test_cancelling_pending_account_removes_half_created_remote(env):
    s, r = create(env)
    aid = r["account"]["account_id"]
    assert "[dav1]" in env.conf.read_text()
    s, d = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/auth/cancel", {}))
    assert s == 200 and d["account"] is None
    assert "[dav1]" not in env.conf.read_text()
    assert rows(env.dbp, "SELECT * FROM cloud_accounts") == []


def test_oauth_browser_session_starts_waits_and_cancels_cleanly(env):
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 53682))
    except OSError:
        pytest.skip("rclone's OAuth port 53682 is busy on this machine")
    sock.close()
    s, r = J(env.api.call("POST", "/api/cloud/accounts", {
        "provider": "drive", "remote_name": "gd1", "display_name": "My Google", "options": {"scope": "drive.readonly"}}))
    assert s == 202 and r["auth"]["required"] and r["account"]["state"] == "pending"
    aid = r["account"]["account_id"]
    for _ in range(40):
        a = J(env.api.call("GET", f"/api/cloud/accounts/{aid}/auth"))[1]
        if a["state"] == "waiting_for_browser":
            break
        time.sleep(0.25)
    assert a["state"] == "waiting_for_browser" and a["auth_url"].startswith("http://127.0.0.1:53682/auth?state=")
    # a second sign-in at the same time is refused, and an unauthorised finish is impossible
    s, e = J(env.api.call("POST", "/api/cloud/accounts", {
        "provider": "dropbox", "remote_name": "db1", "display_name": "D"}))
    assert s == 409 and e["code"] == "auth_in_progress"
    assert J(env.api.call("POST", f"/api/cloud/accounts/{aid}/finish", {}))[1]["code"] == "auth_pending"
    s, d = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/auth/cancel", {}))
    assert s == 200 and d["account"] is None
    time.sleep(0.5)
    assert "gd1" not in (env.conf.read_text() if env.conf.exists() else "")
    s2 = socket.socket(); s2.bind(("127.0.0.1", 53682)); s2.close()   # port released: child was stopped
    assert not any("state=" in e["message"] for e in J(env.api.call("GET", "/api/cloud/diagnostics"))[1]["events"])


# ------------------------------------------------------ remote manager
def test_list_import_rename_edit_and_remove_remote(env):
    aid = connect(env)
    d = J(env.api.call("GET", "/api/cloud/remotes"))[1]
    assert d["remotes"] == [{"remote_name": "dav1", "type": "webdav", "registered": True, "account_id": aid,
                             "managed": True, "config_status": "configured"}]
    assert PASSWORD not in json.dumps(d)
    # rename (managed, no drives)
    s, r = J(env.api.call("POST", f"/api/cloud/remotes/{aid}/rename", {"new_remote_name": "davx"}))
    assert s == 200 and r["account"]["remote_name"] == "davx"
    assert "[davx]" in env.conf.read_text() and "[dav1]" not in env.conf.read_text()
    assert J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": aid}))[1]["ok"]
    assert J(env.api.call("POST", f"/api/cloud/remotes/{aid}/rename", {"new_remote_name": "davx"}))[0] == 409
    # edit display name + options + password change
    s, r = J(env.api.call("PUT", f"/api/cloud/accounts/{aid}", {"display_name": "Renamed", "options": {"user": "alice"},
                                                                 "secrets": {"pass": "new-password-1"}}))
    assert s == 200 and r["account"]["name"] == "Renamed"
    assert J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": aid}))[1]["ok"] is False  # server still wants the old one
    J(env.api.call("PUT", f"/api/cloud/accounts/{aid}", {"secrets": {"pass": PASSWORD}}))
    assert J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": aid}))[1]["ok"] is True
    # unregistered existing remote can be imported
    subprocess.run(["rclone", "config", "create", "legacy", "webdav", f"url=http://127.0.0.1:{env.port}",
                    "vendor=other", "user=alice"], check=True, capture_output=True)
    d = J(env.api.call("GET", "/api/cloud/remotes"))[1]
    assert {r["remote_name"]: r["registered"] for r in d["remotes"]} == {"davx": True, "legacy": False}
    s, r = J(env.api.call("POST", "/api/cloud/remotes/import", {"remote_name": "legacy", "display_name": "Old"}))
    assert s == 201 and r["account"]["managed"] is False and r["account"]["last_test_ok"] is False
    assert J(env.api.call("POST", "/api/cloud/remotes/import", {"remote_name": "legacy"}))[0] == 409
    assert J(env.api.call("POST", "/api/cloud/remotes/import", {"remote_name": "ghost"}))[0] == 404
    lid = r["account"]["account_id"]
    # unmanaged remotes: no config edits, no rename, removal keeps rclone's config
    assert J(env.api.call("PUT", f"/api/cloud/accounts/{lid}", {"options": {"user": "x"}}))[0] == 409
    assert J(env.api.call("POST", f"/api/cloud/remotes/{lid}/rename", {"new_remote_name": "zzz"}))[0] == 409
    s, d = J(env.api.call("DELETE", f"/api/cloud/accounts/{lid}?confirm=yes"))
    assert s == 200 and d["removed_remote"] is False and "[legacy]" in env.conf.read_text()


def test_remove_account_never_touches_cloud_data(env):
    aid = connect(env)
    before = sorted(p.name for p in env.data.rglob("*"))
    assert J(env.api.call("DELETE", f"/api/cloud/accounts/{aid}"))[1]["code"] == "confirm_required"
    s, d = J(env.api.call("DELETE", f"/api/cloud/accounts/{aid}?confirm=yes"))
    assert s == 200 and d["removed_remote"] and "not touched" in d["note"]
    assert "[dav1]" not in env.conf.read_text()
    assert sorted(p.name for p in env.data.rglob("*")) == before and (env.data / "Docs" / "readme.txt").read_text() == "hello"
    assert J(env.api.call("GET", "/api/cloud/accounts"))[1]["accounts"] == []
    assert J(env.api.call("DELETE", f"/api/cloud/accounts/{aid}?confirm=yes"))[0] == 404


# --------------------------------------------------------- browser
def test_browse_search_and_create_folder(env):
    aid = connect(env)
    b = J(env.api.call("GET", f"/api/cloud/browse?account_id={aid}&path="))[1]
    assert [(e["name"], e["is_dir"]) for e in b["entries"]] == [("Docs", True), ("Games", True)]
    assert b["breadcrumbs"] == [{"name": "Root", "path": ""}] and b["parent"] is None
    b = J(env.api.call("GET", f"/api/cloud/browse?account_id={aid}&path=Games"))[1]
    e = b["entries"][0]
    assert e["name"] == "save.bin" and e["size"] == 50000 and e["cloud_original"] and not e["cached"]
    assert not e["pinned"] and e["mounted_path"] is None and b["parent"] == ""
    assert [x["path"] for x in J(env.api.call("GET", f"/api/cloud/browse?account_id={aid}&path=&q=READ&deep=1"))[1]["entries"]] \
        == ["Docs/readme.txt"]
    assert J(env.api.call("GET", f"/api/cloud/browse?account_id={aid}&path=../etc"))[0] == 400
    assert J(env.api.call("GET", f"/api/cloud/browse?account_id={aid}&path=Nope"))[0] in (404, 502)
    assert J(env.api.call("GET", "/api/cloud/browse?account_id=999"))[0] == 404
    s, f = J(env.api.call("POST", "/api/cloud/folder", {"account_id": aid, "path": "Docs", "name": "Sub"}))
    assert s == 201 and f["path"] == "Docs/Sub" and (env.data / "Docs" / "Sub").is_dir()
    assert J(env.api.call("POST", "/api/cloud/folder", {"account_id": aid, "path": "Docs", "name": "Sub"}))[0] == 409
    for bad in ("a/b", "..", "", "x\ny"):
        assert J(env.api.call("POST", "/api/cloud/folder", {"account_id": aid, "path": "", "name": bad}))[0] == 400


def test_browser_requires_active_account(env):
    pend = create(env)[1]["account"]["account_id"]
    assert J(env.api.call("GET", f"/api/cloud/browse?account_id={pend}"))[0] == 409


# --------------------------------------------------------- transfers
def test_copy_to_cache_tracks_progress_history_and_marks_cached(env):
    aid = connect(env)
    s, d = J(env.api.call("POST", "/api/cloud/sync", {"account_id": aid, "items": [
        {"path": "Games/save.bin", "is_dir": False}, {"path": "Docs", "is_dir": True}]}))
    assert s == 202 and [t["status"] for t in d["transfers"]] == ["queued", "queued"]
    f = wait_transfer(env, d["transfers"][0]["transfer_id"])
    assert f["status"] == "succeeded" and f["bytes_done"] == f["bytes_total"] == 50000
    assert f["progress_known"] and f["percent"] == 100.0
    dr = wait_transfer(env, d["transfers"][1]["transfer_id"])
    assert dr["status"] == "succeeded" and dr["progress_known"] is False and dr["percent"] is None   # honest indeterminate
    assert (env.cache / "cloud" / "dav1" / "Games" / "save.bin").read_bytes() == b"\x01" * 50000
    assert (env.cache / "cloud" / "dav1" / "Docs" / "readme.txt").read_text() == "hello"
    assert not (env.cache / ".staging" / f"cloud-{f['transfer_id']}").exists()
    b = J(env.api.call("GET", f"/api/cloud/browse?account_id={aid}&path=Games"))[1]["entries"][0]
    assert b["cached"] is True and b["cloud_original"] is True
    t = J(env.api.call("GET", "/api/cloud/transfers"))[1]
    assert {x["transfer_id"] for x in t["transfers"]} >= {f["transfer_id"], dr["transfer_id"]} and t["active"] == 0
    assert (env.data / "Games" / "save.bin").read_bytes() == b"\x01" * 50000        # original untouched


def test_failed_transfer_reports_error_and_retry_creates_new_row(env):
    aid = connect(env)
    d = J(env.api.call("POST", "/api/cloud/sync", {"account_id": aid, "items": [{"path": "Games/missing.bin", "is_dir": False}]}))[1]
    tid = d["transfers"][0]["transfer_id"]
    t = wait_transfer(env, tid)
    assert t["status"] == "failed" and t["error"]
    assert not list((env.cache).rglob("missing.bin"))
    (env.data / "Games" / "missing.bin").write_bytes(b"later")
    s, r = J(env.api.call("POST", f"/api/cloud/transfers/{tid}/retry", {}))
    assert s == 202 and r["transfer"]["retry_of"] == tid and r["transfer"]["attempts"] == 2
    t2 = wait_transfer(env, r["transfer"]["transfer_id"])
    assert t2["status"] == "succeeded", t2["error"]
    assert J(env.api.call("POST", f"/api/cloud/transfers/{r['transfer']['transfer_id']}/retry", {}))[0] == 409


def test_cancel_queued_and_running_transfer(env, monkeypatch):
    aid = connect(env)
    big = env.data / "big.bin"
    big.write_bytes(b"\x02" * 30_000_000)
    # throttle the child so there is time to cancel
    from src.core.cloud import transfers as tmod
    orig = tmod.subprocess.Popen
    monkeypatch.setattr(tmod.subprocess, "Popen",
                        lambda args, **kw: orig(args[:-3] + ["--bwlimit", "200k"] + args[-3:] if "copyto" in args else args, **kw))
    items = [{"path": "big.bin", "is_dir": False}]
    t1 = J(env.api.call("POST", "/api/cloud/sync", {"account_id": aid, "items": items}))[1]["transfers"][0]
    t2 = J(env.api.call("POST", "/api/cloud/sync", {"account_id": aid, "items": [{"path": "Games/save.bin", "is_dir": False}]}))[1]["transfers"][0]
    wait_transfer(env, t1["transfer_id"], want=("running",))
    c2 = J(env.api.call("POST", f"/api/cloud/transfers/{t2['transfer_id']}/cancel", {}))[1]["transfer"]
    assert c2["status"] == "cancelled"
    c1 = J(env.api.call("POST", f"/api/cloud/transfers/{t1['transfer_id']}/cancel", {}))
    assert c1[0] == 200
    w = wait_transfer(env, t1["transfer_id"])
    assert w["status"] == "cancelled", w["error"]
    assert not (env.cache / "cloud" / "dav1" / "big.bin").exists()
    assert J(env.api.call("POST", f"/api/cloud/transfers/{t1['transfer_id']}/cancel", {}))[0] == 409
    assert J(env.api.call("POST", "/api/cloud/transfers/9999/cancel", {}))[0] == 404


def test_sync_validation(env):
    aid = connect(env)
    post = lambda b: J(env.api.call("POST", "/api/cloud/sync", b))[0]
    assert post({"account_id": aid, "items": []}) == 400
    assert post({"account_id": aid, "items": [{"path": "", "is_dir": True}]}) == 400
    assert post({"account_id": aid, "items": [{"path": "../x", "is_dir": False}]}) == 400
    assert post({"account_id": aid, "items": "x"}) == 400
    assert post({"account_id": aid, "items": [{"path": "a", "is_dir": False}] * 201}) == 400


def test_sync_refuses_to_write_through_symlinked_cache_dir(env):
    aid = connect(env)
    outside = env.tmp / "outside"; outside.mkdir()
    (env.cache / "cloud" / "dav1").mkdir(parents=True)
    (env.cache / "cloud" / "dav1" / "Games").symlink_to(outside)
    tid = J(env.api.call("POST", "/api/cloud/sync", {"account_id": aid, "items": [{"path": "Games/save.bin", "is_dir": False}]}))[1]["transfers"][0]["transfer_id"]
    t = wait_transfer(env, tid)
    assert t["status"] == "failed" and "symbolic link" in t["error"]
    assert list(outside.iterdir()) == []


def test_interrupted_transfer_is_failed_after_restart(env):
    aid = connect(env)
    from src.core.cloud import CloudManager
    from src.db import database as db
    with db.get_connection(env.dbp) as c:
        c.execute("INSERT INTO cloud_transfers (account_id, remote_path, dest_rel, status, created_at) "
                  "VALUES (?, 'x', 'cloud/dav1/x', 'running', '2026-01-01T00:00:00Z')", (aid,))
        c.commit()
    CloudManager(env.dbp, env.cache).transfers.resume()
    r = rows(env.dbp, "SELECT status, error FROM cloud_transfers")[0]
    assert r["status"] == "failed" and "Interrupted" in r["error"]


# --------------------------------------------------------- diagnostics
def test_diagnostics_and_settings(env):
    d = J(env.api.call("GET", "/api/cloud/diagnostics"))[1]
    assert d["rclone"]["installed"] and d["rclone"]["config_permissions_ok"] and d["rclone"]["config_encrypted"] is False
    assert {"fuse", "auth_port", "supervisor", "problems", "events"} <= set(d)
    assert J(env.api.call("GET", "/api/cloud/settings"))[1]["settings"] == {"unmount_on_exit": True}
    assert J(env.api.call("PUT", "/api/cloud/settings", {"unmount_on_exit": False}))[1]["settings"]["unmount_on_exit"] is False
    assert J(env.api.call("PUT", "/api/cloud/settings", {"unmount_on_exit": "no"}))[0] == 400
    assert J(env.api.call("PUT", "/api/cloud/settings", {"evil": 1}))[0] == 400


def test_encrypted_rclone_config_is_refused(env):
    env.conf.write_text("RCLONE_ENCRYPT_V0:abcdefgh\n")
    s, e = create(env)
    assert s == 409 and e["code"] == "config_encrypted"
    assert env.conf.read_text() == "RCLONE_ENCRYPT_V0:abcdefgh\n"


def test_loose_config_permissions_flagged(env):
    connect(env)
    env.conf.chmod(0o644)
    d = J(env.api.call("GET", "/api/cloud/diagnostics"))[1]
    assert d["rclone"]["config_permissions_ok"] is False and d["problems"]


# ------------------------------------------------------ API security
def test_writes_require_api_key_reads_do_not(env, monkeypatch):
    monkeypatch.setenv("CLOUDPLAY_API_KEY", "k-123")
    assert env.api.call("GET", "/api/cloud/accounts")[0] == 200
    for m, p, b in [("POST", "/api/cloud/accounts", {}), ("POST", "/api/cloud/accounts/test", {"account_id": 1}),
                    ("PUT", "/api/cloud/accounts/1", {}), ("DELETE", "/api/cloud/accounts/1?confirm=yes", None),
                    ("POST", "/api/cloud/mount", {}), ("POST", "/api/cloud/unmount", {}),
                    ("POST", "/api/cloud/sync", {}), ("POST", "/api/cloud/folder", {}),
                    ("POST", "/api/cloud/localdirs", {}), ("PUT", "/api/cloud/settings", {}),
                    ("POST", "/api/cloud/transfers/1/cancel", {}), ("DELETE", "/api/cloud/drives/1", None)]:
        assert env.api.call(m, p, b)[0] == 401, (m, p)
        assert env.api.call(m, p, b, token="wrong")[0] == 401
    assert env.api.call("PUT", "/api/cloud/settings", {"unmount_on_exit": True}, token="k-123")[0] == 200


def _raw(env, method, path, headers, body=None):
    req = urllib.request.Request(env.api.base + path, method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def test_cross_origin_and_bad_host_blocked_for_put_and_delete(env):
    h = {"Content-Type": "application/json", "Origin": "http://evil.example"}
    assert _raw(env, "POST", "/api/cloud/accounts/test", h, {"account_id": 1}) == 403
    assert _raw(env, "PUT", "/api/cloud/settings", h, {"unmount_on_exit": False}) == 403
    assert _raw(env, "DELETE", "/api/cloud/accounts/1?confirm=yes", h) == 403
    assert J(env.api.call("GET", "/api/cloud/settings"))[1]["settings"]["unmount_on_exit"] is True
    assert _raw(env, "GET", "/api/cloud/accounts", {"Host": "evil.example"}) == 403


def test_protocol_errors_have_correct_status_codes(env):
    assert J(env.api.call("GET", "/api/cloud/nothing"))[0] == 404
    assert J(env.api.call("POST", "/api/cloud/providers", {}))[0] == 405
    assert J(env.api.call("DELETE", "/api/cloud/providers"))[0] == 405
    assert env.api.call("PATCH", "/api/cloud/accounts", {})[0] in (404, 405, 501)
    req = urllib.request.Request(env.api.base + "/api/cloud/accounts", data=b"{not json", method="POST",
                                 headers={"Content-Type": "application/json", "Origin": env.api.base})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 400
    assert J(env.api.call("GET", "/api/cloud/browse?account_id=abc"))[0] == 400
    body = env.api.call("POST", "/api/cloud/accounts/test", {"account_id": 424242})[1]
    assert "Traceback" not in body and "File \"" not in body


def test_no_command_execution_surface(env):
    for p in ("/api/cloud/exec", "/api/cloud/run", "/api/cloud/rclone", "/api/cloud/command"):
        assert env.api.call("POST", p, {"cmd": "id"})[0] == 404
    s, e = create(env, display="x; touch /tmp/pwned")                  # metacharacters are just text, never executed
    assert s == 201 and not (env.tmp / "pwned").exists()


def test_local_folder_picker_is_confined_to_safe_roots(env):
    home = str(env.home)
    d = J(env.api.call("GET", f"/api/cloud/localdirs?path={home}"))[1]
    assert d["path"] == home and any(r["path"] == home for r in d["roots"])
    assert J(env.api.call("GET", "/api/cloud/localdirs?path=/etc"))[0] == 400
    assert J(env.api.call("GET", f"/api/cloud/localdirs?path={home}/../..%2Fetc"))[0] == 400
    s, d = J(env.api.call("POST", "/api/cloud/localdirs", {"parent": home, "name": "CloudPlayX"}))
    assert s == 201 and (env.home / "CloudPlayX").is_dir()
    assert J(env.api.call("POST", "/api/cloud/localdirs", {"parent": home, "name": "CloudPlayX"}))[0] == 409
    assert J(env.api.call("POST", "/api/cloud/localdirs", {"parent": "/etc", "name": "x"}))[0] == 400
    assert J(env.api.call("POST", "/api/cloud/localdirs", {"parent": home, "name": "../x"}))[0] == 400
    (env.home / "real").mkdir(); (env.home / "lnk").symlink_to(env.home / "real")
    dirs = {x["name"]: x for x in J(env.api.call("GET", f"/api/cloud/localdirs?path={home}"))[1]["dirs"]}
    assert dirs["real"]["selectable"] and not dirs["lnk"]["selectable"]


# ------------------------------------------- expired sign-in -> Reconnect
def _drive_remote_with_stale_token(env):
    subprocess.run(["rclone", "config", "create", "gdold", "drive", "--non-interactive"], capture_output=True)
    env.conf.write_text(env.conf.read_text().split("[gdold]")[0] if "[gdold]" in env.conf.read_text() else env.conf.read_text())
    with open(env.conf, "a") as fh:
        fh.write('[gdold]\ntype = drive\ntoken = {"access_token":"x","token_type":"Bearer","refresh_token":"y",'
                 '"expiry":"2020-01-01T00:00:00Z"}\n')
    env.conf.chmod(0o600)


def test_error_classification_is_friendly_and_never_tells_user_to_use_a_terminal():
    from src.core import rclone
    raw = ('Failed to create file system for "gd:": couldn\'t find root directory ID: Get "https://x": couldn\'t fetch '
           'token - maybe it has expired? - refresh with "rclone config reconnect gd:": oauth2: "invalid_grant" '
           '"Token has been expired or revoked."')
    assert rclone.classify(raw) == "auth_expired"
    msg = rclone.friendly("auth_expired", raw)
    assert "rclone config" not in msg and "oauth2" not in msg and "Reconnect" in msg
    assert "refresh with" not in rclone.friendly("unknown", raw)
    # an offline machine is a network problem, not an expired sign-in
    assert rclone.classify('couldn\'t fetch token: Post "https://oauth2": dial tcp: lookup x: no such host') == "network"
    assert rclone.classify("401 Unauthorized") == "auth_failed"


def test_expired_oauth_account_offers_reconnect_and_reconnect_session_starts_and_cancels(env):
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", 53682))
    except OSError:
        pytest.skip("rclone's OAuth port 53682 is busy")
    sock.close()
    _drive_remote_with_stale_token(env)
    s, r = J(env.api.call("POST", "/api/cloud/remotes/import", {"remote_name": "gdold", "display_name": "Old Google"}, timeout=90))
    assert s == 201 and r["account"]["managed"] is False
    aid = r["account"]["account_id"]
    t = J(env.api.call("POST", "/api/cloud/accounts/test", {"account_id": aid}, timeout=90))[1]
    if t["ok"] or t["error"]["code"] != "auth_expired":
        pytest.skip("this machine's network did not produce an expired-token failure")
    assert t["error"]["can_reconnect"] is True and "rclone config" not in t["error"]["message"]
    acc = J(env.api.call("GET", "/api/cloud/accounts"))[1]["accounts"][0]
    assert acc["needs_reconnect"] is True
    s, d = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/reconnect", {}))
    assert s == 202 and d["auth"]["required"]
    for _ in range(60):
        a = J(env.api.call("GET", f"/api/cloud/accounts/{aid}/auth"))[1]
        if a["state"] == "waiting_for_browser":
            break
        time.sleep(0.25)
    assert a["state"] == "waiting_for_browser" and a["auth_url"].startswith("http://127.0.0.1:53682/auth?state=")
    assert J(env.api.call("POST", f"/api/cloud/accounts/{aid}/reconnect", {}))[1]["code"] == "auth_in_progress"
    s, d = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/auth/cancel", {}))
    assert s == 200 and d["account"]["account_id"] == aid                       # active account is kept
    time.sleep(0.5)
    s2 = socket.socket(); s2.bind(("127.0.0.1", 53682)); s2.close()           # helper stopped, port free


def test_reconnect_refused_for_credential_providers(env):
    aid = connect(env)
    s, e = J(env.api.call("POST", f"/api/cloud/accounts/{aid}/reconnect", {}))
    assert s == 409 and e["code"] == "not_oauth"
    assert J(env.api.call("POST", "/api/cloud/accounts/999/reconnect", {}))[0] == 404
