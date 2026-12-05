"""Shared helpers for the Phase 5.1 test modules (temp DBs/dirs only)."""
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from src.db import database as db
from src.core import storage_manager as sm


def make_env(tmp_path):
    dbp = str(tmp_path / "t.db")
    cache = tmp_path / "cache"
    db.init_schema(dbp)
    return dbp, cache, sm.StorageManager(dbp, cache_dir=str(cache))


def add_model(dbp, name="m", path="gdrive_main:/AI/models/m.gguf", size=1000,
              drive_id=None):
    with db.get_connection(dbp) as c:
        cur = c.execute(
            "INSERT INTO ai_models (name, format, size_bytes, model_path, "
            "drive_id, local_status) VALUES (?, 'GGUF', ?, ?, ?, 'Not Cached')",
            (name, size, path, drive_id))
        c.commit()
        return int(cur.lastrowid)


def add_block(dbp, asset_type, asset_id, local_path, cached_at, length=10,
              path=None):
    """Insert a cache block + location directly (simulates any history)."""
    table = sm._ASSET_TABLES[asset_type]
    idc = sm._ID_COLUMNS[asset_type]
    with db.get_connection(dbp) as c:
        cur = c.execute(
            "INSERT INTO cache_blocks (asset_type, game_id, asset_id, path, "
            "offset, length, cached_at) VALUES (?, 0, ?, ?, 0, ?, ?)",
            (asset_type, asset_id, path or f"{asset_type}/{asset_id}/f",
             length, cached_at))
        bid = int(cur.lastrowid)
        c.execute(
            "INSERT INTO cache_locations (block_id, asset_type, asset_id, "
            "display_path, local_path) VALUES (?,?,?,?,?)",
            (bid, asset_type, asset_id, "d", str(local_path)))
        c.execute(f"UPDATE {table} SET local_status='Cached' WHERE {idc}=?",
                  (asset_id,))
        c.commit()
    return bid


def rows(dbp, sql, args=()):
    with db.get_connection(dbp) as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


class Api:
    """Tiny client for an in-process server bound to port 0."""

    def __init__(self, server):
        self.base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(self, method, path, payload=None, token=None, timeout=5):
        data = None if payload is None else json.dumps(payload).encode()
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()


def start_api(dbp, monkeypatch, cache):
    from src.api import server as api_server
    monkeypatch.setenv("CLOUDPLAY_CACHE", str(cache))
    monkeypatch.delenv("CLOUDPLAY_API_KEY", raising=False)
    server, _ = api_server.make_server(db_path=dbp, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def stub_download(payload=b"x" * 100):
    def _d(self, source, dest, max_bytes=None):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(payload)
    return _d
