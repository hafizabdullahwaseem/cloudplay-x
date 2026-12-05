"""Chromium end-to-end test of the Cloud Storage page against the REAL backend,
real rclone and a LOCAL WebDAV server (no real cloud provider).  Skipped when
Playwright/Chromium or rclone are missing; the mount step also needs FUSE."""
import os
import re
import shutil
import socket
import subprocess
import time

import pytest

from tests.helpers import make_env, start_api

try:
    from playwright.sync_api import sync_playwright
except Exception:                                     # noqa: BLE001
    sync_playwright = None

pytestmark = pytest.mark.skipif(sync_playwright is None or shutil.which("rclone") is None,
                                reason="playwright/chromium or rclone not available")
PASSWORD = "Ui-Pass-5521-UNIQUE"
BAD = re.compile(r"\[object [A-Za-z]+\]|\bnull\b|\bundefined\b|NaN")


def _fuse_ok():
    return bool(shutil.which("fusermount3")) and os.access("/dev/fuse", os.R_OK | os.W_OK)


@pytest.fixture
def stack(tmp_path, monkeypatch):
    home = tmp_path / "home"; (home / ".config" / "rclone").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RCLONE_CONFIG", str(home / ".config" / "rclone" / "rclone.conf"))
    data = tmp_path / "dav"; (data / "Docs").mkdir(parents=True); (data / "Games").mkdir()
    (data / "Games" / "save.bin").write_bytes(b"\x01" * 50000)
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    dav = subprocess.Popen(["rclone", "serve", "webdav", str(data), "--addr", f"127.0.0.1:{port}", "--user", "alice",
                            "--pass", PASSWORD, "--dir-cache-time", "1ms"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close(); break
        except OSError:
            time.sleep(0.1)
    dbp, _, _ = make_env(tmp_path)
    cache = tmp_path / "work" / "cache"
    server = start_api(dbp, monkeypatch, cache)
    yield type("S", (), {"url": f"http://127.0.0.1:{server.server_address[1]}/#/cloud", "port": port, "home": home,
                         "cache": cache})
    server.shutdown(); server.server_close()
    from src.api import cloud_routes
    cloud_routes.shutdown()
    dav.terminate(); dav.wait(5)


def test_wizard_mount_browse_copy_in_chromium(stack):
    with sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page(viewport={"width": 1280, "height": 1500})
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        btn = lambda n: pg.get_by_role("button", name=n, exact=True)
        clean = lambda where: (not BAD.findall(pg.inner_text("body")), where)
        pg.goto(stack.url); pg.wait_for_timeout(1200)
        assert clean("start")[0], BAD.findall(pg.inner_text("body"))
        # --- wizard: provider -> details -> create -> test -> finish
        btn("Add Account").click(); pg.click("button.provider:has-text('WebDAV')"); btn("Next").click()
        pg.fill("#f-url", f"http://127.0.0.1:{stack.port}"); pg.fill("#f-user", "alice")
        pg.fill("#f-pass", PASSWORD); pg.fill("#f-vendor", "other"); pg.fill("#display-name", "UI Dav")
        assert not BAD.findall(pg.inner_text("body"))
        btn("Continue").click(); pg.wait_for_timeout(1500)
        btn("Next: Test Connection").click(); pg.wait_for_timeout(400)
        btn("Test Connection").click(); pg.wait_for_timeout(3000)
        assert PASSWORD not in pg.content()                                   # never echoed back into the page
        btn("Next").click(); pg.wait_for_timeout(500)
        pg.get_by_role("button", name="Finish").click(); pg.wait_for_timeout(1000)
        btn("Close").click(); pg.wait_for_timeout(1000)
        assert "UI Dav" in pg.inner_text("body") and "Connected" in pg.inner_text("body")
        assert not BAD.findall(pg.inner_text("body")), BAD.findall(pg.inner_text("body"))
        # --- browse + copy to cache (real transfer)
        pg.get_by_role("button", name="Games").click(); pg.wait_for_timeout(900)
        pg.locator("table input[type=checkbox]").first.check()
        pg.get_by_role("button", name=re.compile("Copy to local cache")).click(); pg.wait_for_timeout(3500)
        assert "Done" in pg.inner_text("body")
        assert (stack.cache / "cloud" / "UI_Dav" / "Games" / "save.bin").stat().st_size == 50000
        # --- mount wizard (only where FUSE works)
        if _fuse_ok():
            btn("Mount Drive").first.click(); pg.wait_for_timeout(500)
            for _ in range(2):
                btn("Next").click(); pg.wait_for_timeout(500)
            btn("Next").click(); pg.wait_for_timeout(400)
            btn("Review").click(); pg.wait_for_timeout(4000)
            btn("Mount").click(); pg.wait_for_timeout(6000)
            mp = stack.home / "CloudPlayX" / "UI-Dav"
            assert sorted(os.listdir(mp)) == ["Docs", "Games"]
            assert not BAD.findall(pg.inner_text("body")), BAD.findall(pg.inner_text("body"))
            btn("Unmount").click(); pg.wait_for_timeout(800)
            pg.get_by_role("button", name="Unmount").last.click(); pg.wait_for_timeout(3000)
            assert os.listdir(mp) == []
        assert errors == [], errors
        browser.close()
