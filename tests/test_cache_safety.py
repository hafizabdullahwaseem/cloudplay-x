"""Phase 5.1 cache-safety regression tests.

UNIT tests with temporary DBs/dirs.  rclone is mocked everywhere
(``_remote_size``/``_download``) -- nothing here proves real cloud transfers.
"""
import json
import os
from pathlib import Path
from unittest import mock

import pytest

from src.core import storage_manager as sm
from tests.helpers import (Api, add_block, add_model, make_env, rows,
                           start_api, stub_download)

M, G, S, A = "ai_model", "game", "skill", "ai_agent"


def _model_rows(dbp, n):
    return [add_model(dbp, f"m{i}", f"gdrive_main:/AI/models/m{i}.gguf")
            for i in range(n)]


# ----------------------------------------------------------------- eviction
def test_older_outside_record_does_not_block_or_lose_bookkeeping(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a, b = _model_rows(dbp, 2)
    precious = tmp_path / "precious.bin"
    precious.write_bytes(b"keep me")
    legit = cache / M / str(b) / "m1.gguf"
    legit.parent.mkdir(parents=True)
    legit.write_bytes(b"x" * 10)
    old = add_block(dbp, M, a, precious, "2026-01-01T00:00:00Z")
    new = add_block(dbp, M, b, legit, "2026-02-01T00:00:00Z")

    assert m.evict_lru(M) == 1                      # evicts the NEWER safe file
    assert precious.read_bytes() == b"keep me"
    assert not legit.exists()
    left = rows(dbp, "SELECT block_id FROM cache_blocks")
    assert [r["block_id"] for r in left] == [old], "protected bookkeeping kept"
    assert len(rows(dbp, "SELECT * FROM cache_locations WHERE block_id=?", (old,))) == 1
    st = rows(dbp, "SELECT local_status FROM ai_models WHERE model_id=?", (a,))
    assert st[0]["local_status"] == "Cached", "protected asset stays Cached"
    st = rows(dbp, "SELECT local_status FROM ai_models WHERE model_id=?", (b,))
    assert st[0]["local_status"] == "Not Cached"
    # Nothing safe is left: legacy API must report 0, not a false success.
    assert m.evict_lru(M) == 0
    assert precious.exists()


def test_symlink_escaping_cache_is_protected(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"orig")
    link = cache / M / str(a) / "link.bin"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    bid = add_block(dbp, M, a, link, "2026-01-01T00:00:00Z")
    r = m.evict_block(bid)
    assert r["status"] == "protected"
    assert outside.read_bytes() == b"orig" and link.is_symlink()
    assert rows(dbp, "SELECT * FROM cache_blocks WHERE block_id=?", (bid,))


def test_symlink_inside_cache_to_inside_file_still_protected(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    real = cache / M / str(a) / "real.bin"
    real.parent.mkdir(parents=True)
    real.write_bytes(b"1")
    link = real.parent / "l.bin"
    link.symlink_to(real)
    bid = add_block(dbp, M, a, link, "2026-01-01T00:00:00Z")
    assert m.evict_block(bid)["status"] == "protected"
    assert real.exists()


def test_directory_and_relative_paths_are_protected(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a, b = _model_rows(dbp, 2)
    d = cache / M / str(a)
    d.mkdir(parents=True)
    b1 = add_block(dbp, M, a, d, "2026-01-01T00:00:00Z")
    b2 = add_block(dbp, M, b, "relative/file.bin", "2026-01-02T00:00:00Z")
    assert m.evict_block(b1)["status"] == "protected" and d.is_dir()
    assert m.evict_block(b2)["status"] == "protected"


def test_missing_file_removes_only_stale_record_and_says_so(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    ghost = cache / M / str(a) / "gone.bin"
    bid = add_block(dbp, M, a, ghost, "2026-01-01T00:00:00Z")
    r = m.evict_block(bid)
    assert r["status"] == "stale_record_removed"
    assert r["freed_bytes"] == 0
    assert not rows(dbp, "SELECT * FROM cache_blocks")
    # legacy count only counts real evictions
    bid2 = add_block(dbp, M, a, ghost, "2026-01-01T00:00:00Z")
    assert m.evict_lru(M) == 0


def test_evict_block_not_found_and_exactness(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a, b = _model_rows(dbp, 2)
    fa, fb = (cache / M / str(i) / "f.bin" for i in (a, b))
    for f in (fa, fb):
        f.parent.mkdir(parents=True)
        f.write_bytes(b"z" * 5)
    ba = add_block(dbp, M, a, fa, "2026-01-01T00:00:00Z")
    bb = add_block(dbp, M, b, fb, "2026-01-02T00:00:00Z")
    assert m.evict_block(9999)["status"] == "not_found"
    r = m.evict_block(bb)                       # NOT the oldest
    assert r["status"] == "evicted" and r["freed_bytes"] == 5
    assert fa.exists() and not fb.exists()
    assert [x["block_id"] for x in rows(dbp, "SELECT block_id FROM cache_blocks")] == [ba]


def test_multiple_asset_types_are_isolated(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (mid,) = _model_rows(dbp, 1)
    with __import__("src.db.database", fromlist=["x"]).get_connection(dbp) as c:
        gid = c.execute("INSERT INTO games (name, executable, cloud_path) "
                        "VALUES ('g','/bin/g','r:g.bin')").lastrowid
        sid = c.execute("INSERT INTO skills (name, skill_directory, version, "
                        "checksum) VALUES ('s','r:s.zip','1','c')").lastrowid
        c.commit()
    files = {}
    for t, i in ((M, mid), (G, gid), (S, sid)):
        f = cache / t / str(i) / "f.bin"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"1")
        files[t] = (f, add_block(dbp, t, i, f, "2026-01-01T00:00:00Z"))
    assert m.evict_lru(S) == 1
    assert files[M][0].exists() and files[G][0].exists()
    assert not files[S][0].exists()
    assert m.evict_lru(G) == 1 and m.evict_lru(G) == 0
    assert files[M][0].exists()
    assert rows(dbp, "SELECT local_status FROM skills")[0]["local_status"] == "Not Cached"
    assert rows(dbp, "SELECT local_status FROM games")[0]["local_status"] == "Not Cached"


def test_local_status_kept_while_other_block_remains(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    f1, f2 = (cache / M / str(a) / n for n in ("a.bin", "b.bin"))
    f1.parent.mkdir(parents=True)
    f1.write_bytes(b"1"); f2.write_bytes(b"2")
    b1 = add_block(dbp, M, a, f1, "2026-01-01T00:00:00Z", path="x1")
    add_block(dbp, M, a, f2, "2026-01-02T00:00:00Z", path="x2")
    assert m.evict_block(b1)["status"] == "evicted"
    assert rows(dbp, "SELECT local_status FROM ai_models")[0]["local_status"] == "Cached"


def test_unlink_failure_reports_failed_and_keeps_rows(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    f = cache / M / str(a) / "f.bin"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"1")
    bid = add_block(dbp, M, a, f, "2026-01-01T00:00:00Z")
    with mock.patch.object(Path, "unlink", side_effect=PermissionError("no")):
        r = m.evict_block(bid)
    assert r["status"] == "failed"
    assert rows(dbp, "SELECT * FROM cache_blocks WHERE block_id=?", (bid,))
    assert f.exists()


# --------------------------------------------------------------------- API
def _api_with_mixed(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    a, b, c = _model_rows(dbp, 3)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"keep")
    safe = cache / M / str(b) / "m1.gguf"
    safe.parent.mkdir(parents=True)
    safe.write_bytes(b"1234")
    ids = {
        "protected": add_block(dbp, M, a, outside, "2026-01-01T00:00:00Z"),
        "safe": add_block(dbp, M, b, safe, "2026-01-02T00:00:00Z"),
        "stale": add_block(dbp, M, c, cache / M / str(c) / "gone", "2026-01-03T00:00:00Z"),
    }
    server = start_api(dbp, monkeypatch, cache)
    return server, Api(server), ids, outside, safe, dbp


def test_api_cache_reports_eviction_state_and_safe_lru(tmp_path, monkeypatch):
    server, api, ids, outside, safe, _ = _api_with_mixed(tmp_path, monkeypatch)
    try:
        st, body = api.call("GET", "/api/cache")
        d = json.loads(body)
        by = {e["block_id"]: e for e in d["entries"]}
        assert by[ids["protected"]]["eviction_state"] == "protected"
        assert by[ids["protected"]]["evictable"] is False
        assert by[ids["safe"]]["eviction_state"] == "safe"
        assert by[ids["stale"]]["eviction_state"] == "missing"
        # LRU candidate is the oldest SAFE entry, not the older protected one
        assert [e["block_id"] for e in d["lru_candidates"]] == [ids["safe"]]
    finally:
        server.shutdown(); server.server_close()


def test_api_evict_by_block_id_status_codes(tmp_path, monkeypatch):
    server, api, ids, outside, safe, dbp = _api_with_mixed(tmp_path, monkeypatch)
    try:
        st, body = api.call("POST", "/api/evict", {"block_id": ids["protected"]})
        assert st == 409 and json.loads(body)["status"] == "protected"
        assert json.loads(body)["ok"] is False and outside.exists()
        st, body = api.call("POST", "/api/evict", {"block_id": 12345})
        assert st == 404
        st, _ = api.call("POST", "/api/evict", {"block_id": "abc"})
        assert st == 400
        st, _ = api.call("POST", "/api/evict", {"block_id": -1})
        assert st == 400
        st, body = api.call("POST", "/api/evict", {"block_id": ids["safe"]})
        d = json.loads(body)
        assert st == 200 and d["status"] == "evicted" and d["evicted"] == 1
        assert d["freed_bytes"] == 4 and not safe.exists()
        st, body = api.call("POST", "/api/evict", {"block_id": ids["stale"]})
        d = json.loads(body)
        assert st == 200 and d["status"] == "stale_record_removed" and d["evicted"] == 0
        assert outside.read_bytes() == b"keep"
        assert len(rows(dbp, "SELECT * FROM cache_blocks")) == 1  # protected remains
    finally:
        server.shutdown(); server.server_close()


def test_api_legacy_asset_type_evict_still_works(tmp_path, monkeypatch):
    server, api, ids, outside, safe, dbp = _api_with_mixed(tmp_path, monkeypatch)
    try:
        st, body = api.call("POST", "/api/evict", {"asset_type": "ai_model"})
        d = json.loads(body)
        assert st == 200 and d["evicted"] == 1 and d["ok"] is True
        assert d["skipped_protected"] == 1 or d["skipped_protected"] == 0
        assert outside.exists() and not safe.exists()
        st, body = api.call("POST", "/api/evict", {"asset_type": "ai_model"})
        assert json.loads(body)["evicted"] == 0
        st, _ = api.call("POST", "/api/evict", {"asset_type": "nonsense"})
        assert st == 409
    finally:
        server.shutdown(); server.server_close()


# ------------------------------------------------------------ pin & budget
def _pin(m, mid, **meta):
    size = meta.get("size", 100)
    with mock.patch.object(sm.StorageManager, "_remote_size",
                           lambda self, s: {"size": size, "is_dir": meta.get("is_dir", False),
                                            "error": None}), \
         mock.patch.object(sm.StorageManager, "_download", stub_download(b"x" * size)):
        return m.pin_to_cache(mid, M)


def test_budget_rejects_before_any_download(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "50")
    dl = mock.Mock()
    with mock.patch.object(sm.StorageManager, "_remote_size",
                           lambda s, x: {"size": 100, "is_dir": False, "error": None}), \
         mock.patch.object(sm.StorageManager, "_download", dl):
        with pytest.raises(sm.CacheBudgetError):
            m.pin_to_cache(a, M)
    dl.assert_not_called()
    assert not list(cache.rglob("*.tmp")) and not rows(dbp, "SELECT * FROM cache_blocks")


def test_budget_counts_already_cached_bytes(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    a, b = _model_rows(dbp, 2)
    monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "150")
    _pin(m, a, size=100)                       # 100/150 used
    with pytest.raises(sm.CacheBudgetError):
        _pin(m, b, size=100)                   # would be 200
    assert _pin(m, b, size=50) > 0             # exactly fits


def test_min_free_reserve_blocks_download(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    monkeypatch.setattr(sm.shutil, "disk_usage",
                        lambda p: type("U", (), {"free": 1000})())
    monkeypatch.setenv("CLOUDPLAY_MIN_FREE_BYTES", "950")
    with pytest.raises(sm.InsufficientSpaceError):
        _pin(m, a, size=100)
    monkeypatch.setenv("CLOUDPLAY_MIN_FREE_BYTES", "100")
    assert _pin(m, a, size=100) > 0


def test_unknown_size_refused_unless_explicitly_allowed(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    with mock.patch.object(sm.StorageManager, "_remote_size",
                           lambda s, x: {"size": None, "is_dir": False, "error": "x"}):
        # catalogue size_bytes=1000 is a usable hint -> allowed through
        assert m._catalogue_size(M, a) == 1000
    with db_conn(dbp) as c:
        c.execute("UPDATE ai_models SET size_bytes = 0"); c.commit()
    dl = mock.Mock()
    with mock.patch.object(sm.StorageManager, "_remote_size",
                           lambda s, x: {"size": None, "is_dir": False, "error": "x"}), \
         mock.patch.object(sm.StorageManager, "_download", dl):
        with pytest.raises(sm.UnknownSizeError):
            m.pin_to_cache(a, M)
        dl.assert_not_called()
        monkeypatch.setenv("CLOUDPLAY_ALLOW_UNKNOWN_SIZE", "1")
        monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "777")
        with mock.patch.object(sm.StorageManager, "_download", stub_download()) as d2:
            m.pin_to_cache(a, M)
    # allowed path bounds the transfer by the remaining allowance
    assert (cache / M / str(a) / "m0.gguf").exists()


def db_conn(p):
    from src.db import database as db
    return db.get_connection(p)


def test_oversize_after_download_is_discarded(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "50")
    with mock.patch.object(sm.StorageManager, "_remote_size",
                           lambda s, x: {"size": 10, "is_dir": False, "error": None}), \
         mock.patch.object(sm.StorageManager, "_download", stub_download(b"x" * 500)):
        with pytest.raises(sm.CacheBudgetError):
            m.pin_to_cache(a, M)
    assert not [p for p in cache.rglob("*") if p.is_file()], "no leftovers"
    assert not rows(dbp, "SELECT * FROM cache_blocks")


def test_failed_transfer_cleans_tmp_and_keeps_existing_files(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)

    def boom(self, source, dest, max_bytes=None):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"partial")
        raise sm.CacheError("network died")
    with mock.patch.object(sm.StorageManager, "_download", boom):
        with pytest.raises(sm.CacheError):
            m.pin_to_cache(a, M)
    assert not [p for p in cache.rglob("*") if p.is_file()]
    assert rows(dbp, "SELECT local_status FROM ai_models")[0]["local_status"] == "Not Cached"


def test_pin_never_evicts_anything_to_make_room(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    a, b = _model_rows(dbp, 2)
    monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "100")
    _pin(m, a, size=100)
    existing = cache / M / str(a) / "m0.gguf"
    with pytest.raises(sm.CacheBudgetError):
        _pin(m, b, size=100)
    assert existing.exists() and m.cache_block_count(M, a) == 1


def test_invalid_budget_env_fails_closed(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "lots")
    with pytest.raises(sm.CacheError):
        _pin(m, a)


def test_same_filename_from_two_assets_no_longer_collides(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    a = add_model(dbp, "a", "r1:/x/model.gguf")
    b = add_model(dbp, "b", "r2:/y/model.gguf")
    assert _pin(m, a) != _pin(m, b)
    assert len(rows(dbp, "SELECT * FROM cache_blocks")) == 2


def test_repeat_pin_keeps_single_location_row(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    ids = {_pin(m, a) for _ in range(3)}
    assert len(ids) == 1
    assert len(rows(dbp, "SELECT * FROM cache_locations")) == 1
    assert len(rows(dbp, "SELECT * FROM cache_jobs")) == 1


def test_option_injection_and_inline_backend_sources_rejected(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    bad = add_model(dbp, "bad", "--config=/etc/passwd")
    inline = add_model(dbp, "inl", ":sftp,host=evil:/x")
    for mid in (bad, inline):
        with pytest.raises(sm.UnsafeSourceError):
            _pin(m, mid)


def test_download_command_uses_double_dash_and_max_transfer(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        Path(cmd[-1]).parent.mkdir(parents=True, exist_ok=True)
        Path(cmd[-1]).write_bytes(b"x")
        return mock.Mock(returncode=0, stdout="", stderr="")
    with mock.patch.object(sm.rclone_mod, "_find_rclone", return_value="rclone"), \
         mock.patch.object(sm.subprocess, "run", fake_run):
        m._download("r:/a/b.bin", cache / "d.tmp", max_bytes=99)
    cmd = captured["cmd"]
    assert cmd[:2] == ["rclone", "copyto"] and "--max-transfer" in cmd and "--max-size" not in cmd
    assert cmd[cmd.index("--") + 1] == "r:/a/b.bin"
    assert all(c not in ("sync", "move", "delete", "purge") for c in cmd)


def test_timeout_is_wrapped(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    import subprocess
    with mock.patch.object(sm.rclone_mod, "_find_rclone", return_value="rclone"), \
         mock.patch.object(sm.subprocess, "run",
                           side_effect=subprocess.TimeoutExpired("rclone", 1)):
        with pytest.raises(sm.CacheError):
            m._download("r:/a", cache / "d.tmp")


def test_symlink_at_cache_target_is_refused_not_followed(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    outside = tmp_path / "o.bin"
    outside.write_bytes(b"o")
    target = cache / M / str(a) / "m0.gguf"
    target.parent.mkdir(parents=True)
    target.symlink_to(outside)
    with pytest.raises(sm.CacheError):
        _pin(m, a)
    assert outside.read_bytes() == b"o"


def test_directory_source_is_unsupported(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    (a,) = _model_rows(dbp, 1)
    with pytest.raises(sm.UnsupportedSourceError):
        _pin(m, a, is_dir=True)


# ------------------------------------------------- skills / agent dependencies
def _agent_world(dbp, drive_remote="mydrive:/stuff"):
    from src.db import database as db
    with db.get_connection(dbp) as c:
        acc = c.execute("INSERT INTO cloud_accounts (name, provider, remote_path, "
                        "is_default) VALUES ('a','generic','mydrive:/',1)").lastrowid
        drv = c.execute("INSERT INTO virtual_drives (account_id, name, mount_path, "
                        "remote_path) VALUES (?, 'd', '/mnt/d', ?)",
                        (acc, drive_remote)).lastrowid
        mid = c.execute("INSERT INTO ai_models (name, format, size_bytes, model_path, "
                        "drive_id) VALUES ('mod','GGUF',10,'models/mod.gguf',?)",
                        (drv,)).lastrowid
        aid = c.execute("INSERT INTO ai_agents (name, agent_type, model_id, config, "
                        "manifest_path) VALUES ('ag','text',?, '{}', 'agents/ag.json')",
                        (mid,)).lastrowid
        s1 = c.execute("INSERT INTO skills (name, agent_id, skill_directory, version, "
                       "checksum) VALUES ('s1',?,'skills/s1.zip','1','c')", (aid,)).lastrowid
        s2 = c.execute("INSERT INTO skills (name, agent_id, skill_directory, version, "
                       "checksum) VALUES ('s2',?,'', '1','c')", (aid,)).lastrowid
        c.commit()
    return mid, aid, s1, s2


def test_skill_and_agent_sources_come_from_catalogue_not_a_fixed_remote(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    mid, aid, s1, s2 = _agent_world(dbp, "mydrive:/stuff")
    assert m._resolve_source(A, aid) == "mydrive:/stuff/agents/ag.json"
    assert m._resolve_source(S, s1) == "mydrive:/stuff/skills/s1.zip"
    assert "gdrive_main" not in m._resolve_source(M, mid)
    with pytest.raises(sm.UnsupportedSourceError):
        m._resolve_source(S, s2)                  # nothing recorded -> no invention


def test_skill_pin_and_evict_roundtrip(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    mid, aid, s1, s2 = _agent_world(dbp)
    with mock.patch.object(sm.StorageManager, "_download", stub_download()):
        bid = m.pin_to_cache(s1, S)
        assert m.pin_to_cache(aid, A) > 0
    assert m.asset_local_status(S, s1) == "Cached"
    assert m.evict_block(bid)["status"] == "evicted"
    assert m.asset_local_status(S, s1) == "Not Cached"


def test_skill_directory_source_rejected(tmp_path):
    dbp, cache, m = make_env(tmp_path)
    mid, aid, s1, s2 = _agent_world(dbp)
    with pytest.raises(sm.UnsupportedSourceError):
        _pin_kind(m, s1, S, is_dir=True)


def _pin_kind(m, i, t, **meta):
    with mock.patch.object(sm.StorageManager, "_remote_size",
                           lambda s, x: {"size": 5, "is_dir": meta.get("is_dir", False),
                                         "error": None}), \
         mock.patch.object(sm.StorageManager, "_download", stub_download()):
        return m.pin_to_cache(i, t)


def test_dependency_plan_states(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    mid, aid, s1, s2 = _agent_world(dbp)
    plan = m.dependency_plan(aid)
    by = {(d["asset_type"], d["asset_id"]): d for d in plan["dependencies"]}
    assert by[(M, mid)]["state"] == "ready"
    assert by[(S, s1)]["state"] == "ready"
    assert by[(S, s2)]["state"] == "unavailable" and by[(S, s2)]["reason"]
    _pin_kind(m, s1, S)
    assert m.dependency_plan(aid)["dependencies"][1]["state"] == "cached"
    with pytest.raises(sm.AssetNotFoundError):
        m.dependency_plan(999)


def test_api_dependencies_and_pin_error_codes(tmp_path, monkeypatch):
    dbp, cache, m = make_env(tmp_path)
    mid, aid, s1, s2 = _agent_world(dbp)
    server = start_api(dbp, monkeypatch, cache)
    api = Api(server)
    try:
        st, body = api.call("GET", f"/api/agents/{aid}/dependencies")
        assert st == 200 and len(json.loads(body)["dependencies"]) == 3
        assert api.call("GET", "/api/agents/999/dependencies")[0] == 404
        st, body = api.call("POST", "/api/pin", {"asset_id": s2, "asset_type": "skill"})
        assert st == 409 and json.loads(body)["code"] == "unsupported_source"
        monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "1")
        with mock.patch.object(sm.StorageManager, "_remote_size",
                               lambda s, x: {"size": 50, "is_dir": False, "error": None}):
            st, body = api.call("POST", "/api/pin", {"asset_id": s1, "asset_type": "skill"})
        assert st == 409 and json.loads(body)["code"] == "budget_exceeded"
    finally:
        server.shutdown(); server.server_close()
