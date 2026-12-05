"""install.sh (per-user installer) run for real against a temporary HOME."""
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "packaging" / "install.sh"


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    e = {k: v for k, v in os.environ.items() if not k.startswith(("XDG_", "CLOUDPLAY"))}
    e.update(HOME=str(home), PATH=os.environ["PATH"])
    return home, e


def run(args, e):
    return subprocess.run(["sh", str(SCRIPT), *args], env=e, capture_output=True, text=True, timeout=120)


def test_install_upgrade_uninstall_keep_data(env):
    home, e = env
    assert run([], e).returncode == 0
    assert run([], e).returncode == 0            # upgrade over an existing install
    cp = home / ".local/bin/cloudplay"
    assert cp.is_file()
    v = subprocess.run([str(cp), "version"], env=e, capture_output=True, text=True)
    assert "1.2.0" in v.stdout
    assert not list((home / ".local/share").glob("cloudplayx-app.new*"))   # no staging leftovers
    data = home / ".local/share/cloudplayx"
    data.mkdir(parents=True, exist_ok=True)
    (data / "cloudplay.db").write_text("precious")
    for _ in range(2):                            # idempotent
        assert run(["--uninstall"], e).returncode == 0
    assert (data / "cloudplay.db").read_text() == "precious"
    assert not cp.exists() and not (home / ".local/share/cloudplayx-app").exists()


def test_uninstall_leaves_foreign_files(env):
    home, e = env
    b = home / ".local/bin"
    b.mkdir(parents=True)
    (b / "cloudplay").write_text("#!/bin/sh\necho mine\n")
    assert run(["--uninstall"], e).returncode == 0
    assert (b / "cloudplay").read_text().endswith("mine\n")


def test_no_private_data_in_install_tree(env):
    home, e = env
    run([], e)
    app = home / ".local/share/cloudplayx-app"
    bad = [p for p in app.rglob("*") if p.suffix in (".db", ".pem", ".key") or p.name in ("rclone.conf", ".env", "instance.json")]
    assert not bad
