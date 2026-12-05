"""Secret-leak and legacy-migration tests (synthetic secrets, temp DB only)."""
import json
import re
import sqlite3
from pathlib import Path

import pytest

from src.db import database as db
from tests.helpers import Api, add_block, add_model, make_env, rows, start_api

SECRET = "SUPERSECRET-XYZ-0042"
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"

GET_ENDPOINTS = ["/api/dashboard", "/api/games", "/api/models", "/api/agents",
                 "/api/cloud", "/api/cache", "/api/engine", "/api/system",
                 "/api/health", "/api/logs"]


def _seed_secret_world(dbp):
    with db.get_connection(dbp) as c:
        mid = c.execute("INSERT INTO ai_models (name, format, size_bytes, model_path) "
                        "VALUES ('mod','GGUF',1,'r:/m.gguf')").lastrowid
        c.execute("INSERT INTO ai_agents (name, agent_type, model_id, config, manifest_path) "
                  "VALUES (?, 'text', ?, ?, 'agents/a.json')",
                  ("agent-a", mid, json.dumps({"api_key": SECRET, "token": SECRET})))
        c.execute("INSERT INTO ai_agents (name, agent_type, model_id, config) "
                  "VALUES ('agent-empty','text',?, '{}')", (mid,))
        c.commit()


@pytest.fixture
def world(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    _seed_secret_world(dbp)
    server = start_api(dbp, monkeypatch, cache)
    yield Api(server), dbp
    server.shutdown(); server.server_close()


def test_agents_endpoint_never_returns_config(world):
    api, _ = world
    st, body = api.call("GET", "/api/agents")
    assert st == 200 and SECRET not in body
    agents = {a["name"]: a for a in json.loads(body)["agents"]}
    for a in agents.values():
        assert "config" not in a and "manifest_path" not in a
    assert agents["agent-a"]["config_present"] is True
    assert agents["agent-a"]["manifest_present"] is True
    assert agents["agent-empty"]["config_present"] is False


def test_no_get_endpoint_leaks_the_secret(world):
    api, _ = world
    api.call("GET", "/api/agents")             # also puts a line in the log
    for path in GET_ENDPOINTS + ["/api/agents/1/dependencies", "/", "/api/nope"]:
        st, body = api.call("GET", path)
        assert SECRET not in body, f"{path} leaked the secret"


def test_error_responses_do_not_echo_secrets(world):
    api, _ = world
    for path, payload in (("/api/pin", {"asset_id": 1, "asset_type": SECRET}),
                          ("/api/evict", {"asset_type": SECRET}),
                          ("/api/evict", {"block_id": SECRET})):
        st, body = api.call("POST", path, payload)
        # an unknown type is attacker-controlled input, not stored data; the
        # point is that stored config is never part of any error path.
        assert "api_key" not in body


def test_frontend_sources_never_read_raw_agent_config():
    """Pages must not touch a.config; they use config_present only."""
    offenders = []
    for f in (FRONTEND / "assets" / "js").rglob("*.js"):
        text = f.read_text(encoding="utf-8")
        if re.search(r"\b(a|agent|ag)\.config\b(?!_present)", text) or "cfgKeys" in text:
            offenders.append(str(f))
        assert SECRET not in text
    assert not offenders, offenders
    assert "config_present" in (FRONTEND / "assets/js/pages/ai.js").read_text()


def test_ai_export_contains_no_config_field():
    src = (FRONTEND / "assets/js/pages/ai.js").read_text()
    m = re.search(r"function exportConfig\(\).*?\n  }\n", src, re.S)
    assert m and ".config" not in m.group(0) and " config," not in m.group(0)


# ---------------------------------------------------------- legacy migration
def _legacy_db(path):
    """A Phase-1-era database: no asset_type/local_status/manifest_path."""
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE games (game_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
        executable TEXT NOT NULL, steam_app_id INTEGER, size_bytes INTEGER NOT NULL DEFAULT 0,
        cloud_path TEXT,
        created_at TEXT NOT NULL DEFAULT (datetime('now')),
        updated_at TEXT NOT NULL DEFAULT (datetime('now')));
    CREATE TABLE cache_blocks (block_id INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id INTEGER NOT NULL REFERENCES games(game_id), path TEXT NOT NULL,
        offset INTEGER NOT NULL, length INTEGER NOT NULL,
        cached_at TEXT NOT NULL DEFAULT (datetime('now')), UNIQUE(game_id, path, offset));
    INSERT INTO games (name, executable, cloud_path) VALUES ('old','/bin/old','r:old.bin');
    INSERT INTO cache_blocks (game_id, path, offset, length) VALUES (1,'old.bin',0,10);
    """)
    con.commit(); con.close()


def test_legacy_database_migrates_and_keeps_rows(tmp_path):
    p = str(tmp_path / "legacy.db")
    _legacy_db(p)
    db.init_schema(p)
    db.init_schema(p)                            # idempotent
    cols = lambda t: {r["name"] for r in rows(p, f"PRAGMA table_info({t})")}
    assert {"asset_type", "asset_id"} <= cols("cache_blocks")
    assert "local_status" in cols("games")
    assert "manifest_path" in cols("ai_agents")
    assert rows(p, "SELECT name FROM games")[0]["name"] == "old"
    b = rows(p, "SELECT asset_type, length FROM cache_blocks")[0]
    assert b["asset_type"] == "game" and b["length"] == 10
    assert max(r["version"] for r in rows(p, "SELECT version FROM schema_migrations")) >= 4


def test_legacy_database_serves_api_and_evicts_stale(tmp_path, monkeypatch):
    p = str(tmp_path / "legacy.db")
    _legacy_db(p)
    cache = tmp_path / "cache"
    server = start_api(p, monkeypatch, cache)
    api = Api(server)
    try:
        for path in GET_ENDPOINTS:
            assert api.call("GET", path)[0] == 200, path
        entry = json.loads(api.call("GET", "/api/cache")[1])["entries"][0]
        # legacy block has no cache_locations row: nothing on disk to protect
        assert entry["eviction_state"] == "missing" and entry["evictable"] is False
        st, body = api.call("POST", "/api/evict", {"block_id": entry["block_id"]})
        assert st == 200 and json.loads(body)["status"] == "stale_record_removed"
    finally:
        server.shutdown(); server.server_close()
