"""AI storage-manager tests with mocked rclone streaming (Phase 3).

Covers:
  1. Registering and pinning a fake AI model (ai_models + virtual_drives
     seed data).
  2. ``pin_to_cache`` triggers the rclone download path
     (``rclone copyto``) and writes the file into the local cache
     directory; deduplication returns the existing block id without a
     subprocess call.
  3. ``asset_local_status`` reports 'Cached'.
  4. ``evict_lru`` physically deletes the cached file, then removes the
     database rows and marks the asset 'Not Cached'.

Run with:  python3 tests/test_ai.py
"""

import os
import shutil
import sys
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

# Point the CLI at a scratch database AND a scratch cache dir BEFORE
# importing anything that reads those env vars at import time.
TMP = tempfile.mkdtemp(prefix="cloudplay_ai3_test_")
DB_PATH = os.path.join(TMP, "ai3.db")
CACHE_DIR = os.path.join(TMP, "cache")
os.environ["CLOUDPLAY_DB"] = DB_PATH
os.environ["CLOUDPLAY_CACHE"] = CACHE_DIR

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)) + "/..")

from src.cli.main import main as cli_main  # noqa: E402  (DB/CACHE taken at import)
from src.core import storage_manager as storage_mgr  # noqa: E402
from src.db import database as db  # noqa: E402

AI_MODEL_NAME = "test-gguf.gguf"
AI_MODEL_DRIVE = "gdrive_main:/AI/models"


# ----------------------------------------------------------------------
# Seed data
# ----------------------------------------------------------------------
def _seed(conn):
    """Create the catalogue rows needed for the AI model tests."""
    cur = conn.execute(
        "INSERT INTO cloud_accounts (name, provider, remote_path, is_default) "
        "VALUES ('Main', 'generic', 'gdrive_main:/', 1)"
    )
    account_id = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO virtual_drives (account_id, name, mount_path, "
        "remote_path, size_bytes) VALUES (?, 'Models', '/mnt/models', "
        "?, 0)", (account_id, AI_MODEL_DRIVE)
    )
    # -- AI workspace catalogue rows -------------------------------------------------
    agent_id = conn.execute(
        "INSERT INTO ai_agents (name, agent_type, model_id, config, "
        "manifest_path) VALUES ('helper-worker', 'text', 1, "
        "'{\"model\": \"dummy\"}', 'agents/helper/manifest.json')"
    ).lastrowid
    skill_id = conn.execute(
        "INSERT INTO skills (name, agent_id, skill_directory, version, "
        "checksum) VALUES ('example-skill', ?, '/skills/example', '1.0.0', "
        "'sha256-dummy')",
        (agent_id,)
    ).lastrowid
    conn.commit()
    return agent_id, skill_id


# ----------------------------------------------------------------------
# CLI helpers
# ----------------------------------------------------------------------
def _run_cli(args):
    """Run the CLI with *args*; return (exit_code, combined_output)."""
    sys.argv = ["cloudplay"] + args
    buf = StringIO()
    try:
        with redirect_stdout(buf):
            cli_main()
        return 0, buf.getvalue()
    except SystemExit as exc:
        return exc.code, buf.getvalue()


# ----------------------------------------------------------------------
# Tests
# ----------------------------------------------------------------------
def _fresh_storage_manager():
    """Build a storage manager with a fully seeded catalogue.

    Returns (manager, agent_id, skill_id) for asset-type tests.
    """
    db.init_schema(DB_PATH)
    with db.get_connection(DB_PATH) as conn:
        agent_id, skill_id = _seed(conn)
    return storage_mgr.StorageManager(DB_PATH), agent_id, skill_id


class _FakeProc:
    def __init__(self, rc=0):
        self.returncode = rc


def _fake_run(cmd, **kwargs):
    """Probe the rclone invocation without touching the network.

    Simulates a successful streamed download by materializing the exact
    destination file the download would have produced.
    """
    call_log.append(cmd)
    dest = Path(cmd[-1])
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"\0" * 4096)
    return _FakeProc()


def test_pin_downloads_and_evicts_physical_file():
    """pin_to_cache streams via rclone copyto; evict lru unlinks the file."""
    global call_log
    call_log = []
    m, _, _ = _fresh_storage_manager()

    with db.get_connection(DB_PATH) as conn:
        cur = conn.execute(
            "INSERT INTO ai_models (name, format, size_bytes, checksum, "
            "model_path, drive_id, local_status) VALUES (?, 'GGUF', 4096, "
            "'a' * 16, 'models/test-gguf.gguf', ?, 'Not Cached')",
            (AI_MODEL_NAME, 1),
        )
        conn.commit()
        model_id = int(cur.lastrowid)

    assert m.asset_local_status(
        storage_mgr.ASSET_TYPE_AI_MODEL, model_id
    ) == "Not Cached"

    # 1. Pin: the rclone download path must be triggered.
    # _find_rclone is patched too so the test does not depend on rclone
    # being installed on the machine that runs it.
    with mock.patch.object(storage_mgr.rclone_mod, "_find_rclone",
                           return_value="rclone"), \
            mock.patch.object(storage_mgr.subprocess, "run",
                              side_effect=_fake_run) as run_mock:
        block_id = m.pin_to_cache(model_id, storage_mgr.ASSET_TYPE_AI_MODEL)

    assert run_mock.call_count == 1, "download (rclone copyto) must be called"
    cmd = call_log[0]
    assert cmd[1] == "copyto", f"expected rclone copyto, got {cmd!r}"
    assert "--" in cmd and "test-gguf.gguf" in cmd[-2], f"source wrong: {cmd!r}"
    expected_target = Path(CACHE_DIR) / "ai_model" / str(model_id) / \
        "test-gguf.gguf"
    # Download goes to a .tmp file first (atomic write), then renamed.
    assert cmd[-1] == str(expected_target) + ".tmp", f"dest wrong: {cmd[-1]!r}"

    # The file must exist after the (mocked) download.
    disk_file = expected_target
    assert disk_file.exists(), "download target was not created"
    assert disk_file.stat().st_size == 4096

    # 2. Status and bookkeeping.
    assert m.asset_local_status(
        storage_mgr.ASSET_TYPE_AI_MODEL, model_id
    ) == "Cached"
    assert m.asset_is_cached(
        storage_mgr.ASSET_TYPE_AI_MODEL, model_id
    ) is True
    assert m.cache_block_count(
        storage_mgr.ASSET_TYPE_AI_MODEL, model_id
    ) == 1
    stats = m.cache_stats(storage_mgr.ASSET_TYPE_AI_MODEL)
    assert stats == (4096, 1, 1), stats
    integrity = m.verify_integrity(model_id, storage_mgr.ASSET_TYPE_AI_MODEL)
    assert integrity["exists"] is True
    assert integrity["cached_blocks"] == 1
    assert integrity["integrity_ok"] is True

    # 3. Deduplication: a second pin with the file on disk must not call
    # rclone and must return the same block id.
    with mock.patch.object(storage_mgr.subprocess, "run",
                           side_effect=_fake_run) as run_mock2:
        block2 = m.pin_to_cache(model_id, storage_mgr.ASSET_TYPE_AI_MODEL)
    assert run_mock2.call_count == 0
    assert block2 == block_id

    # 4. Evict: the app-owned cache file is physically deleted.
    with mock.patch.object(storage_mgr.subprocess, "run",
                           side_effect=_fake_run) as run_mock3:
        evicted = m.evict_lru(storage_mgr.ASSET_TYPE_AI_MODEL)

    assert evicted == 1
    assert not disk_file.exists(), "eviction must delete the cached file"
    assert m.asset_local_status(
        storage_mgr.ASSET_TYPE_AI_MODEL, model_id
    ) == "Not Cached"
    assert m.asset_is_cached(
        storage_mgr.ASSET_TYPE_AI_MODEL, model_id
    ) is False
    assert m.cache_block_count(
        storage_mgr.ASSET_TYPE_AI_MODEL, model_id
    ) == 0
    stats = m.cache_stats(storage_mgr.ASSET_TYPE_AI_MODEL)
    assert stats == (0, 0, 0), stats

    with db.get_connection(DB_PATH) as conn:
        n_blocks = conn.execute(
            "SELECT COUNT(*) FROM cache_blocks WHERE asset_type = ? "
            "AND asset_id = ?", (storage_mgr.ASSET_TYPE_AI_MODEL, model_id)
        ).fetchone()[0]
        n_locations = conn.execute(
            "SELECT COUNT(*) FROM cache_locations "
            "WHERE asset_type = ? AND asset_id = ?",
            (storage_mgr.ASSET_TYPE_AI_MODEL, model_id),
        ).fetchone()[0]
    assert n_blocks == 0
    assert n_locations == 0

    # Asset types for the AI workspace (agents + skills).  Pins and
    # evictions use the same unified code paths as models.
    call_log = []

    def _stub_agent_download(source, dest, max_bytes=None):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"{agent manifest}")
        call_log.append((source, dest))

    with mock.patch.object(storage_mgr.StorageManager, "_download",
                           side_effect=_stub_agent_download):
        manager, agent_id, skill_id = _fresh_storage_manager()
    m = manager

    call_log = []

    def _stub_agent_download(source, dest, max_bytes=None):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"{agent manifest}")
        call_log.append((source, dest))

    # 5. Pin an AI agent (manifest file) and a skill (directory).  Both
    #    pin paths are mocked so no network is touched; the stub files
    #    are what the cache bookkeeping sees.
    with mock.patch.object(storage_mgr.StorageManager, "_download",
                           side_effect=_stub_agent_download):
        m, agent_id, skill_id = _fresh_storage_manager()

        agent_block = m.pin_to_cache(agent_id,
                                     storage_mgr.ASSET_TYPE_AI_AGENT)
        skill_block = m.pin_to_cache(skill_id,
                                     storage_mgr.ASSET_TYPE_SKILL)
        assert agent_block > 0
        assert skill_block > 0
        assert m.asset_local_status(storage_mgr.ASSET_TYPE_AI_AGENT,
                                    agent_id) == "Cached"
        assert m.asset_local_status(storage_mgr.ASSET_TYPE_SKILL,
                                    skill_id) == "Cached"
        assert m.cache_block_count(storage_mgr.ASSET_TYPE_AI_AGENT,
                                    agent_id) == 1
        assert m.cache_block_count(storage_mgr.ASSET_TYPE_SKILL,
                                    skill_id) == 1

        # 6. Evict an agent: the app-owned cache file is physically
        #    deleted before the catalogue rows are cleaned up.
        evicted = m.evict_lru(storage_mgr.ASSET_TYPE_AI_AGENT)
        assert evicted == 1
        assert m.asset_is_cached(storage_mgr.ASSET_TYPE_AI_AGENT,
                                  agent_id) is False
        assert m.cache_block_count(storage_mgr.ASSET_TYPE_AI_AGENT,
                                    agent_id) == 0

        print("test_agent_and_skill_pin_evict ... OK")


def test_cli_model_flow():
    """End-to-end CLI model add / list / pin against the scratch DB."""
    code, out = _run_cli(["model", "add", AI_MODEL_NAME, "GGUF", "4096",
                          "b" * 16])
    assert code == 0, f"model add failed: {out}"
    assert "model_id" in out

    code, out = _run_cli(["model", "list"])
    assert code == 0, f"model list failed: {out}"
    assert AI_MODEL_NAME in out
    assert "GGUF" in out
    assert "Not Cached" in out

    # Pin end-to-end without touching the network: the download step is
    # stubbed but still materializes the cached file, so the full
    # cache-bookkeeping path is exercised exactly as the real pin would.
    db.init_schema(DB_PATH)
    # A pin needs a recorded cloud source; the CLI "model add" does not set
    # one, and the manager now refuses to invent it.
    code, out = _run_cli(["model", "pin", AI_MODEL_NAME])
    assert code != 0, "pin without a recorded source must be refused"
    with db.get_connection(DB_PATH) as conn:
        conn.execute("UPDATE ai_models SET model_path = ? WHERE name = ?",
                     ("gdrive_main:/AI/models/test-gguf.gguf", AI_MODEL_NAME))
        conn.commit()

    call_log = []

    def _stub_download(source, dest, max_bytes=None):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\0" * 4096)
        call_log.append((source, dest))

    with mock.patch.object(
        storage_mgr.StorageManager, "_download", side_effect=_stub_download
    ):
        code, out = _run_cli(["model", "pin", AI_MODEL_NAME])
    assert code == 0, f"model pin failed: {out}"
    assert "local_status=Cached" in out
    assert call_log, "download step should have been triggered"
    # _download is called with a .tmp file; the final file has no .tmp suffix.
    assert call_log[0][1].name == "test-gguf.gguf.tmp"

    m = storage_mgr.StorageManager(DB_PATH)
    with db.get_connection(DB_PATH) as conn:
        model_id = conn.execute(
            "SELECT model_id FROM ai_models WHERE name = ?", (AI_MODEL_NAME,)
        ).fetchone()["model_id"]
    assert m.asset_local_status(
        storage_mgr.ASSET_TYPE_AI_MODEL, model_id
    ) == "Cached"
    # The cache file must exist on disk for the pinned model.
    assert (Path(CACHE_DIR) / "ai_model" / str(model_id) / "test-gguf.gguf").exists()

    code, out = _run_cli(["model", "pin", "no-such-model"])
    assert code != 0, "pin should fail for unknown model"

    print("test_cli_model_flow ... OK")


def test_cli_rejects_bad_input():
    code, out = _run_cli(["model", "add", "bad", "GGUF",
                          "not-a-number", "abc"])
    assert code != 0, "non-integer size must be rejected"
    print("test_cli_rejects_bad_input ... OK")


# Eviction safety regressions live in tests/test_cache_safety.py


if __name__ == "__main__":
    try:
        test_pin_downloads_and_evicts_physical_file()
        test_cli_model_flow()
        test_cli_rejects_bad_input()
        print("\nALL AI TESTS PASSED")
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
            os.rmdir(CACHE_DIR)
        except OSError:
            pass
        try:
            os.rmdir(TMP)
        except OSError:
            pass
