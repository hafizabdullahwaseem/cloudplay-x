"""Mount supervisor: real ``rclone mount`` / ``fusermount3 -u`` with verification.

Safety rules enforced here:
* only mounts recorded in our DB (``managed=1``) are ever touched;
* a process is signalled only after its identity (start time + argv containing
  the exact mount path) matches what we recorded - never by name, never a
  stranger's rclone;
* the UI state changes only after /proc/mounts confirms the result;
* no shell anywhere; arguments are arrays built from validated values.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from src.core import rclone
from src.core.redact import redact

from .errors import CloudError
from .util import int_in, now_iso, slug

PROC_MOUNTS = "/proc/self/mounts"
CACHE_MODES = ("off", "minimal", "writes", "full")
DEFAULT_OPTIONS = {"read_only": True, "vfs_cache_mode": "off", "vfs_cache_max_size": "1G",
                   "dir_cache_time_s": 300, "auto_mount": False, "reconnect": "auto"}
MAX_AUTO_RETRIES = 3
BACKOFF_S = (5, 15, 45)


# ---------------------------------------------------------------- helpers
def _decode(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def mount_table() -> dict:
    """``{mount_point: (source, fstype)}`` right now."""
    out = {}
    try:
        with open(PROC_MOUNTS, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                f = line.split()
                if len(f) >= 3:
                    out[_decode(f[1])] = (_decode(f[0]), f[2])
    except OSError:
        pass
    return out


def is_mounted(path) -> bool:
    return str(path) in mount_table()


def fuse_status() -> dict:
    fm = shutil.which("fusermount3") or shutil.which("fusermount")
    dev_exists = os.path.exists("/dev/fuse")
    dev_ok = dev_exists and os.access("/dev/fuse", os.R_OK | os.W_OK)
    try:
        kernel = "fuse" in Path("/proc/filesystems").read_text()
    except OSError:
        kernel = False
    details = [
        {"id": "fusermount", "ok": bool(fm),
         "message": f"fusermount found ({fm})" if fm else
         "FUSE 3 is not installed. Install the 'fuse3' package from your software centre."},
        {"id": "kernel", "ok": kernel,
         "message": "The kernel supports FUSE." if kernel else "The kernel does not list FUSE support."},
        {"id": "device", "ok": dev_ok,
         "message": "/dev/fuse is accessible." if dev_ok else
         ("/dev/fuse is missing." if not dev_exists else "/dev/fuse is not accessible to your user.")}]
    ok = all(d["ok"] for d in details)
    return {"ok": ok, "fusermount": fm,
            "message": "FUSE 3 is available." if ok else next(d["message"] for d in details if not d["ok"]),
            "details": details}


def start_ticks(pid):
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text()
        return raw.rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError, ValueError):
        return None


def cmdline(pid):
    try:
        return Path(f"/proc/{int(pid)}/cmdline").read_bytes().decode("utf-8", "replace").split("\0")[:-1]
    except OSError:
        return []


def is_our_process(pid, stored_start, mount_path) -> bool:
    """True only if *pid* is the very rclone mount we started for *mount_path*."""
    if not pid or not stored_start:
        return False
    if str(start_ticks(pid)) != str(stored_start):
        return False
    argv = cmdline(pid)
    return (len(argv) > 2 and _is_rclone_argv(argv)
            and "mount" in argv and str(mount_path) in argv)


def _is_rclone_argv(argv) -> bool:
    """rclone itself, or an interpreter running a script called rclone."""
    return any(os.path.basename(a) == "rclone" for a in argv[:2])


def pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def open_files(mount_path, limit=200) -> list:
    """Processes of this user holding files/cwd inside the mount (best effort)."""
    base = str(mount_path).rstrip("/")
    found, me = {}, os.getpid()
    try:
        pids = [p for p in os.listdir("/proc") if p.isdigit()][:3000]
    except OSError:
        return []
    for p in pids:
        pid = int(p)
        if pid == me:
            continue
        argv = None
        try:
            targets = [os.readlink(f"/proc/{p}/cwd")]
            for fd in os.listdir(f"/proc/{p}/fd"):
                try:
                    targets.append(os.readlink(f"/proc/{p}/fd/{fd}"))
                except OSError:
                    pass
        except OSError:
            continue
        if any(t == base or t.startswith(base + "/") for t in targets):
            argv = cmdline(pid)
            if argv and _is_rclone_argv(argv) and "mount" in argv and base in argv:
                continue                              # the mount process itself
            try:
                name = Path(f"/proc/{p}/comm").read_text().strip()
            except OSError:
                name = "unknown"
            found[pid] = name
            if len(found) >= limit:
                break
    return [{"pid": k, "name": v} for k, v in sorted(found.items())]


def normalize_options(opts, base=None) -> dict:
    cur = dict(DEFAULT_OPTIONS)
    cur.update(base or {})
    opts = opts or {}
    if not isinstance(opts, dict):
        raise CloudError("options must be an object.", code="invalid_options")
    unknown = set(opts) - set(DEFAULT_OPTIONS)
    if unknown:
        raise CloudError(f"Unknown mount option: {sorted(unknown)[0]}", code="invalid_options")
    cur.update(opts)
    for k in ("read_only", "auto_mount"):
        if not isinstance(cur[k], bool):
            raise CloudError(f"'{k}' must be true or false.", code="invalid_options")
    if cur["vfs_cache_mode"] not in CACHE_MODES:
        raise CloudError("VFS cache mode must be off, minimal, writes or full.", code="invalid_options")
    if not re.fullmatch(r"[1-9]\d{0,5}[MG]", str(cur["vfs_cache_max_size"])):
        raise CloudError("VFS cache maximum size must look like 512M or 2G.", code="invalid_options")
    cur["dir_cache_time_s"] = int_in(cur["dir_cache_time_s"], "Directory cache duration (seconds)", 5, 86400)
    if cur["reconnect"] not in ("auto", "manual"):
        raise CloudError("Reconnect must be auto or manual.", code="invalid_options")
    if not cur["read_only"] and cur["vfs_cache_mode"] not in ("writes", "full"):
        raise CloudError("Read/write mode needs VFS cache mode 'writes' or 'full' so files can be "
                         "written safely.", code="invalid_options")
    return cur


def build_mount_cmd(exe, spec, mount_path, opts, vfs_dir) -> list:
    cmd = [exe, "--ask-password=false", "mount", spec, str(mount_path),
           "--vfs-cache-mode", opts["vfs_cache_mode"],
           "--dir-cache-time", f"{int(opts['dir_cache_time_s'])}s",
           "--buffer-size", "8M",
           "--vfs-cache-max-size", opts["vfs_cache_max_size"],
           "--vfs-cache-max-age", "1h",
           "--cache-dir", str(vfs_dir),
           "--low-level-retries", "5", "--retries", "3",
           "--timeout", "30s", "--contimeout", "15s", "--log-level", "NOTICE"]
    if opts["read_only"]:
        cmd.append("--read-only")
    return cmd


# ------------------------------------------------------------ path rules
def mount_roots():
    home = Path(os.path.expanduser("~"))
    roots = [("home", home)]
    user = os.environ.get("USER") or ""
    for extra in (Path("/mnt"), Path("/media") / user if user else None):
        if extra:
            roots.append((str(extra), extra))
    return roots


def check_mount_path(raw, *, protected=(), managed_paths=()):
    """Validate a local mount directory.  Returns ``(resolved|None, checks)``."""
    checks = []

    def add(cid, ok, msg, sev=None):
        checks.append({"id": cid, "ok": ok, "severity": sev or ("info" if ok else "error"), "message": msg})
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        add("path_valid", False, "Choose a local folder for the drive.")
        return None, checks
    p = os.path.abspath(os.path.expanduser(raw.strip()))
    home = os.path.abspath(os.path.expanduser("~"))
    rel_root = None
    for label, root in mount_roots():
        r = os.path.abspath(str(root))
        if p != r and p.startswith(r + "/"):
            rel_root = (label, r)
            break
    if rel_root is None:
        add("path_valid", False, "The drive folder must be inside your home folder (or /mnt, /media/<you>), "
                                 "not the folder itself.")
        return None, checks
    if rel_root[0] == "home" and os.path.relpath(p, home).split("/")[0].startswith("."):
        add("path_valid", False, "Hidden folders (such as .config or .ssh) cannot be used. "
                                 "Pick a normal folder like ~/CloudPlayX/drive.")
        return None, checks
    if os.path.realpath(p) != p:
        add("path_valid", False, "That path contains a symbolic link. Choose the real folder instead.")
        return None, checks
    for prot in protected:
        q = os.path.abspath(str(prot))
        if p == q or p.startswith(q + "/") or q.startswith(p + "/"):
            add("path_valid", False, "That folder overlaps CLOUDPLAY X's own data or cache folder.")
            return None, checks
    for other in managed_paths:
        if p == other or p.startswith(other + "/") or other.startswith(p + "/"):
            add("no_duplicate", False, "Another CLOUDPLAY X drive already uses or overlaps this folder.")
            return None, checks
    add("path_valid", True, "Folder location is allowed.")
    table = mount_table()
    nested = next((t for t in table if t != "/" and (p == t or p.startswith(t.rstrip("/") + "/"))
                   and t not in ("/home",) and table[t][1].startswith("fuse")), None)
    if p in table:
        add("not_mounted", False, "Something is already mounted on this folder.")
        return None, checks
    if nested:
        add("not_mounted", False, "This folder is inside another mounted drive.")
        return None, checks
    add("not_mounted", True, "Nothing is mounted there yet.")
    if os.path.lexists(p):
        if not os.path.isdir(p):
            add("path_empty", False, "That path exists and is not a folder.")
            return None, checks
        try:
            empty = not any(os.scandir(p))
        except OSError:
            add("path_writable", False, "That folder cannot be read.")
            return None, checks
        add("path_empty", empty, "The folder is empty." if empty else
            "The folder is not empty. Mounting would hide its files; choose an empty folder.")
        w = os.access(p, os.W_OK | os.X_OK)
        add("path_writable", w, "You can use this folder." if w else "You do not have permission to use this folder.")
        if not (empty and w):
            return None, checks
    else:
        anc = os.path.dirname(p)
        while not os.path.lexists(anc):
            anc = os.path.dirname(anc)
        w = os.path.isdir(anc) and os.access(anc, os.W_OK | os.X_OK) and os.path.realpath(anc) == anc
        add("path_empty", True, "The folder will be created.")
        add("path_writable", w, "The folder can be created." if w else "The folder cannot be created here.")
        if not w:
            return None, checks
    return p, checks


# -------------------------------------------------------------- supervisor
class MountSupervisor:
    def __init__(self, mgr):
        self.mgr = mgr
        self.verify_timeout = float(os.environ.get("CLOUDPLAY_MOUNT_VERIFY_S", "25"))
        self._op = threading.RLock()
        self._procs = {}               # drive_id -> Popen (children we spawned)
        self._expected = set()         # drive_ids being unmounted on purpose
        self._retries = {}             # drive_id -> (attempts, next_time)
        self._wake = threading.Event()
        self._thread = None
        self._stop = False
        self.poll_s = 10.0

    # ---- DB ------------------------------------------------------------
    def drive_row(self, drive_id):
        with self.mgr._db() as c:
            r = c.execute("SELECT * FROM virtual_drives WHERE drive_id=?", (drive_id,)).fetchone()
        if r is None:
            raise CloudError("That drive does not exist.", status=404, code="drive_not_found")
        return dict(r)

    def managed_row(self, drive_id):
        r = self.drive_row(drive_id)
        if not r["managed"]:
            raise CloudError("This drive was not created by CLOUDPLAY X, so CLOUDPLAY X will not mount, "
                             "unmount or stop it.", status=409, code="not_managed")
        return r

    def _set(self, drive_id, **kv):
        kv["last_status_at"] = now_iso()
        cols = ", ".join(f"{k}=?" for k in kv)
        with self.mgr._db() as c:
            c.execute(f"UPDATE virtual_drives SET {cols}, updated_at=? WHERE drive_id=?",
                      (*kv.values(), now_iso(), drive_id))

    def managed_paths(self, exclude=None):
        with self.mgr._db() as c:
            return [r[0] for r in c.execute(
                "SELECT mount_path FROM virtual_drives WHERE managed=1 AND drive_id IS NOT ?", (exclude,))]

    # ---- views -----------------------------------------------------------
    def log_path(self, drive_id):
        d = self.mgr.work_dir / "mount-logs"
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
        return d / f"drive-{int(drive_id)}.log"

    def log_tail(self, drive_id, n=12):
        try:
            lines = self.log_path(drive_id).read_text(errors="replace").splitlines()[-n:]
        except OSError:
            return ""
        return redact("\n".join(lines))

    def status_info(self):
        with self.mgr._db() as c:
            n = c.execute("SELECT COUNT(*) FROM virtual_drives WHERE managed=1 AND status='mounted'").fetchone()[0]
        return {"running": bool(self._thread and self._thread.is_alive()), "managed_mounts": n}

    # ---- preflight --------------------------------------------------------
    def preflight(self, account, subpath, mount_path, exclude_drive=None):
        spec = f"{account['remote_name']}:{subpath}"
        resolved, checks = check_mount_path(
            mount_path, protected=self.mgr.protected_dirs(), managed_paths=self.managed_paths(exclude_drive))
        inst = rclone.is_rclone_installed()
        checks.insert(0, {"id": "rclone", "ok": inst, "severity": "info" if inst else "error",
                          "message": "rclone is installed." if inst else "rclone is not installed."})
        fs = fuse_status()
        checks.insert(1, {"id": "fuse", "ok": fs["ok"], "severity": "info" if fs["ok"] else "error",
                          "message": fs["message"]})
        with self.mgr._db() as c:
            dup = c.execute("SELECT mount_path, drive_id FROM virtual_drives WHERE managed=1 AND remote_path=? "
                            "AND status IN ('mounted','mounting','reconnecting') AND drive_id IS NOT ?",
                            (spec, exclude_drive)).fetchone()
        checks.append({"id": "no_duplicate", "ok": dup is None, "severity": "error" if dup else "info",
                       "message": "This remote folder is not mounted elsewhere." if dup is None else
                       f"This remote folder is already mounted at {redact(dup['mount_path'])}."})
        if inst and not any(not x["ok"] for x in checks):
            try:
                rclone.lsjson(spec, stat=True, timeout=30) if subpath else rclone.lsjson(spec, dirs_only=True, max_depth=1, timeout=45)
                checks.append({"id": "remote_reachable", "ok": True, "severity": "info",
                               "message": "The remote folder can be read."})
            except rclone.RcloneError as exc:
                expired = exc.code == "auth_expired"
                checks.append({"id": "remote_reachable", "ok": False, "severity": "error", "code": exc.code,
                               "message": str(exc) if expired else f"The remote folder cannot be read: {exc}",
                               "detail": exc.detail,
                               **({"action": "reconnect", "account_id": account["account_id"]} if expired else {})})
        return resolved, checks

    # ---- mount -------------------------------------------------------------
    def mount_new(self, account, *, name, subpath, mount_path, options):
        with self._op:
            opts = normalize_options(options)
            resolved, checks = self.preflight(account, subpath, mount_path)
            if resolved is None or any(not c["ok"] for c in checks):
                raise CloudError("The drive cannot be mounted yet. Fix the items marked in red.",
                                 status=422, code="preflight_failed", checks=checks)
            spec = f"{account['remote_name']}:{subpath}"
            label = (name or "").strip() or (account["name"] + (f" / {subpath}" if subpath else ""))
            with self.mgr._db() as c:
                row = c.execute("SELECT drive_id FROM virtual_drives WHERE managed=1 AND account_id=? "
                                "AND remote_path=? AND mount_path=?", (account["account_id"], spec, resolved)).fetchone()
                if row:
                    did = row[0]
                    c.execute("UPDATE virtual_drives SET name=?, mount_options=?, auto_mount=? WHERE drive_id=?",
                              (label, json.dumps(opts), int(opts["auto_mount"]), did))
                else:
                    did = c.execute(
                        "INSERT INTO virtual_drives (account_id, name, mount_path, remote_path, status, managed, "
                        "mount_options, auto_mount) VALUES (?,?,?,?, 'unmounted', 1, ?, ?)",
                        (account["account_id"], label, resolved, spec, json.dumps(opts),
                         int(opts["auto_mount"]))).lastrowid
            self._start(did)
            return did

    def mount_existing(self, drive_id):
        with self._op:
            d = self.managed_row(drive_id)
            if is_mounted(d["mount_path"]) and self._owned(d):
                return drive_id
            acc = self.mgr.get_account_row(d["account_id"])
            sub = d["remote_path"].split(":", 1)[1] if ":" in d["remote_path"] else ""
            resolved, checks = self.preflight(acc, sub, d["mount_path"], exclude_drive=drive_id)
            if resolved is None or any(not c["ok"] for c in checks):
                raise CloudError("The drive cannot be mounted yet. Fix the items marked in red.",
                                 status=422, code="preflight_failed", checks=checks)
            self._start(drive_id)
            return drive_id

    def _owned(self, d):
        return is_our_process(d.get("pid"), d.get("pid_start"), d["mount_path"])

    def _start(self, drive_id):
        d = self.drive_row(drive_id)
        exe = rclone._find_rclone()
        if exe is None:
            raise CloudError("rclone is not installed.", status=503, code="rclone_missing")
        opts = normalize_options(json.loads(d.get("mount_options") or "{}"))
        path = d["mount_path"]
        os.makedirs(path, mode=0o700, exist_ok=True)
        vfs = self.mgr.work_dir / "vfs-cache" / str(drive_id)
        vfs.mkdir(parents=True, exist_ok=True, mode=0o700)
        lp = self.log_path(drive_id)
        fd = os.open(lp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        self._set(drive_id, status="mounting", last_error=None)
        try:
            proc = subprocess.Popen(build_mount_cmd(exe, d["remote_path"], path, opts, vfs),
                                    stdin=subprocess.DEVNULL, stdout=fd, stderr=subprocess.STDOUT,
                                    start_new_session=True, close_fds=True)
        except OSError as exc:
            os.close(fd)
            self._set(drive_id, status="error", last_error=f"rclone could not be started ({type(exc).__name__}).")
            raise CloudError("rclone could not be started.", status=503, code="rclone_missing")
        os.close(fd)
        self._procs[drive_id] = proc
        self._set(drive_id, pid=proc.pid, pid_start=start_ticks(proc.pid), started_at=now_iso())
        deadline = time.monotonic() + self.verify_timeout
        ok = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if is_mounted(path):
                ok = True
                break
            time.sleep(0.25)
        if ok and not self._listable(path):
            ok, why = False, "The drive mounted but its contents could not be read."
        else:
            why = (f"rclone exited with code {proc.returncode}." if proc.poll() is not None
                   else "The mount did not appear in time.")
        if not ok:
            self._abort(drive_id, proc, path)
            tail = self.log_tail(drive_id)
            hint = ("FUSE 3 may be missing: install 'fuse3'. " if "fusermount" in tail.lower() else "")
            msg = (hint + why + (" " + tail.splitlines()[-1] if tail else "")).strip()
            self._set(drive_id, status="error", last_error=msg[:400], pid=None, pid_start=None)
            self.mgr.log("error", "mount", f"mount failed for drive {drive_id}: {msg[:200]}")
            raise CloudError(msg, status=502, code="mount_failed", log_tail=tail)
        self._set(drive_id, status="mounted", last_error=None)
        self._retries.pop(drive_id, None)
        self.mgr.log("info", "mount", f"drive {drive_id} mounted")
        self._ensure_monitor()

    @staticmethod
    def _listable(path, timeout=10) -> bool:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(lambda: list(os.scandir(path)) is not None)
            try:
                return bool(fut.result(timeout))
            except Exception:                        # noqa: BLE001
                return False

    def _abort(self, drive_id, proc, path):
        self._terminate(proc)
        if is_mounted(path):
            self._fusermount(path, lazy=True)
        self._procs.pop(drive_id, None)

    @staticmethod
    def _terminate(proc):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(8)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(5)
                except subprocess.TimeoutExpired:
                    pass

    # ---- unmount ----------------------------------------------------------
    def _fusermount(self, path, lazy=False):
        fm = fuse_status()["fusermount"]
        if not fm:
            raise CloudError("fusermount is not installed (package fuse3).", status=503, code="fuse_missing")
        cmd = [fm, "-u"] + (["-z"] if lazy else []) + [str(path)]
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise CloudError("The unmount did not finish in time.", status=504, code="timeout")

    def unmount_check(self, drive_id):
        d = self.drive_row(drive_id)
        live = is_mounted(d["mount_path"])
        if not d["managed"]:
            return {"active": live, "managed": False, "warnings":
                    ["This drive was not created by CLOUDPLAY X; it cannot be unmounted from here."],
                    "open_files": [], "safe": False}
        files = open_files(d["mount_path"]) if live else []
        warns = []
        if not live:
            warns.append("This drive is not mounted right now; only its record will be updated.")
        if files:
            names = ", ".join(sorted({f["name"] for f in files})[:5])
            warns.append(f"{len(files)} process(es) are using files on this drive ({names}). "
                         "Unmounting may interrupt copies, games or editors.")
        return {"active": live, "managed": True, "warnings": warns, "open_files": files,
                "safe": live and not files}

    def unmount(self, drive_id, lazy=False):
        with self._op:
            d = self.managed_row(drive_id)
            path = d["mount_path"]
            self._expected.add(drive_id)
            try:
                if is_mounted(path):
                    self._set(drive_id, status="unmounting")
                    r = self._fusermount(path, lazy=lazy)
                    deadline = time.monotonic() + 6
                    while r.returncode == 0 and is_mounted(path) and time.monotonic() < deadline:
                        time.sleep(0.2)
                    if is_mounted(path):
                        err = redact((r.stderr or "").strip())
                        self._set(drive_id, status="mounted")
                        if "busy" in err.lower() or r.returncode != 0:
                            raise CloudError(
                                "The drive is busy: some program is still using files on it.",
                                status=409, code="busy", stderr=err[:200],
                                howto=["Close programs that have files open on this drive (file manager windows, "
                                       "editors, games, running copies).",
                                       "Then press Unmount again.",
                                       "If it still will not release, choose 'Detach now'. It disconnects the drive "
                                       "immediately; programs still using it may lose unsaved changes."])
                self._stop_process(drive_id, d)
                self._set(drive_id, status="unmounted", pid=None, pid_start=None, last_error=None)
                self.mgr.log("info", "mount", f"drive {drive_id} unmounted")
            finally:
                self._expected.discard(drive_id)
            return drive_id

    def _stop_process(self, drive_id, d):
        proc = self._procs.pop(drive_id, None)
        if proc is not None:
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                self._terminate(proc)
            return
        if self._owned(d):                           # adopted process, identity re-verified
            pid = int(d["pid"])
            for _ in range(50):
                if not pid_alive(pid):
                    return
                time.sleep(0.2)
            if self._owned(d):
                os.kill(pid, signal.SIGTERM)

    def reconnect(self, drive_id):
        with self._op:
            d = self.managed_row(drive_id)
            if is_mounted(d["mount_path"]):
                r = self._fusermount(d["mount_path"], lazy=True)
                time.sleep(0.5)
            self._stop_process(drive_id, d)
            self._set(drive_id, status="unmounted", pid=None, pid_start=None)
        return self.mount_existing(drive_id)

    # ---- monitor / recovery ------------------------------------------------
    def _ensure_monitor(self):
        if self._thread and self._thread.is_alive():
            self._wake.set()
            return
        self._stop = False
        self._thread = threading.Thread(target=self._loop, name="cloud-mounts", daemon=True)
        self._thread.start()

    def _loop(self):
        while not self._stop:
            with self.mgr._db() as c:
                rows = [dict(r) for r in c.execute(
                    "SELECT * FROM virtual_drives WHERE managed=1 AND status IN ('mounted','reconnecting')")]
            if not rows:
                self._wake.clear()
                self._wake.wait()                     # idle: no polling at all
                continue
            for d in rows:
                try:
                    self._check(d)
                except Exception as exc:              # noqa: BLE001
                    self.mgr.log("error", "mount", f"monitor error: {type(exc).__name__}")
            self._wake.clear()
            self._wake.wait(self.poll_s)

    def _check(self, d):
        did = d["drive_id"]
        if did in self._expected or not self._op.acquire(blocking=False):
            return
        try:
            if d["status"] == "reconnecting":
                att, when = self._retries.get(did, (0, 0))
                if time.monotonic() >= when:
                    try:
                        self.mount_existing(did)
                    except CloudError as exc:
                        # _start() marked the drive 'error'; keep it under watch until the tries run out
                        self._set(did, status="reconnecting", last_error=str(exc)[:400])
                        self._schedule_retry(did)
                return
            proc = self._procs.get(did)
            alive = (proc.poll() is None) if proc is not None else self._owned(d)
            live = is_mounted(d["mount_path"])
            if alive and live:
                return
            code = proc.returncode if proc is not None else None
            if live:                                   # stale FUSE endpoint of OUR dead process
                try:
                    self._fusermount(d["mount_path"], lazy=True)
                except CloudError:
                    pass
            self._procs.pop(did, None)
            opts = json.loads(d.get("mount_options") or "{}")
            if code == 0 or (code is None and not alive and not live):
                self._set(did, status="unmounted", pid=None, pid_start=None,
                          last_error="The drive was unmounted outside CLOUDPLAY X.")
                self.mgr.log("info", "mount", f"drive {did} was unmounted externally")
                return
            tail = self.log_tail(did, 3).splitlines()
            msg = f"rclone stopped unexpectedly (exit code {code}). " + (tail[-1] if tail else "")
            self.mgr.log("error", "mount", f"drive {did}: {msg[:200]}")
            if opts.get("reconnect", "auto") == "auto":
                self._set(did, status="reconnecting", last_error=msg[:400], pid=None, pid_start=None)
                self._schedule_retry(did)
            else:
                self._set(did, status="error", last_error=msg[:400], pid=None, pid_start=None)
        finally:
            self._op.release()

    def _schedule_retry(self, did):
        att = self._retries.get(did, (0, 0))[0]
        if att >= MAX_AUTO_RETRIES:
            self._set(did, status="error",
                      last_error="Automatic reconnection gave up after 3 tries. Press Reconnect.")
            self._retries.pop(did, None)
            return
        self._retries[did] = (att + 1, time.monotonic() + BACKOFF_S[att])

    def recover(self):
        """After an application restart: adopt, clean or reset every managed record."""
        with self._op:
            with self.mgr._db() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM virtual_drives WHERE managed=1")]
            adopted = False
            for d in rows:
                did, path = d["drive_id"], d["mount_path"]
                live, ours = is_mounted(path), self._owned(d)
                if live and ours:
                    self._set(did, status="mounted")
                    self.mgr.log("info", "mount", f"drive {did} adopted after restart")
                    adopted = True
                elif live:
                    try:
                        r = self._fusermount(path, lazy=True)
                        ok = not is_mounted(path)
                    except CloudError:
                        ok = False
                    self._set(did, status="unmounted" if ok else "stale", pid=None, pid_start=None,
                              last_error=("A leftover mount from a previous session was cleaned up." if ok
                                          else "A stale mount could not be removed. Press Reconnect."))
                    self.mgr.log("warn", "mount", f"drive {did}: stale mount {'cleaned' if ok else 'remains'}")
                elif ours:
                    try:
                        os.kill(int(d["pid"]), signal.SIGTERM)
                    except OSError:
                        pass
                    self._set(did, status="unmounted", pid=None, pid_start=None)
                elif d["status"] in ("mounted", "mounting", "unmounting", "reconnecting"):
                    self._set(did, status="unmounted", pid=None, pid_start=None,
                              last_error="Recovered a stale record after restart.")
                    self.mgr.log("info", "mount", f"drive {did}: stale record reset")
        if adopted:
            self._ensure_monitor()

    def auto_mount_all(self):
        with self.mgr._db() as c:
            ids = [r[0] for r in c.execute(
                "SELECT drive_id FROM virtual_drives WHERE managed=1 AND auto_mount=1 AND status!='mounted'")]
        for did in ids:
            try:
                self.mount_existing(did)
            except CloudError as exc:
                self.mgr.log("warn", "mount", f"auto-mount of drive {did} failed: {str(exc)[:160]}")

    def shutdown(self, unmount=True):
        self._stop = True
        self._wake.set()
        if not unmount:
            return
        with self.mgr._db() as c:
            ids = [r[0] for r in c.execute(
                "SELECT drive_id FROM virtual_drives WHERE managed=1 AND status='mounted'")]
        for did in ids:
            try:
                self.unmount(did)
            except CloudError as exc:
                self.mgr.log("warn", "mount", f"drive {did} left mounted at exit: {exc.code}")
