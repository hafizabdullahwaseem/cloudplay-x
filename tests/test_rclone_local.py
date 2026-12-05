"""Priority G: the rclone integration path against a LOCAL backend.

No Google Drive, no credentials, no network.  The remote ``localtest:`` is
declared with RCLONE_CONFIG_LOCALTEST_TYPE=local, so it points at a temp
directory standing in for "the cloud".

Each test runs against two backends:

* ``real``  - the rclone binary on PATH (skipped, never faked, if absent);
* ``fake``  - tests/tools/fake_rclone.py, a stand-in implementing only the
  calls we make.  It checks our subprocess handling, NOT rclone.

This is NOT verification against Google Drive or any real cloud.
"""
import hashlib
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from src.core import manifest as mf
from src.core import rclone as rc
from src.core import storage_manager as sm
from tests.helpers import make_env, rows

M = "ai_model"
FAKE = Path(__file__).parent / "tools" / "fake_rclone.py"
REAL = shutil.which("rclone")


@pytest.fixture(params=["real", "fake"])
def backend(request, tmp_path, monkeypatch):
    if request.param == "real":
        if not REAL:
            pytest.skip("real rclone is not installed in this environment")
        bindir = None
    else:
        bindir = tmp_path / "bin"
        bindir.mkdir()
        exe = bindir / "rclone"
        exe.write_text(f"#!/bin/sh\nexec {sys.executable} {FAKE} \"$@\"\n")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("RCLONE_CONFIG_LOCALTEST_TYPE", "local")
    monkeypatch.setenv("RCLONE_CONFIG", str(tmp_path / "no-such-rclone.conf"))
    monkeypatch.delenv("CLOUDPLAY_BUDGET_BYTES", raising=False)
    return request.param


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def env(tmp_path, fmt="GGUF", path=None):
    import sqlite3
    dbp, cache, m = make_env(tmp_path)
    with sqlite3.connect(dbp) as c:
        c.execute("INSERT INTO ai_models (name, format, size_bytes, model_path, local_status) "
                  "VALUES ('m', ?, 1, ?, 'Not Cached')", (fmt, path))
    return dbp, cache, m


def test_stat_remote_file_dir_and_missing(backend, tmp_path):
    f = tmp_path / "cloud" / "a.gguf"
    f.parent.mkdir()
    f.write_bytes(b"x" * 1234)
    assert rc.stat_remote(f"localtest:{f}") == {"size": 1234, "is_dir": False, "error": None}
    d = rc.stat_remote(f"localtest:{f.parent}")
    assert d["is_dir"] is True and d["error"] is None
    miss = rc.stat_remote(f"localtest:{tmp_path}/nope")
    assert miss["size"] is None and miss["error"]


def test_real_copyto_pin_verifies_size_and_sha_and_keeps_original(backend, tmp_path):
    cloud = tmp_path / "cloud"
    cloud.mkdir()
    src = cloud / "a.gguf"
    src.write_bytes(os.urandom(200_000))
    before = sha(src)
    dbp, cache, m = env(tmp_path, path=f"localtest:{src}")
    bid = m.pin_to_cache(1, M)
    cached = next(p for p in cache.rglob("a.gguf"))
    assert cached.read_bytes() == src.read_bytes()
    assert rows(dbp, "SELECT length l FROM cache_blocks WHERE block_id=?", (bid,))[0]["l"] == 200_000
    v = m.verify_block(bid)
    assert v["state"] == "Verified" and v["sha256"] == before
    assert sha(src) == before, "cloud original untouched"
    assert not list(cache.rglob("*.partial")) and not list(cache.rglob("*.tmp"))
    cached.write_bytes(cached.read_bytes()[:-1] + b"\x00")      # tamper -> detected
    assert m.verify_block(bid)["state"] == "Failed"
    assert src.exists() and sha(src) == before


def test_missing_remote_fails_cleanly_without_residue(backend, tmp_path):
    dbp, cache, m = env(tmp_path, path=f"localtest:{tmp_path}/ghost.gguf")
    with pytest.raises(sm.StorageError):
        m.pin_to_cache(1, M)
    assert not [p for p in cache.rglob("*") if p.is_file()]
    assert not rows(dbp, "SELECT 1 FROM cache_blocks")
    assert rows(dbp, "SELECT local_status s FROM ai_models")[0]["s"] == "Not Cached"


def test_budget_protects_before_any_copy(backend, tmp_path, monkeypatch):
    cloud = tmp_path / "cloud"
    cloud.mkdir()
    (cloud / "big.gguf").write_bytes(b"b" * 5000)
    dbp, cache, m = env(tmp_path, path=f"localtest:{cloud}/big.gguf")
    monkeypatch.setenv("CLOUDPLAY_BUDGET_BYTES", "1000")
    with pytest.raises(sm.CacheBudgetError):
        m.pin_to_cache(1, M)
    assert not [p for p in cache.rglob("*") if p.is_file()]


def test_directory_listing_and_manifest_pin_with_interruption_and_resume(backend, tmp_path):
    cloud = tmp_path / "cloud" / "phi"
    (cloud / "sub").mkdir(parents=True)
    files = {"model.safetensors": os.urandom(50_000), "config.json": b'{"x":1}',
             "tokenizer.json": b"T" * 99, "sub/vocab.txt": b"v" * 10}
    for p, d in files.items():
        (cloud / p).write_bytes(d)
    originals = {p: sha(cloud / p) for p in files}
    dbp, cache, m = env(tmp_path, fmt="SafeTensors", path=f"localtest:{cloud}")

    listing = rc.list_remote_files(f"localtest:{cloud}")
    assert sorted(e["Path"] for e in listing) == sorted(files)

    hidden = cloud / "tokenizer.json"                      # simulate a dropped connection
    saved = hidden.read_bytes()
    hidden.unlink()
    with pytest.raises(mf.TransferError):
        m.pin_manifest(M, 1, {"version": 1, "files": [
            {"path": p, "size": len(d)} for p, d in files.items()]})
    st = m.transfer_status(M, 1)
    assert st["status"] == "failed"
    assert rows(dbp, "SELECT local_status s FROM ai_models")[0]["s"] == "Not Cached"
    assert m.asset_readiness(M, 1)["ready"] is False
    kept = {p for p, v in st["files"].items() if v["status"] == "verified"}
    assert kept, "files finished before the failure are kept for resume"

    hidden.write_bytes(saved)                              # connection back
    r = m.pin_manifest(M, 1)                               # manifest from the REAL listing
    assert r["status"] == "Cached" and r["files"] == 4
    assert m.asset_readiness(M, 1)["ready"] is True
    for p in files:
        assert sha(cache / M / "1" / p) == originals[p] == sha(cloud / p)
    assert m.verify_integrity(1, M)["integrity_ok"] is True
    rep = m.physical_report()
    assert rep["orphan_bytes"] == 0 and rep["temporary_bytes"] == 0
    assert not list(cache.rglob("*.partial"))
    assert {p: sha(cloud / p) for p in files} == originals, "cloud originals untouched"


def test_reports_which_backend_ran(backend):
    ok, ver = rc.rclone_version() if backend == "real" else (True, "fake")
    assert ok
