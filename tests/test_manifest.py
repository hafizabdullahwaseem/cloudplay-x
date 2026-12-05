"""Phase 5.2 multi-file assets.  rclone is replaced by a local-directory
fake downloader: this proves the manifest/transfer/finalize logic, NOT
cloud transfers (see tests/test_rclone_local.py for the real CLI)."""
import hashlib
import json
import os
from pathlib import Path
from unittest import mock

import pytest

from src.core import manifest as mf
from src.core import storage_manager as sm
from tests.helpers import Api, make_env, rows, start_api

M = "ai_model"
BASE = "gdrive_main:/AI/models/phi"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def spec(files, **kw):
    return {"version": 1, "name": "phi", "files": [
        {"path": p, "size": len(d), **({"sha256": sha(d)} if kw.get("hash") else {}),
         "role": mf.guess_role(p)} for p, d in files.items()]}


FILES = {"model.safetensors": b"W" * 300, "config.json": b'{"a":1}',
         "tokenizer.json": b"T" * 40, "sub/dir/extra.txt": b"e" * 5}


class Remote:
    """Local directory standing in for the cloud; records every download."""

    def __init__(self, root, files):
        self.root, self.calls, self.fail_on, self.corrupt = Path(root), [], None, set()
        for p, d in files.items():
            f = self.root / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(d)

    def download(self, source, dest, max_bytes=None):
        rel = source[len(BASE) + 1:]
        self.calls.append(rel)
        if self.fail_on == rel:
            raise sm.CacheError("network down")
        data = (self.root / rel).read_bytes()
        if rel in self.corrupt:
            data = data[:-1] + b"?"
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(data)


def setup(tmp_path, fmt="SafeTensors"):
    dbp, cache, m = make_env(tmp_path)
    import sqlite3
    with sqlite3.connect(dbp) as c:
        c.execute("INSERT INTO ai_models (name, format, size_bytes, model_path, local_status) "
                  "VALUES ('phi', ?, 1, ?, 'Not Cached')", (fmt, BASE))
    remote = Remote(tmp_path / "remote", FILES)
    return dbp, cache, m, remote


def _sub(tmp_path):
    d = tmp_path / "b"
    d.mkdir()
    return d


def pin(m, remote, manifest, **kw):
    with mock.patch.object(sm.StorageManager, "_download", lambda self, s, d, max_bytes=None: remote.download(s, d)):
        return m.pin_manifest(M, 1, manifest, **kw)


# ---------------------------------------------------------------- parsing
@pytest.mark.parametrize("bad", [
    "../evil", "a/../../evil", "/abs/path", "a//b", "a/./b", "back\\slash", "ctrl\x00char",
    "trailing/", "", "x.partial", "y.TMP", "a" * 300])
def test_unsafe_paths_rejected(bad):
    with pytest.raises(mf.ManifestError):
        mf.parse_manifest({"files": [{"path": bad, "size": 1}]})


@pytest.mark.parametrize("obj", [
    [], {"files": []}, {"files": "x"}, {"version": 2, "files": [{"path": "a", "size": 1}]},
    {"files": [{"path": "a", "size": -1}]}, {"files": [{"path": "a", "size": True}]},
    {"files": [{"path": "a", "size": 1, "sha256": "xyz"}]},
    {"files": [{"path": "a", "size": 1, "role": "evil"}]},
    {"files": [{"path": "a", "size": 1, "required": "yes"}]},
    {"files": [{"path": "A", "size": 1}, {"path": "a", "size": 1}]},
    {"files": [{"path": "a", "size": 1}, {"path": "a/b", "size": 1}]},
    {"files": ["str"]}])
def test_malformed_manifests_rejected(obj):
    with pytest.raises(mf.ManifestError):
        mf.parse_manifest(obj)


def test_manifest_totals_and_listing_conversion():
    m = mf.parse_manifest(spec(FILES))
    assert m["total_bytes"] == sum(len(v) for v in FILES.values())
    got = mf.manifest_from_listing([{"Path": "a.gguf", "Size": 3, "IsDir": False}, {"Path": "d", "IsDir": True, "Size": -1}])
    assert [f["path"] for f in got["files"]] == ["a.gguf"] and got["files"][0]["role"] == "weights"
    with pytest.raises(mf.ManifestError):
        mf.manifest_from_listing([{"Path": "../x", "Size": 1}])
    with pytest.raises(mf.ManifestError):
        mf.manifest_from_listing([{"Path": "x", "Size": -1}])


def test_load_manifest_file_is_data_only(tmp_path):
    p = tmp_path / "m.json"
    p.write_text(json.dumps(spec({"a.gguf": b"1"})))
    assert mf.load_manifest_file(p)["total_bytes"] == 1
    link = tmp_path / "l.json"
    link.symlink_to(p)
    with pytest.raises(mf.ManifestError):
        mf.load_manifest_file(link)
    p.write_text("not json")
    with pytest.raises(mf.ManifestError):
        mf.load_manifest_file(p)


def test_safe_join_refuses_symlinks_and_escape(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    (tmp_path / "out").mkdir()
    (root / "ln").symlink_to(tmp_path / "out")
    with pytest.raises(mf.ManifestError):
        mf.safe_join(root, "ln/file")
    with pytest.raises(mf.ManifestError):
        mf.safe_join(root, "../out/file")
    assert mf.safe_join(root, "a/b") == root / "a" / "b"


def test_model_layout_rules():
    m = mf.parse_manifest(spec({"model.safetensors": b"1"}))
    probs = mf.check_model_layout(m, "SafeTensors")
    assert any("config.json" in p for p in probs) and any("tokenizer" in p for p in probs)
    assert mf.check_model_layout(mf.parse_manifest(spec({"a.gguf": b"1"})), "GGUF") == []
    assert mf.check_model_layout(mf.parse_manifest(spec({"a.txt": b"1"})), "GGUF")
    assert mf.check_model_layout(mf.parse_manifest(spec({"a.onnx": b"1"})), "ONNX") == []


# ---------------------------------------------------------------- transfer
def test_full_transfer_registers_every_file_and_is_ready(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    prog = []
    r = pin(m, remote, spec(FILES, hash=True), progress=lambda s: prog.append(s["bytes_done"]))
    assert r["status"] == "Cached" and r["files"] == 4
    for p, d in FILES.items():
        assert (cache / M / "1" / p).read_bytes() == d
    assert not (cache / ".staging" / "ai_model-1").exists()
    assert rows(dbp, "SELECT local_status s FROM ai_models")[0]["s"] == "Cached"
    assert len(rows(dbp, "SELECT 1 FROM cache_blocks")) == 4
    assert prog[0] == 0 and prog[-1] == sum(len(v) for v in FILES.values()) and prog == sorted(prog)
    assert m.asset_readiness(M, 1)["ready"] is True
    rep = m.physical_report()
    assert rep["orphan_bytes"] == 0 and rep["temporary_bytes"] == 0 and rep["missing_block_ids"] == []
    assert rep["registered_bytes"] == rep["physical_bytes"] - rep["metadata_bytes"]
    v = m.verify_integrity(M, 1) if False else m.verify_integrity(1, M)
    assert v["state"] == "Verified" and v["integrity_ok"] and v["blocks"][0]["source"] in ("baseline", "catalogue")
    assert m.transfer_status(M, 1) is None


def test_failure_leaves_no_ready_asset_and_retry_resumes(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    remote.fail_on = "tokenizer.json"
    man = spec(FILES)
    with pytest.raises(mf.TransferError) as ei:
        pin(m, remote, man)
    assert ei.value.rel == "tokenizer.json"
    assert rows(dbp, "SELECT local_status s FROM ai_models")[0]["s"] == "Not Cached"
    assert not rows(dbp, "SELECT 1 FROM cache_blocks")
    assert not (cache / M / "1").exists()
    assert m.asset_readiness(M, 1)["ready"] is False
    st = m.transfer_status(M, 1)
    assert st["status"] == "failed" and st["files"]["tokenizer.json"]["status"] == "failed"
    verified = [p for p, v in st["files"].items() if v["status"] == "verified"]
    assert verified and "tokenizer.json" not in verified
    stage = cache / ".staging" / "ai_model-1"
    assert not list(stage.rglob("*.partial"))
    assert m.physical_report()["temporary_bytes"] > 0          # staging counts against the budget
    remote.fail_on, remote.calls[:] = None, []
    pin(m, remote, man)
    assert not set(verified) & set(remote.calls), "verified files are not downloaded again"
    assert m.asset_readiness(M, 1)["ready"] is True


def test_resume_redownloads_a_staged_file_that_was_tampered(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    remote.fail_on = "sub/dir/extra.txt"
    man = spec(FILES, hash=True)
    with pytest.raises(mf.TransferError):
        pin(m, remote, man)
    (cache / ".staging/ai_model-1/config.json").write_bytes(b'{"a":2}')     # same size, other bytes
    remote.fail_on, remote.calls[:] = None, []
    pin(m, remote, man)
    assert "config.json" in remote.calls
    assert (cache / M / "1/config.json").read_bytes() == FILES["config.json"]


def test_size_and_hash_mismatch_are_rejected_and_discarded(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    bad = spec(FILES)
    bad["files"][1]["size"] += 1
    with pytest.raises(mf.TransferError, match="size mismatch"):
        pin(m, remote, bad)
    dbp, cache, m, remote = setup(_sub(tmp_path))
    remote.corrupt = {"config.json"}
    with pytest.raises(mf.TransferError, match="SHA-256"):
        pin(m, remote, spec(FILES, hash=True))
    assert not list((cache / ".staging").rglob("*.partial"))
    assert not rows(dbp, "SELECT 1 FROM cache_blocks")


def test_interrupt_keeps_state_and_never_marks_ready(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    orig = remote.download

    def boom(src, dest, max_bytes=None):
        if src.endswith("tokenizer.json"):
            raise KeyboardInterrupt
        orig(src, dest)
    remote.download = boom
    with pytest.raises(KeyboardInterrupt):
        pin(m, remote, spec(FILES))
    st = m.transfer_status(M, 1)
    assert st["status"] == "failed" and any(v["status"] == "verified" for v in st["files"].values())
    assert rows(dbp, "SELECT local_status s FROM ai_models")[0]["s"] == "Not Cached"


def test_budget_checked_for_whole_asset_before_any_download(tmp_path, monkeypatch):
    dbp, cache, m, remote = setup(tmp_path)
    monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "100")
    with pytest.raises(sm.CacheBudgetError):
        pin(m, remote, spec(FILES))
    assert remote.calls == []


def test_incomplete_model_layout_refused_before_download(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    with pytest.raises(sm.CacheError, match="layout"):
        pin(m, remote, spec({"model.safetensors": FILES["model.safetensors"]}))
    assert remote.calls == []


def test_invalid_manifest_refused(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    with pytest.raises(sm.CacheError, match="invalid manifest"):
        pin(m, remote, {"files": [{"path": "../x", "size": 1}]})
    assert remote.calls == []


def test_manifest_built_from_remote_listing_when_not_supplied(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    listing = [{"Path": p, "Size": len(d), "IsDir": False} for p, d in FILES.items()]
    with mock.patch.object(sm.StorageManager, "_list_remote", lambda self, s: listing):
        r = pin(m, remote, None)
    assert r["files"] == 4 and m.asset_readiness(M, 1)["ready"]


def test_evicting_one_member_makes_asset_partial_not_ready(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    pin(m, remote, spec(FILES))
    bid = rows(dbp, "SELECT block_id b FROM cache_blocks ORDER BY block_id")[1]["b"]
    assert m.evict_block(bid)["status"] == "evicted"
    assert rows(dbp, "SELECT local_status s FROM ai_models")[0]["s"] == "Partial"
    assert m.asset_readiness(M, 1)["ready"] is False


def test_repin_replaces_directory_atomically_and_drops_old_files(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    pin(m, remote, spec(FILES))
    smaller = {k: v for k, v in FILES.items() if k != "sub/dir/extra.txt"}
    pin(m, remote, spec(smaller))
    assert not (cache / M / "1/sub").exists()
    assert len(rows(dbp, "SELECT 1 FROM cache_blocks")) == 3
    assert not (cache / ".staging/ai_model-1.old").exists()
    assert m.verify_integrity(1, M)["integrity_ok"]


def test_db_failure_during_finalize_rolls_back_directory(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    pin(m, remote, spec(FILES))
    before = (cache / M / "1/config.json").read_bytes()
    flag, real_conn, real_transfer = [], sm._conn, mf.transfer

    def transfer_then_break(*a, **k):
        out = real_transfer(*a, **k)
        flag.append(1)                       # transfer done: next DB use is the finalize
        return out

    def conn(*a, **k):
        if flag:
            raise RuntimeError("db gone")
        return real_conn(*a, **k)

    new = dict(FILES, **{"config.json": b'{"a":9}'})
    remote.root.joinpath("config.json").write_bytes(new["config.json"])
    with mock.patch.object(mf, "transfer", transfer_then_break), mock.patch.object(sm, "_conn", conn):
        with pytest.raises(RuntimeError):
            pin(m, remote, spec(new))
    assert (cache / M / "1/config.json").read_bytes() == before      # old directory restored
    assert not (cache / ".staging/ai_model-1.old").exists()


def test_symlink_in_staging_is_never_followed(tmp_path):
    dbp, cache, m, remote = setup(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("k")
    stage = cache / ".staging/ai_model-1"
    stage.mkdir(parents=True)
    (stage / "sub").symlink_to(outside)
    with pytest.raises(mf.TransferError):
        pin(m, remote, spec(FILES))
    assert (outside / "keep.txt").read_text() == "k" and list(outside.iterdir()) == [outside / "keep.txt"]


# --------------------------------------------------------------------- API
def test_api_pin_manifest_and_transfer_status(tmp_path, monkeypatch):
    dbp, cache, m, remote = setup(tmp_path)
    srv = start_api(dbp, monkeypatch, cache)
    try:
        api = Api(srv)
        assert api.call("POST", "/api/pin/manifest", {"asset_type": M, "asset_id": 1, "manifest": 5})[0] == 400
        assert api.call("POST", "/api/pin/manifest", {"asset_type": "x", "asset_id": 1})[0] == 400
        assert api.call("POST", "/api/pin/manifest", {"asset_type": M, "asset_id": 99, "manifest": spec(FILES)})[0] == 404
        st, body = api.call("POST", "/api/pin/manifest",
                            {"asset_type": M, "asset_id": 1, "manifest": {"files": [{"path": "../x", "size": 1}]}})
        assert st == 409 and "invalid manifest" in body
        with mock.patch.object(sm.StorageManager, "_download",
                               lambda self, s, d, max_bytes=None: remote.download(s, d)):
            remote.fail_on = "config.json"
            st, body = api.call("POST", "/api/pin/manifest", {"asset_type": M, "asset_id": 1, "manifest": spec(FILES)})
            assert st == 502 and json.loads(body)["file"] == "config.json"
            st, body = api.call("GET", "/api/transfers/ai_model/1")
            assert json.loads(body)["transfer"]["status"] == "failed"
            remote.fail_on = None
            st, body = api.call("POST", "/api/pin/manifest", {"asset_type": M, "asset_id": 1, "manifest": spec(FILES)})
        d = json.loads(body)
        assert st == 200 and d["readiness"]["ready"] is True
        assert json.loads(api.call("GET", "/api/transfers/ai_model/1")[1])["transfer"] is None
        assert api.call("GET", "/api/transfers/bogus/1")[0] == 404
    finally:
        srv.shutdown(); srv.server_close()
