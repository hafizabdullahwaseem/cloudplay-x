"""Runs the Node frontend tests when Node >= 18 is available (else skipped,
never reported as passed)."""
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_frontend_api_node_tests():
    files = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests" / "frontend").glob("*.mjs"))
    proc = subprocess.run(["node", "--test", *files], cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-2000:]
