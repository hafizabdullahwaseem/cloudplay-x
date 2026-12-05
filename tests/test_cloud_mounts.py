"""Phase 5.3 mount supervisor tests.

Most tests use FAKE ``rclone`` and ``fusermount3`` executables plus a fake mount
table (no FUSE, no network) so failure modes can be driven deterministically.
``test_real_fuse_*`` at the bottom uses the real rclone + FUSE and is skipped
when either is unavailable.
"""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from src.core.cloud import CloudError, CloudManager
from src.core.cloud import mounts as M
from src.db import database as db

FAKE_RCLONE = r'''#!{py}
import json, os, sys, time, signal
a = sys.argv[1:]
cmd = next((x for x in a if not x.startswith("-")), "")
MT = os.environ["FAKE_MOUNTS"]
def table():
    try:
        return [l for l in open(MT).read().splitlines() if l]
    except OSError:
        return []
if cmd == "version":
    print("rclone v1.60.1-fake"); sys.exit(0)
if cmd == "lsjson":
    print(json.dumps({{"IsDir": True, "Name": "x"}} if "--stat" in a else [])); sys.exit(0)
if cmd == "mount":
    i = a.index("mount"); path = a[i + 2]
    if os.path.exists(os.environ["FAKE_DIR"] + "/fail"):
        sys.stderr.write("fusermount3: command not found (fake failure)\n"); sys.exit(1)
    line = "fake-remote:x " + path + " fuse.rclone rw 0 0"
    open(MT, "a").write(line + "\n")
    def bye(*_):
        open(MT, "w").write("\n".join(l for l in table() if l != line) + "\n"); sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
    while line in table():
        time.sleep(0.1)
    sys.exit(0)
sys.exit(0)
'''

FAKE_FUSERMOUNT = r'''#!{py}
import os, sys
a = [x for x in sys.argv[1:] if not x.startswith("-")]
MT = os.environ["FAKE_MOUNTS"]
if os.path.exists(os.environ["FAKE_DIR"] + "/busy"):
    sys.stderr.write("fusermount3: failed to unmount " + a[0] + ": Device or resource busy\n"); sys.exit(1)
lines = [l for l in open(MT).read().splitlines() if l and l.split()[1] != a[0]]
open(MT, "w").write("\n".join(lines) + ("\n" if lines else ""))
'''


class FX:
    pass


@pytest.fixture
def fx(tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    bind = tmp_path / "bin"; bind.mkdir()
    fakedir = tmp_path / "fake"; fakedir.mkdir()
    table = tmp_path / "mounts"; table.write_text("")
    for name, body in (("rclone", FAKE_RCLONE), ("fusermount3", FAKE_FUSERMOUNT)):
        p = bind / name
        p.write_text(body.replace("{py}", sys.executable).replace("{{", "{").replace("}}", "}"))
        p.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bind}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_MOUNTS", str(table))
    monkeypatch.setenv("FAKE_DIR", str(fakedir))
    monkeypatch.setenv("RCLONE_CONFIG", str(home / "rclone.conf"))
    monkeypatch.setattr(M, "PROC_MOUNTS", str(table))
    monkeypatch.setattr(M, "fuse_status", lambda: {"ok": True, "fusermount": str(bind / "fusermount3"),
                                                   "message": "FUSE 3 is available.", "details": []})
    monkeypatch.setattr(M, "BACKOFF_S", (0.2, 0.2, 0.2))
    dbp = str(tmp_path / "t.db"); db.init_schema(dbp)
    cache = tmp_path / "work" / "cache"
    mgrs = []

    def new_mgr():
        m = CloudManager(dbp, cache)
        m.mounts.verify_timeout = 6
        m.mounts.poll_s = 0.2
        mgrs.append(m)
        return m
    f = FX()
    f.mgr = new_mgr(); f.new_mgr = new_mgr
    f.home, f.table, f.fakedir, f.dbp, f.cache, f.tmp = home, table, fakedir, dbp, cache, tmp_path
    with db.get_connection(dbp) as c:
        f.aid = c.execute("INSERT INTO cloud_accounts (name, provider, remote_path, remote_name, managed, state, is_default) "
                          "VALUES ('Fake', 'webdav', 'fake1:', 'fake1', 0, 'active', 1)").lastrowid
        c.commit()
    f.path = lambda n="a": str(home / "CloudPlayX" / n)
    f.lines = lambda: [l for l in table.read_text().splitlines() if l]
    yield f
    for m in mgrs:
        m.mounts._stop = True; m.mounts._wake.set()
        for p in list(m.mounts._procs.values()):
            try:
                p.kill(); p.wait(3)
            except Exception:       # noqa: BLE001
                pass
    with db.get_connection(dbp) as c:                       # adopted processes
        for r in c.execute("SELECT pid, pid_start, mount_path FROM virtual_drives WHERE pid IS NOT NULL"):
            if M.is_our_process(r[0], r[1], r[2]):
                try:
                    os.kill(r[0], signal.SIGKILL)
                except OSError:
                    pass


def drive_row(f, did):
    with db.get_connection(f.dbp) as c:
        return dict(c.execute("SELECT * FROM virtual_drives WHERE drive_id=?", (did,)).fetchone())


def mount(f, name="a", **kw):
    body = {"account_id": f.aid, "mount_path": f.path(name), "name": name.upper()}
    body.update(kw)
    return f.mgr.mount(body)


def wait_for(cond, timeout=10, step=0.1):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(step)
    return False


# ------------------------------------------------------------- mounting
def test_mount_success_is_verified_and_conservative_by_default(fx):
    d = mount(fx)
    assert d["status"] == "mounted" and d["mounted_live"] is True and d["managed"] is True
    assert f"{fx.path()} fuse.rclone" in fx.table.read_text()
    row = drive_row(fx, d["drive_id"])
    assert row["pid"] and row["pid_start"] and row["managed"] == 1
    argv = M.cmdline(row["pid"])
    assert "--read-only" in argv and argv[argv.index("--vfs-cache-mode") + 1] == "off"
    assert argv[argv.index("--vfs-cache-max-size") + 1] == "1G" and "--ask-password=false" in argv
    assert Path(fx.path()).is_dir() and oct(Path(fx.path()).stat().st_mode & 0o777) == "0o700"
    assert fx.mgr.mounts.status_info() == {"running": True, "managed_mounts": 1}


def test_read_write_requires_a_write_capable_cache_mode(fx):
    with pytest.raises(CloudError) as e:
        mount(fx, options={"read_only": False, "vfs_cache_mode": "off"})
    assert e.value.status == 400 and fx.lines() == []
    d = mount(fx, options={"read_only": False, "vfs_cache_mode": "writes"})
    assert "--read-only" not in M.cmdline(drive_row(fx, d["drive_id"])["pid"])


def test_mount_failure_is_reported_with_cleanup(fx):
    (fx.fakedir / "fail").write_text("")
    with pytest.raises(CloudError) as e:
        mount(fx)
    assert e.value.status == 502 and e.value.code == "mount_failed"
    assert "fuse3" in str(e.value).lower() or "exited" in str(e.value)
    rows = drive_row(fx, 1)
    assert rows["status"] == "error" and rows["pid"] is None and rows["last_error"]
    assert fx.lines() == [] and fx.mgr.mounts._procs == {}


@pytest.mark.parametrize("make", [
    lambda f: "relative/dir",
    lambda f: "/etc/cloudplayx-test",
    lambda f: str(f.home),                                   # the home folder itself
    lambda f: str(f.home / ".hidden" / "x"),                 # hidden top-level folder
    lambda f: str(f.home / "CloudPlayX" / ".." / ".." / "x"),
    lambda f: str(f.cache / "cloud"),                        # protected cache dir
    lambda f: "/",
])
def test_invalid_mount_paths_are_refused_before_anything_starts(fx, make):
    p = make(fx)
    chk = fx.mgr.mount_check({"account_id": fx.aid, "mount_path": p})
    assert chk["ok"] is False and any(not c["ok"] for c in chk["checks"])
    with pytest.raises(CloudError) as e:
        fx.mgr.mount({"account_id": fx.aid, "mount_path": p})
    assert e.value.status == 422 and e.value.code == "preflight_failed"
    assert fx.lines() == [] and not Path("/etc/cloudplayx-test").exists()


def test_symlink_and_nonempty_and_file_paths_refused(fx):
    real = fx.home / "real"; real.mkdir()
    (fx.home / "lnk").symlink_to(real)
    (fx.home / "full").mkdir(); (fx.home / "full" / "keep.txt").write_text("mine")
    (fx.home / "afile").write_text("x")
    for p in (fx.home / "lnk", fx.home / "lnk" / "sub", fx.home / "full", fx.home / "afile"):
        with pytest.raises(CloudError) as e:
            fx.mgr.mount({"account_id": fx.aid, "mount_path": str(p)})
        assert e.value.status == 422, p
    assert (fx.home / "full" / "keep.txt").read_text() == "mine" and list(real.iterdir()) == []


def test_existing_mount_detected_and_never_touched(fx):
    fx.table.write_text(f"other-remote: {fx.path('busy')} fuse.sshfs rw 0 0\n")
    Path(fx.path("busy")).mkdir(parents=True)
    with pytest.raises(CloudError) as e:
        mount(fx, "busy")
    assert e.value.status == 422
    ids = {c["id"]: c for c in e.value.extra["checks"]} if hasattr(e.value, "extra") else {}
    assert fx.table.read_text().count("other-remote") == 1                    # untouched
    chk = fx.mgr.mount_check({"account_id": fx.aid, "mount_path": fx.path("busy")})
    assert chk["ok"] is False
    # a path *inside* somebody else's mount is refused too
    with pytest.raises(CloudError):
        fx.mgr.mount({"account_id": fx.aid, "mount_path": fx.path("busy") + "/inner"})
    assert [l for l in fx.lines() if "fake-remote" in l] == []


def test_same_remote_folder_cannot_be_mounted_twice(fx):
    mount(fx, "a")
    with pytest.raises(CloudError) as e:
        mount(fx, "b")
    assert e.value.status == 422
    assert any(c["id"] == "no_duplicate" and not c["ok"] for c in e.value.payload()["checks"])
    assert len(fx.lines()) == 1
    # a different sub-folder is a different mount; overlapping paths are not allowed
    d2 = fx.mgr.mount({"account_id": fx.aid, "mount_path": fx.path("c"), "remote_subpath": "Sub"})
    assert d2["status"] == "mounted"
    with pytest.raises(CloudError):
        fx.mgr.mount({"account_id": fx.aid, "mount_path": fx.path("a") + "/deeper", "remote_subpath": "Other"})


def test_mounting_unknown_or_pending_account_refused(fx):
    with pytest.raises(CloudError) as e:
        fx.mgr.mount({"account_id": 4242, "mount_path": fx.path()})
    assert e.value.status == 404
    with db.get_connection(fx.dbp) as c:
        c.execute("UPDATE cloud_accounts SET state='pending'"); c.commit()
    with pytest.raises(CloudError) as e:
        mount(fx)
    assert e.value.status == 409


# ------------------------------------------------------------ unmounting
def test_unmount_success_stops_only_our_process(fx):
    d = mount(fx)
    pid = drive_row(fx, d["drive_id"])["pid"]
    chk = fx.mgr.mounts.unmount_check(d["drive_id"])
    assert chk["managed"] and chk["active"]
    fx.mgr.mounts.unmount(d["drive_id"])
    r = drive_row(fx, d["drive_id"])
    assert r["status"] == "unmounted" and r["pid"] is None and fx.lines() == []
    assert wait_for(lambda: not M.pid_alive(pid))
    fx.mgr.mounts.unmount(d["drive_id"])                      # idempotent on an unmounted record


def test_unmount_busy_keeps_drive_mounted_and_explains(fx):
    d = mount(fx)
    (fx.fakedir / "busy").write_text("")
    with pytest.raises(CloudError) as e:
        fx.mgr.mounts.unmount(d["drive_id"])
    assert e.value.status == 409 and e.value.code == "busy" and len(e.value.payload()["howto"]) >= 2
    r = drive_row(fx, d["drive_id"])
    assert r["status"] == "mounted" and len(fx.lines()) == 1 and M.pid_alive(r["pid"])
    (fx.fakedir / "busy").unlink()
    fx.mgr.mounts.unmount(d["drive_id"])
    assert drive_row(fx, d["drive_id"])["status"] == "unmounted"


def test_unmanaged_drive_cannot_be_unmounted_or_removed_by_us(fx):
    with db.get_connection(fx.dbp) as c:
        did = c.execute("INSERT INTO virtual_drives (account_id, name, mount_path, remote_path, status, managed) "
                        "VALUES (?, 'old', ?, 'fake1:', 'mounted', 0)", (fx.aid, fx.path("old"))).lastrowid
        c.commit()
    fx.table.write_text(f"x {fx.path('old')} fuse.rclone rw 0 0\n")
    assert fx.mgr.mounts.unmount_check(did)["safe"] is False
    with pytest.raises(CloudError):
        fx.mgr.mounts.unmount(did)
    assert len(fx.lines()) == 1


def test_remove_drive_record_requires_unmount_and_keeps_local_folder(fx):
    d = mount(fx)
    with pytest.raises(CloudError) as e:
        fx.mgr.delete_drive(d["drive_id"])
    assert e.value.status == 409
    fx.mgr.mounts.unmount(d["drive_id"])
    assert fx.mgr.delete_drive(d["drive_id"]) == {"ok": True}
    assert Path(fx.path()).is_dir()


# ------------------------------------------------- restart / stale / adopt
def test_restart_adopts_a_live_mount_and_can_unmount_it(fx):
    d = mount(fx)
    did = d["drive_id"]
    old = fx.mgr.mounts
    proc = old._procs[did]
    reaper = threading.Thread(target=proc.wait, daemon=True); reaper.start()     # a real parent would be init
    old._stop = True; old._wake.set()                                           # "app exits" without unmounting
    m2 = fx.new_mgr()
    m2.mounts.recover()
    r = drive_row(fx, did)
    assert r["status"] == "mounted" and m2.mounts._owned(r) and m2.mounts.status_info()["running"]
    m2.mounts.unmount(did)
    assert drive_row(fx, did)["status"] == "unmounted" and wait_for(lambda: not M.pid_alive(proc.pid))


def test_restart_cleans_stale_mount_of_dead_process(fx):
    d = mount(fx)
    did = d["drive_id"]
    proc = fx.mgr.mounts._procs[did]
    fx.mgr.mounts._stop = True; fx.mgr.mounts._wake.set()
    proc.kill(); proc.wait()
    assert len(fx.lines()) == 1                                                  # stale endpoint left behind
    fx.new_mgr().mounts.recover()
    r = drive_row(fx, did)
    assert fx.lines() == [] and r["status"] == "unmounted" and r["pid"] is None
    assert "leftover" in r["last_error"].lower()


def test_restart_resets_stale_records_and_never_kills_unrelated_processes(fx):
    decoy = subprocess.Popen(["sleep", "60"])
    try:
        with db.get_connection(fx.dbp) as c:
            did = c.execute("INSERT INTO virtual_drives (account_id, name, mount_path, remote_path, status, managed, pid, pid_start) "
                            "VALUES (?, 'ghost', ?, 'fake1:', 'mounted', 1, ?, '1')",
                            (fx.aid, fx.path("ghost"), decoy.pid)).lastrowid
            c.commit()
        fx.new_mgr().mounts.recover()
        assert drive_row(fx, did)["status"] == "unmounted"
        assert decoy.poll() is None                                              # decoy survived
        assert M.is_our_process(decoy.pid, M.start_ticks(decoy.pid), fx.path("ghost")) is False
        # even a matching start time must not make an unrelated argv "ours"
        assert M.is_our_process(decoy.pid, M.start_ticks(decoy.pid), "sleep") is False
        # a foreign mount at an unmanaged location is never unmounted
        fx.table.write_text(f"x /mnt/foreign fuse.sshfs rw 0 0\n")
        fx.new_mgr().mounts.recover()
        assert "foreign" in fx.table.read_text()
    finally:
        decoy.kill(); decoy.wait()


def test_auto_mount_on_start_only_for_flagged_drives(fx):
    a = mount(fx, "a", options={"auto_mount": True}); b = mount(fx, "b", remote_subpath="B")
    for d in (a, b):
        fx.mgr.mounts.unmount(d["drive_id"])
    assert fx.lines() == []
    fx.new_mgr().mounts.auto_mount_all()
    assert drive_row(fx, a["drive_id"])["status"] == "mounted"
    assert drive_row(fx, b["drive_id"])["status"] == "unmounted"


# ------------------------------------------------------------ reconnect
def test_unexpected_termination_reconnects_automatically(fx):
    d = mount(fx)
    did = d["drive_id"]
    old_pid = drive_row(fx, did)["pid"]
    fx.mgr.mounts._procs[did].kill()                                             # rclone crashes
    assert wait_for(lambda: drive_row(fx, did)["pid"] not in (None, old_pid) and
                    drive_row(fx, did)["status"] == "mounted", timeout=15)
    assert len(fx.lines()) == 1
    assert any("stopped unexpectedly" in e["message"] for e in fx.mgr.diagnostics()["events"])


def test_reconnect_gives_up_after_three_attempts_and_manual_reconnect_works(fx):
    d = mount(fx)
    did = d["drive_id"]
    (fx.fakedir / "fail").write_text("")
    fx.mgr.mounts._procs[did].kill()
    assert wait_for(lambda: "gave up" in (drive_row(fx, did)["last_error"] or ""), timeout=20)
    assert drive_row(fx, did)["status"] == "error"
    (fx.fakedir / "fail").unlink()
    fx.mgr.mounts.reconnect(did)
    assert drive_row(fx, did)["status"] == "mounted" and len(fx.lines()) == 1


def test_external_unmount_is_noticed_not_fought(fx):
    d = mount(fx)
    did = d["drive_id"]
    subprocess.run([M.fuse_status()["fusermount"], "-u", fx.path()], check=True)  # user unmounts it themselves
    assert wait_for(lambda: drive_row(fx, did)["status"] == "unmounted", timeout=10)
    assert "outside" in drive_row(fx, did)["last_error"]
    assert fx.lines() == []


def test_monitor_idle_when_nothing_is_mounted(fx):
    d = mount(fx)
    fx.mgr.mounts.unmount(d["drive_id"])
    time.sleep(0.6)
    assert fx.mgr.mounts._wake.is_set() is False                                # parked on the event, not polling


# ------------------------------------------------------------- shutdown
def test_shutdown_unmounts_by_default_and_can_be_told_not_to(fx):
    d = mount(fx)
    fx.mgr.shutdown()
    assert drive_row(fx, d["drive_id"])["status"] == "unmounted" and fx.lines() == []
    m = fx.new_mgr()
    m.set_settings({"unmount_on_exit": False})
    d2 = m.mount({"account_id": fx.aid, "mount_path": fx.path("keep"), "name": "k"})
    m.shutdown()
    assert drive_row(fx, d2["drive_id"])["status"] == "mounted" and len(fx.lines()) == 1


def test_shutdown_reports_busy_drive_instead_of_killing_it(fx):
    d = mount(fx)
    (fx.fakedir / "busy").write_text("")
    fx.mgr.shutdown()
    r = drive_row(fx, d["drive_id"])
    assert r["status"] == "mounted" and M.pid_alive(r["pid"])
    assert any("left mounted at exit" in e["message"] for e in fx.new_mgr().diagnostics()["events"])


# ------------------------------------------------- source-level guarantees
def test_mount_supervisor_never_uses_shell_or_broad_kill():
    src = Path(M.__file__).read_text()
    assert "shell=True" not in src and "os.system" not in src
    assert "pkill" not in src and "killall" not in src
    for line in src.splitlines():
        if "os.kill(" in line:
            assert "pid_pid" not in line


# ----------------------------------------------------------- REAL FUSE
def _real_fuse_ok():
    if not shutil.which("rclone") or not (shutil.which("fusermount3") or shutil.which("fusermount")):
        return False
    return os.access("/dev/fuse", os.R_OK | os.W_OK)


@pytest.mark.skipif(not _real_fuse_ok(), reason="real rclone + usable FUSE not available")
def test_real_fuse_mount_list_busy_unmount(tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    conf = home / "rclone.conf"
    monkeypatch.setenv("HOME", str(home)); monkeypatch.setenv("RCLONE_CONFIG", str(conf))
    src = tmp_path / "src"; (src / "Docs").mkdir(parents=True); (src / "Docs" / "a.txt").write_text("hi")
    subprocess.run(["rclone", "config", "create", "loc", "alias", f"remote={src}"], check=True, capture_output=True)
    dbp = str(tmp_path / "t.db"); db.init_schema(dbp)
    with db.get_connection(dbp) as c:
        aid = c.execute("INSERT INTO cloud_accounts (name, provider, remote_path, remote_name, managed, state) "
                        "VALUES ('L', 'alias', 'loc:', 'loc', 0, 'active')").lastrowid
        c.commit()
    mgr = CloudManager(dbp, tmp_path / "work" / "cache")
    mgr.mounts.verify_timeout = 20
    path = str(home / "CloudPlayX" / "loc")
    try:
        d = mgr.mount({"account_id": aid, "mount_path": path, "name": "Real"})
        assert d["status"] == "mounted" and d["mounted_live"]
        assert (Path(path) / "Docs" / "a.txt").read_text() == "hi"
        holder = subprocess.Popen(["sleep", "60"], cwd=Path(path) / "Docs")      # another process uses the drive
        try:
            chk = mgr.mounts.unmount_check(d["drive_id"])
            assert chk["safe"] is False and chk["open_files"]
            with pytest.raises(CloudError) as e:
                mgr.mounts.unmount(d["drive_id"])
            assert e.value.code == "busy"
            assert M.is_mounted(path)
        finally:
            holder.kill(); holder.wait()
        mgr.mounts.unmount(d["drive_id"])
        assert not M.is_mounted(path)
    finally:
        mgr.mounts._stop = True; mgr.mounts._wake.set()
        if M.is_mounted(path):
            subprocess.run(["fusermount3", "-uz", path], capture_output=True)
        for p in list(mgr.mounts._procs.values()):
            p.kill()
