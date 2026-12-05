"""Shared test setup.  Unit tests never call real rclone: remote size lookups
are mocked here by default and individual tests override them.

NOTE: src.* is imported lazily inside the fixture on purpose.  src.db reads
CLOUDPLAY_DB at import time and each test module sets its own scratch path
first; importing here would bind the default to ./cloudplay.db.
"""
import pytest


@pytest.fixture(autouse=True)
def _mock_remote_size(monkeypatch):
    from src.core import storage_manager as sm
    monkeypatch.setattr(
        sm.StorageManager, "_remote_size",
        lambda self, source: {"size": 4096, "is_dir": False, "error": None})
    for name in (sm.ENV_BUDGET, sm.ENV_MIN_FREE, sm.ENV_ALLOW_UNKNOWN):
        monkeypatch.delenv(name, raising=False)
    # Tests must not depend on the host's real free space.
    monkeypatch.setattr(sm.shutil, "disk_usage",
                        lambda p: type("U", (), {"free": 100 * 1024 ** 3,
                                                 "total": 200 * 1024 ** 3,
                                                 "used": 100 * 1024 ** 3})())
