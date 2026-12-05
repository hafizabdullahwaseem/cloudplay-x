"""Phase 5.2: true LRU, locks, physical accounting, SHA-256, DB backup.

Temp DBs/dirs only; rclone is mocked where a pin is needed.
"""
import glob
import hashlib
import os
import sqlite3
from pathlib import Path
from unittest import mock

import pytest

from src.core import cache_audit as ca
from src.core import storage_manager as sm
from src.db import database as dbm
from tests.helpers import add_block, add_model, make_env, rows, stub_download

M, G = "ai_model", "game"


def _file(cache, aid, name, data, t=M):
    f = cache / t / str(aid) / name
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)
    return f


def _mk(dbp, cache, n, stamps, data=b"d" * 10):
    ids, bids = [], []
    for i in range(n):
        a = add_model(dbp, f"m{i}")
        f = _file(cache, a, f"f{i}.bin", data)
        bids.append(add_block(dbp, M, a, f, stamps[i], length=len(data)))
        ids.append(a)
    return ids, bids


def _pin(m, mid, size=100, data=None):
    with mock.patch.object(sm.StorageManager, "_remote_size",
                           lambda self, s: {"size": size, "is_dir": False, "error": None}), \
         mock.patch.object(sm.StorageManager, "_download",
                           stub_download(data if data is not None else b"x" * size)):
        return m.pin_to_cache(mid, M)


# ------------------------------------------------------------------- LRU
def test_lru_orders_by_access_not_by_insertion(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    _, (b1, b2, b3) = _mk(dbp, cache, 3, ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"])
    assert m.touch_block(b1)                       # oldest block used most recently
    r = m.evict_lru_detailed(M)
    assert r["evicted"]["block_id"] == b2          # b2 is now least recently used
    assert m.evict_lru_detailed(M)["evicted"]["block_id"] == b3
    assert m.evict_lru_detailed(M)["evicted"]["block_id"] == b1


def test_lru_is_deterministic_on_ties(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    _, bids = _mk(dbp, cache, 3, ["2026-01-01T00:00:00Z"] * 3)
    order = [m.evict_lru_detailed(M)["evicted"]["block_id"] for _ in range(3)]
    assert order == sorted(bids)


def test_lru_filters_by_asset_type(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    _, (bm,) = _mk(dbp, cache, 1, ["2026-01-01T00:00:00Z"])
    assert m.evict_lru_detailed("skill")["evicted"] is None
    assert rows(dbp, "SELECT 1 FROM cache_blocks WHERE block_id=?", (bm,))


def test_locked_block_is_skipped_by_lru_and_refused_by_exact_evict(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    ids, (b1, b2) = _mk(dbp, cache, 2, ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"])
    assert m.set_block_lock(b1, True)
    assert m.evict_lru_detailed(M)["evicted"]["block_id"] == b2
    assert m.evict_lru_detailed(M)["evicted"] is None       # only the locked one is left
    r = m.evict_block(b1)
    assert r["status"] == "locked"
    assert rows(dbp, "SELECT 1 FROM cache_blocks WHERE block_id=?", (b1,))
    m.set_block_lock(b1, False)
    assert m.evict_block(b1)["status"] == "evicted"


def test_pin_records_access_time(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a = add_model(dbp, "x")
    bid = _pin(m, a)
    r = rows(dbp, "SELECT last_accessed_at, access_count FROM cache_blocks WHERE block_id=?", (bid,))[0]
    assert r["last_accessed_at"] and r["access_count"] == 1
    _pin(m, a)                                               # re-pin = another use
    assert rows(dbp, "SELECT access_count c FROM cache_blocks")[0]["c"] == 2


# ------------------------------------------------------- physical accounting
def test_physical_report_separates_all_categories(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    ids, (b1, b2) = _mk(dbp, cache, 2, ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"], data=b"a" * 10)
    m.set_block_lock(b2, True)
    _file(cache, 99, "orphan.bin", b"o" * 7)
    _file(cache, ids[0], "f0.bin.tmp", b"t" * 3)
    _file(cache, ids[0], "f0.bin.abc123.partial", b"p" * 2)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"s" * 1000)
    (cache / "link.bin").symlink_to(outside)
    rep = m.physical_report()
    assert rep["registered_bytes"] == 20
    assert rep["physical_bytes"] == 20 + 7 + 3 + 2          # symlink target NOT counted
    assert rep["orphan_bytes"] == 7 and rep["temporary_bytes"] == 5
    assert rep["protected_bytes"] == 10
    assert rep["symlinks_ignored"] == 1
    assert [o["path"] for o in rep["orphans"]] == [os.path.join("ai_model", "99", "orphan.bin")]
    assert rep["available_disk_bytes"] > 0
    assert (cache / "ai_model/99/orphan.bin").exists(), "orphans are never deleted silently"


def test_report_flags_missing_and_resized_files(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    ids, (b1, b2) = _mk(dbp, cache, 2, ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"])
    (cache / M / str(ids[0]) / "f0.bin").unlink()
    (cache / M / str(ids[1]) / "f1.bin").write_bytes(b"longer than ten bytes")
    rep = m.physical_report()
    assert rep["missing_block_ids"] == [b1]
    assert rep["size_mismatches"][0]["block_id"] == b2


def test_budget_uses_physical_usage_not_only_registered(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    a = add_model(dbp, "x")
    monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "150")
    _file(cache, 777, "unregistered.bin", b"u" * 100)        # not in the DB
    assert m.cache_stats()[0] == 0                           # the DB sees nothing...
    with pytest.raises(sm.CacheBudgetError):                 # ...the budget still does
        _pin(m, a, size=100)
    assert not list(cache.glob("ai_model/%d/*" % a))         # nothing was downloaded
    assert m.capacity_snapshot()["used_bytes"] == 100


# ----------------------------------------------------------------- SHA-256
def test_verify_states_baseline_tamper_and_missing(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a = add_model(dbp, "x")
    bid = _pin(m, a, size=64, data=b"hello" * 12 + b"1234")
    r = m.verify_block(bid)
    assert r["state"] == "Verified" and r["source"] == "baseline"
    f = next(cache.glob("ai_model/*/*.gguf")) if list(cache.glob("ai_model/*/*.gguf")) else next(p for p in cache.rglob("*") if p.is_file())
    data = f.read_bytes()
    f.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))          # same size, one bit flipped
    r = m.verify_block(bid)
    assert r["state"] == "Failed" and "differs" in r["reason"]
    f.write_bytes(data[:10])                                  # truncated
    assert "size mismatch" in m.verify_block(bid)["reason"]
    f.unlink()
    assert m.verify_block(bid)["state"] == "Failed"
    assert rows(dbp, "SELECT verify_state s FROM cache_blocks")[0]["s"] == "Failed"


def test_catalogue_checksum_is_authoritative(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    good = b"G" * 50
    a = add_model(dbp, "x")
    rows(dbp, "SELECT 1")
    with sqlite3.connect(dbp) as c:
        c.execute("UPDATE ai_models SET checksum=? WHERE model_id=?", (hashlib.sha256(good).hexdigest(), a))
    bid = _pin(m, a, size=50, data=good)
    r = m.verify_block(bid)
    assert (r["state"], r["source"]) == ("Verified", "catalogue")
    integ = m.verify_integrity(a, M)
    assert integ["state"] == "Verified" and integ["integrity_ok"] is True
    with sqlite3.connect(dbp) as c:                           # catalogue now says something else
        c.execute("UPDATE ai_models SET checksum=? WHERE model_id=?", ("0" * 64, a))
    assert m.verify_block(bid)["state"] == "Failed"
    assert m.verify_integrity(a, M)["integrity_ok"] is False


def test_pin_discards_download_that_contradicts_catalogue_checksum(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a = add_model(dbp, "x")
    with sqlite3.connect(dbp) as c:
        c.execute("UPDATE ai_models SET checksum=? WHERE model_id=?", ("f" * 64, a))
    with pytest.raises(sm.CacheError, match="SHA-256"):
        _pin(m, a, size=30)
    assert not [p for p in cache.rglob("*") if p.is_file()]
    assert not rows(dbp, "SELECT 1 FROM cache_blocks")
    assert rows(dbp, "SELECT local_status s FROM ai_models")[0]["s"] == "Not Cached"


def test_unavailable_when_nothing_to_compare(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a = add_model(dbp, "x")
    f = _file(cache, a, "f.bin", b"abc")
    bid = add_block(dbp, M, a, f, "2026-01-01T00:00:00Z", length=3)   # legacy row: no baseline
    r = m.verify_block(bid)
    assert r["state"] == "Unavailable" and r["sha256"] == hashlib.sha256(b"abc").hexdigest()
    assert m.verify_integrity(a, M)["integrity_ok"] is False          # not claimed as verified


def test_verify_refuses_symlink_and_never_reads_outside(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a = add_model(dbp, "x")
    outside = tmp_path / "o.bin"
    outside.write_bytes(b"zzz")
    link = cache / M / str(a) / "l.bin"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    bid = add_block(dbp, M, a, link, "2026-01-01T00:00:00Z", length=3)
    r = m.verify_block(bid)
    assert r["state"] == "Failed" and r["sha256"] is None


def test_sha256_file_streams_in_chunks(tmp_path):
    p = tmp_path / "big.bin"
    p.write_bytes(os.urandom(3 * 1024 * 1024 + 5))
    assert ca.sha256_file(p, chunk=4096) == hashlib.sha256(p.read_bytes()).hexdigest()


def test_verify_integrity_not_cached_and_unknown(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a = add_model(dbp, "x")
    assert m.verify_integrity(a, M)["state"] == "NotCached"
    assert m.verify_integrity(12345, M)["integrity_ok"] is False


# ------------------------------------------------------------ DB backup
def test_backup_made_before_migrating_an_existing_database(tmp_path):
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE games (game_id INTEGER PRIMARY KEY, name TEXT);"
                    "INSERT INTO games VALUES (1,'keepme');")
    c.commit(); c.close()
    dbm.init_schema(str(p))
    bk = glob.glob(str(p) + ".bak-v0-*")
    assert len(bk) == 1 and oct(os.stat(bk[0]).st_mode & 0o777) == "0o600"
    assert sqlite3.connect(bk[0]).execute("SELECT name FROM games").fetchone()[0] == "keepme"
    assert "last_accessed_at" not in [r[1] for r in sqlite3.connect(bk[0]).execute("PRAGMA table_info(cache_blocks)")] \
        if "cache_blocks" in [r[0] for r in sqlite3.connect(bk[0]).execute("select name from sqlite_master")] else True
    dbm.init_schema(str(p))                                  # already current -> no new backup
    assert len(glob.glob(str(p) + ".bak-*")) == 1


def test_no_backup_for_fresh_database_and_old_backups_pruned(tmp_path):
    p = tmp_path / "fresh.db"
    dbm.init_schema(str(p))
    assert not glob.glob(str(p) + ".bak-*")
    for i in range(6):                                       # force repeated pending migrations
        with sqlite3.connect(p) as c:
            c.execute("DELETE FROM schema_migrations WHERE version>=5")
        dbm.init_schema(str(p))
    assert len(glob.glob(str(p) + ".bak-*")) == dbm.KEEP_BACKUPS


def test_failed_backup_aborts_migration(tmp_path, monkeypatch):
    p = tmp_path / "old.db"
    c = sqlite3.connect(p)
    c.executescript("CREATE TABLE games (game_id INTEGER PRIMARY KEY, name TEXT);")
    c.commit(); c.close()
    monkeypatch.setattr(os, "chmod", mock.Mock(side_effect=OSError("denied")))
    with pytest.raises(dbm.DatabaseError):
        dbm.init_schema(str(p))
    assert not glob.glob(str(p) + ".bak-*")
    names = [r[0] for r in sqlite3.connect(p).execute("select name from sqlite_master")]
    assert "schema_migrations" not in names                  # untouched


# ------------------------------------------------------------------ API
def test_api_cache_physical_verify_lock_touch(tmp_path, monkeypatch):
    import json
    from tests.helpers import Api, start_api
    dbp, cache, m = make_env(tmp_path)
    ids, (b1, b2) = _mk(dbp, cache, 2, ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"])
    _file(cache, 55, "orph.bin", b"o" * 4)
    srv = start_api(dbp, monkeypatch, cache)
    try:
        api = Api(srv)
        st, body = api.call("GET", "/api/cache")
        d = json.loads(body)
        assert st == 200 and d["physical"]["orphan_bytes"] == 4
        assert d["budget"]["used_basis"] == "max(registered, physical)"
        assert d["entries"][0]["verify_state"] == "Not verified" and d["entries"][0]["locked"] is False
        assert api.call("POST", "/api/cache/lock", {"block_id": b1, "locked": True})[0] == 200
        assert api.call("POST", "/api/evict", {"block_id": b1})[0] == 409
        assert api.call("POST", "/api/cache/touch", {"block_id": b1})[0] == 200
        st, body = api.call("POST", "/api/cache/verify", {"block_id": b2})
        assert json.loads(body)["state"] == "Unavailable"          # legacy row, no baseline
        st, body = api.call("POST", "/api/cache/verify", {"asset_type": M, "asset_id": ids[0]})
        assert st == 200 and json.loads(body)["state"] == "Unavailable"
        assert api.call("POST", "/api/cache/verify", {"block_id": 999})[0] == 404
        assert api.call("POST", "/api/cache/lock", {"block_id": "x"})[0] == 400
        assert api.call("POST", "/api/cache/lock", {"block_id": b1, "locked": "yes"})[0] == 400
        assert api.call("POST", "/api/cache/verify", {"asset_type": "nope", "asset_id": 1})[0] == 400
        d = json.loads(api.call("GET", "/api/cache")[1])
        assert [e["block_id"] for e in d["lru_candidates"]] == [b2]   # locked b1 excluded
    finally:
        srv.shutdown(); srv.server_close()
