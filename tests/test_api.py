"""REST API integration tests (Phase 4).

Starts `src.api.server` in a background thread against a scratch
database, then exercises the JSON endpoints over real HTTP.  No network
is used: the whole suite runs against ephemeral files.

Run with:  python3 tests/test_api.py
"""

import json
import os
import sys
import tempfile
import threading
from unittest import mock
import urllib.error
import urllib.request

# Project root (tests/../../) must be importable for `src.api`.
sys.path.insert(0, os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..")))

import src.api.server as api_server  # noqa: E402
from src.db import database as db  # noqa: E402

# Storage layer under test: we intercept downloads so the pin/evict
# endpoints are verified without touching rclone or cloud files.
import src.core.storage_manager as storage_manager_mod  # noqa: E402

TMP = tempfile.mkdtemp(prefix="cloudplay_api_test_")
DB_PATH = os.path.join(TMP, "api.db")
os.environ["CLOUDPLAY_DB"] = DB_PATH

GAME_NAME = "probe-game"
MODEL_NAME = "probe-gguf.gguf"
AGENT_NAME = "probe-agent"
SKILL_NAME = "probe-skill"


def _seed_database():
    """Create the catalogue rows the API endpoints read."""
    with db.get_connection(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO cloud_accounts (name, provider, remote_path, "
            "is_default) VALUES ('Main', 'generic', 'gdrive_main:/', 1)"
        )
        account_id = int(conn.execute(
            "SELECT last_insert_rowid()").fetchone()[0])
        conn.execute(
            "INSERT INTO virtual_drives (account_id, name, mount_path, "
            "remote_path, size_bytes) VALUES (?, 'Probe', '/mnt/probe', "
            "? , 0)", (account_id, "gdrive_main:/probe"))
        conn.execute(
            "INSERT INTO games (name, executable, size_bytes, cloud_path, "
            "virtual_drive_id) VALUES (?, '/bin/probe', 1024, "
            "':pool/probe.iso', 1)", (GAME_NAME,))
        conn.execute(
            "INSERT INTO ai_models (name, format, size_bytes, checksum, "
            "model_path, drive_id, local_status) VALUES (?, 'GGUF', 2048, "
            "'abc' * 8, 'models/probe.gguf', 1, 'Not Cached')", (MODEL_NAME,)
        )
        conn.execute(
            "INSERT INTO ai_agents (name, agent_type, model_id, config, "
            "manifest_path) VALUES (?, 'text', 1, '{}', "
            "'agents/probe/manifest.json')", (AGENT_NAME,)
        )
        conn.execute(
            "INSERT INTO skills (name, agent_id, skill_directory, version, "
            "checksum) VALUES (?, 1, '/skills/probe', '1.0.0', 'sha-dummy')",
            (SKILL_NAME,)
        )
        conn.commit()


def _start_server(host="127.0.0.1", port=0, api_key=None):
    """Initialize the scratch DB, start the HTTP server on a free port."""
    db.init_schema(DB_PATH)
    with db.get_connection(DB_PATH) as conn:
        _seed_database()
    if api_key is not None:
        os.environ["CLOUDPLAY_API_KEY"] = api_key
    server, _storage = api_server.make_server(db_path=DB_PATH,
                                              host=host, port=port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _get(path, timeout=5):
    url = f"http://127.0.0.1:{server.server_address[1]}{path}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _post(path, payload, timeout=5, token=None):
    url = f"http://127.0.0.1:{server.server_address[1]}{path}"
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = token
    req = urllib.request.Request(url, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _mock_rclone_copyto(source, dest, max_bytes=None):
    """Simulate a successful rclone copyto without any network access."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"mock asset data\n")


def test_dashboard_endpoint():
    """GET /api/dashboard returns 200 with valid JSON and the expected keys."""
    global server
    server, thread = _start_server(port=0)
    try:
        status, body = _get("/api/dashboard")
        assert status == 200, f"expected 200, got {status}: {body}"
        data = json.loads(body)  # must be valid JSON
        assert "cache" in data
        assert "storage" in data
        cache, storage = data["cache"], data["storage"]
        assert isinstance(cache["used_bytes"], int)
        assert isinstance(cache["blocks"], int)
        assert isinstance(storage["games"], int)
        assert storage["games"] == 1
        assert storage["models"] == 1
        assert storage["agents"] == 1
        assert storage["skills"] == 1
        print("test_dashboard_endpoint ... OK")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_catalogue_endpoints():
    """GET /api/games, /api/models, /api/agents return 200 + JSON rows."""
    global server
    server, thread = _start_server(port=0)
    try:
        for path, key in [("/api/games", "games"),
                          ("/api/models", "models"),
                          ("/api/agents", "agents")]:
            status, body = _get(path)
            assert status == 200, f"{path}: {status} {body}"
            data = json.loads(body)
            assert key in data, f"{path} missing key {key!r}"
            assert len(data[key]) >= 1, f"{path} empty"
        # The model row carries its local_status.
        _, body = _get("/api/models")
        models = json.loads(body)["models"]
        assert any(m["name"] == MODEL_NAME and
                   m["local_status"] == "Not Cached"
                   for m in models)
        # The agent + skill rows are grouped under the same endpoint.
        _, body = _get("/api/agents")
        agents = json.loads(body)["agents"]
        skills = json.loads(body)["skills"]
        assert any(a["name"] == AGENT_NAME for a in agents)
        assert any(s["name"] == SKILL_NAME for s in skills)
        print("test_catalogue_endpoints ... OK")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_pin_and_evict_endpoints():
    """POST /api/pin registers a block; POST /api/evict removes it."""
    global server
    server, thread = _start_server(port=0)
    try:
        # Pin the agent through the API.
        with mock.patch.object(
            storage_manager_mod.StorageManager, "_download",
            side_effect=_mock_rclone_copyto,
        ):
            status, body = _post("/api/pin",
                                 {"asset_id": 1, "asset_type": "ai_agent"})
            assert status == 200, f"/api/pin agent: {status} {body}"
            data = json.loads(body)
            assert data["ok"] is True
            assert "block_id" in data
            # A model pin is accepted the same way.
            status, body = _post("/api/pin",
                                 {"asset_id": 1, "asset_type": "ai_model"})
            assert status == 200, f"/api/pin model: {status} {body}"
            assert json.loads(body)["ok"] is True

            # Evict the agent block.
            status, body = _post("/api/evict",
                                 {"asset_type": "ai_agent"})
            assert status == 200, f"/api/evict: {status} {body}"
            assert json.loads(body)["evicted"] == 1
            print("test_pin_and_evict_endpoints ... OK")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_bad_requests():
    """Malformed payloads earn 4xx responses, unknown routes 404."""
    global server
    server, thread = _start_server(port=0)
    try:
        status, body = _post("/api/pin", {"asset_id": "nope"})
        assert status == 400, f"expected 400, got {status}: {body}"
        status, body = _get("/api/nonexistent")
        assert status == 404, f"expected 404, got {status}: {body}"
        print("test_bad_requests ... OK")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_auth_required_for_pin_evict():
    """POST /api/pin and /api/evict require a valid Bearer token."""
    global server
    key = "test-secret-key-123"
    server, thread = _start_server(port=0, api_key=key)
    try:
        # No token -> 401.
        status, body = _post("/api/pin", {"asset_id": 1, "asset_type": "ai_agent"})
        assert status == 401, (
            f"expected 401 without token, got {status}: {body}"
        )

        # Wrong token -> 401.
        status, body = _post(
            "/api/pin", {"asset_id": 1, "asset_type": "ai_agent"},
            token="Bearer wrong-token",
        )
        assert status == 401, (
            f"expected 401 with bad token, got {status}: {body}"
        )

        # Correct token -> 200.  The download is mocked so this test
        # never needs rclone or a real cloud remote.
        with mock.patch.object(
            storage_manager_mod.StorageManager, "_download",
            side_effect=_mock_rclone_copyto,
        ):
            status, body = _post(
                "/api/pin", {"asset_id": 1, "asset_type": "ai_agent"},
                token=f"Bearer {key}",
            )
        assert status == 200, (
            f"expected 200 with good token, got {status}: {body}"
        )

        # Evict also requires auth.
        status, body = _post("/api/evict", {"asset_type": "ai_agent"})
        assert status == 401, f"expected 401, got {status}: {body}"
        status, body = _post(
            "/api/evict", {"asset_type": "ai_agent"},
            token=f"Bearer {key}",
        )
        assert status == 200, f"expected 200, got {status}: {body}"

        print("test_auth_required_for_pin_evict ... OK")
    finally:
        os.environ.pop("CLOUDPLAY_API_KEY", None)   # do not leak into later tests
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ----------------------------------------------------------------------
# Phase 5 additions: UI endpoints, migration, security, static files
# ----------------------------------------------------------------------
import http.client  # noqa: E402
import sqlite3  # noqa: E402


def _stop(srv, thr):
    srv.shutdown()
    srv.server_close()
    thr.join(timeout=5)


def _raw(method, path, headers=None, body=None):
    """Low-level request so tests can control Host/Origin headers."""
    conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1],
                                      timeout=5)
    try:
        conn.putrequest(method, path, skip_host=True)
        hdrs = {"Host": f"127.0.0.1:{server.server_address[1]}"}
        hdrs.update(headers or {})
        for k, v in hdrs.items():
            conn.putheader(k, v)
        if body is not None:
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        resp = conn.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read().decode()
    finally:
        conn.close()


def test_ui_endpoints_and_secret_redaction():
    """New read-only endpoints return real data and never leak secrets."""
    global server
    server, thread = _start_server(port=0)
    try:
        with db.get_connection(DB_PATH) as conn:
            conn.execute("UPDATE cloud_accounts SET credentials = ?",
                         ('{"token": "SUPERSECRET-123"}',))
            conn.commit()
        bodies = {}
        for path in ("/api/dashboard", "/api/cloud", "/api/cache",
                     "/api/engine", "/api/system", "/api/health", "/api/logs"):
            status, body = _get(path)
            assert status == 200, f"{path}: {status} {body}"
            bodies[path] = json.loads(body)
            assert "SUPERSECRET" not in body, f"{path} leaked a credential"
        assert bodies["/api/cloud"]["accounts"], "seeded account missing"
        assert "credentials" not in bodies["/api/cloud"]["accounts"][0]
        d = bodies["/api/cloud"]["drives"][0]
        assert d["mounted_live"] is False, "fake mount must not report live"
        assert bodies["/api/dashboard"]["uptime_seconds"] >= 0
        assert bodies["/api/dashboard"]["cache_hit_rate"] is None
        assert bodies["/api/engine"]["prediction"]["avg_accuracy"] is None
        assert "prefetch_queue" in bodies["/api/engine"]["not_integrated"]
        assert bodies["/api/cache"]["history"] is None
        assert bodies["/api/system"]["read_latency"] is None
        h = bodies["/api/health"]
        assert h["sqlite"]["ok"] is True and h["sqlite"]["schema_version"] >= 3
        assert any("not mounted" in p["message"]
                   for p in h["problems"]["cloud"]), h["problems"]
        print("test_ui_endpoints_and_secret_redaction ... OK")
    finally:
        _stop(server, thread)


def test_legacy_database_is_migrated():
    """A pre-AI database (games table only) must serve /api/games."""
    global server
    legacy = os.path.join(TMP, "legacy.db")
    conn = sqlite3.connect(legacy)
    conn.executescript(
        "CREATE TABLE games (game_id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "name TEXT NOT NULL, executable TEXT NOT NULL, steam_app_id INTEGER, "
        "size_bytes INTEGER NOT NULL DEFAULT 0, cloud_path TEXT, "
        "created_at TEXT, updated_at TEXT);"
        "CREATE TABLE cache_blocks (block_id INTEGER PRIMARY KEY "
        "AUTOINCREMENT, game_id INTEGER NOT NULL, path TEXT NOT NULL, "
        "offset INTEGER NOT NULL DEFAULT 0, length INTEGER NOT NULL, "
        "cached_at TEXT);"
        "INSERT INTO games (name, executable, cloud_path) VALUES "
        "('Old Game', '/x', 'r:/x');")
    conn.commit()
    conn.close()
    srv, _storage = api_server.make_server(db_path=legacy, port=0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    server = srv
    try:
        for path in ("/api/games", "/api/models", "/api/agents",
                     "/api/dashboard", "/api/cache"):
            status, body = _get(path)
            assert status == 200, f"legacy {path}: {status} {body}"
        games = json.loads(_get("/api/games")[1])["games"]
        assert games[0]["name"] == "Old Game", "legacy row must survive"
        assert games[0]["local_status"] == "Not Cached"
        print("test_legacy_database_is_migrated ... OK")
    finally:
        _stop(srv, thread)


def test_failures_are_json_not_dropped_connections():
    """An unexpected exception becomes a JSON 500, not a reset socket."""
    global server
    server, thread = _start_server(port=0)
    try:
        with mock.patch.object(api_server.queries, "cloud",
                               side_effect=RuntimeError("boom /root/x")):
            status, body = _get("/api/cloud")
        assert status == 500, (status, body)
        assert json.loads(body)["error"] == "internal error"
        with mock.patch.object(api_server.queries, "engine",
                               side_effect=sqlite3.OperationalError("locked")):
            status, body = _get("/api/engine")
        assert status == 503, (status, body)
        assert _get("/api/dashboard")[0] == 200, "server must keep serving"
        print("test_failures_are_json_not_dropped_connections ... OK")
    finally:
        _stop(server, thread)


def test_local_only_policy_and_static_files():
    """Host/Origin policy, no CORS, safe static serving with strict CSP."""
    global server
    front = os.path.join(TMP, "front")
    os.makedirs(os.path.join(front, "assets"), exist_ok=True)
    with open(os.path.join(front, "index.html"), "w") as fh:
        fh.write("<!doctype html><title>t</title>")
    with open(os.path.join(front, "assets", "app.js"), "w") as fh:
        fh.write("console.log(1)")
    # An allowed-suffix file OUTSIDE the frontend root: must stay unreachable.
    with open(os.path.join(TMP, "secret.json"), "w") as fh:
        fh.write("nope")
    server, thread = _start_server(port=0)
    try:
        with mock.patch.object(api_server, "FRONTEND_DIR",
                               api_server.Path(front)):
            status, hdrs, body = _raw("GET", "/")
            assert status == 200 and "<title>t</title>" in body
            assert "script-src 'self'" in hdrs["Content-Security-Policy"]
            assert hdrs["X-Content-Type-Options"] == "nosniff"
            status, hdrs, _ = _raw("GET", "/assets/app.js")
            assert status == 200 and "javascript" in hdrs["Content-Type"]
            for evil in ("/assets/../../secret.json", "/assets/../../../etc/passwd",
                         "/assets/missing.js", "/assets/app.py"):
                assert _raw("GET", evil)[0] == 404, evil
        # DNS-rebinding style Host header is refused.
        assert _raw("GET", "/api/dashboard",
                    {"Host": "evil.example.com"})[0] == 403
        # Cross-site write is refused; same-origin write is accepted.
        port = server.server_address[1]
        payload = b'{"asset_type": "game"}'
        assert _raw("POST", "/api/evict",
                    {"Origin": "http://evil.example.com"}, payload)[0] == 403
        assert _raw("POST", "/api/evict",
                    {"Origin": f"http://127.0.0.1:{port}"}, payload)[0] == 200
        # No CORS: preflight refused and no Access-Control headers sent.
        status, hdrs, _ = _raw("OPTIONS", "/api/pin")
        assert status == 405
        assert not any(k.lower().startswith("access-control") for k in hdrs)
        status, hdrs, _ = _raw("GET", "/api/dashboard")
        assert not any(k.lower().startswith("access-control") for k in hdrs)
        print("test_local_only_policy_and_static_files ... OK")
    finally:
        _stop(server, thread)


def test_add_game_and_model_validation():
    """POST /api/games and /api/models validate input and persist rows."""
    global server
    server, thread = _start_server(port=0)
    try:
        s, b = _post("/api/games", {"name": "New G", "cloud_path": "r:/g"})
        assert s == 201 and json.loads(b)["game_id"] > 0, (s, b)
        for bad in ({}, {"name": "", "cloud_path": "x"},
                    {"name": "a", "cloud_path": "x", "steam_app_id": "7"},
                    {"name": 5, "cloud_path": "x"}):
            assert _post("/api/games", bad)[0] == 400, bad
        s, b = _post("/api/models", {"name": "m.gguf", "format": "GGUF",
                                     "size_bytes": 10,
                                     "checksum": "a" * 64})
        assert s == 201 and json.loads(b)["model_id"] > 0, (s, b)
        models = json.loads(_get("/api/models")[1])["models"]
        assert any(m["name"] == "m.gguf" and m["local_status"] == "Not Cached"
                   for m in models)
        for bad in ({"name": "m", "format": "EXE", "size_bytes": 1},
                    {"name": "m", "format": "GGUF", "size_bytes": -1},
                    {"name": "m", "format": "GGUF", "size_bytes": 1,
                     "checksum": "zz"}, {"format": "GGUF"}):
            assert _post("/api/models", bad)[0] == 400, bad
        print("test_add_game_and_model_validation ... OK")
    finally:
        _stop(server, thread)


if __name__ == "__main__":
    try:
        test_dashboard_endpoint()
        test_catalogue_endpoints()
        test_pin_and_evict_endpoints()
        test_bad_requests()
        test_auth_required_for_pin_evict()
        test_ui_endpoints_and_secret_redaction()
        test_legacy_database_is_migrated()
        test_failures_are_json_not_dropped_connections()
        test_local_only_policy_and_static_files()
        test_add_game_and_model_validation()
        print("\nALL API TESTS PASSED")
    except AssertionError as exc:
        print(f"TEST FAILED: {exc}")
        sys.exit(1)
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(DB_PATH + suffix)
            except OSError:
                pass
        try:
            os.rmdir(TMP)
        except OSError:
            pass
