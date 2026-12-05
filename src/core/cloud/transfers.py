"""Cloud -> local cache copies.  One worker, honest progress, cancel + retry.

Only ``rclone copyto`` (a file) or ``rclone copy`` (a folder) FROM the cloud TO
the app's cache folder is ever run: nothing uploads, moves or deletes anything
in the cloud.  Progress comes from rclone's own JSON stats; when rclone has no
reliable total the transfer is reported as indeterminate.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

from src.core import rclone
from src.core.redact import redact

from .errors import CloudError
from .util import now_iso, norm_remote_path

KEEP_ROWS = 200
MIN_FREE_BYTES = 256 * 1024 * 1024


def _no_symlinks(base: Path, target: Path):
    """Refuse to write through a symlinked directory below *base*."""
    rel = target.relative_to(base)
    cur = base
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise CloudError("The cache folder contains a symbolic link; refusing to write through it.",
                             status=409, code="unsafe_cache_path")


class TransferManager:
    def __init__(self, mgr):
        self.mgr = mgr
        self._wake = threading.Event()
        self._thread = None
        self._procs = {}
        self._cancel = set()
        self._lock = threading.Lock()

    # ---- rows ----------------------------------------------------------
    def _view(self, r):
        r = dict(r)
        total, done = r["bytes_total"], r["bytes_done"]
        known = bool(r["progress_known"]) and total and total > 0
        dest = self.mgr.cache_dir / r["dest_rel"]
        return {"transfer_id": r["transfer_id"], "account_id": r["account_id"], "kind": r["kind"],
                "remote_path": r["remote_path"], "is_dir": bool(r["is_dir"]),
                "dest_display": redact(str(dest)), "status": r["status"],
                "bytes_done": done, "bytes_total": total, "speed_bps": r["speed_bps"],
                "percent": round(min(100.0, 100.0 * (done or 0) / total), 1) if known else None,
                "progress_known": bool(known), "files_done": r["files_done"], "error": r["error"],
                "attempts": r["attempts"], "retry_of": r["retry_of"], "created_at": r["created_at"],
                "started_at": r["started_at"], "finished_at": r["finished_at"]}

    def get(self, tid):
        with self.mgr._db() as c:
            r = c.execute("SELECT * FROM cloud_transfers WHERE transfer_id=?", (tid,)).fetchone()
        if r is None:
            raise CloudError("That transfer does not exist.", status=404, code="transfer_not_found")
        return self._view(r)

    def list(self, limit=50):
        limit = max(1, min(int(limit or 50), 200))
        with self.mgr._db() as c:
            rows = c.execute("SELECT * FROM cloud_transfers ORDER BY transfer_id DESC LIMIT ?", (limit,)).fetchall()
            act = c.execute("SELECT COUNT(*) FROM cloud_transfers WHERE status='running'").fetchone()[0]
            q = c.execute("SELECT COUNT(*) FROM cloud_transfers WHERE status='queued'").fetchone()[0]
        return {"transfers": [self._view(r) for r in rows], "active": act, "queued": q}

    def summary(self, limit=5):
        d = self.list(limit)
        return {"active": d["active"], "queued": d["queued"], "recent": d["transfers"]}

    # ---- queue ---------------------------------------------------------
    def enqueue(self, account, items, retry_of=None):
        if not isinstance(items, list) or not 1 <= len(items) <= 200:
            raise CloudError("Choose between 1 and 200 items to copy.", code="invalid_input")
        made = []
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("is_dir", False), bool):
                raise CloudError("Each item needs a path and is_dir.", code="invalid_input")
            path = norm_remote_path(it.get("path"))
            if not path:
                raise CloudError("Copying a whole remote root is not supported; choose a file or folder.",
                                 code="invalid_path")
            dest_rel = f"cloud/{account['remote_name']}/{path}"
            with self.mgr._db() as c:
                dup = c.execute("SELECT transfer_id FROM cloud_transfers WHERE account_id=? AND remote_path=? "
                                "AND status IN ('queued','running')", (account["account_id"], path)).fetchone()
                if dup:
                    made.append(dup[0])
                    continue
                tid = c.execute(
                    "INSERT INTO cloud_transfers (account_id, kind, remote_path, is_dir, dest_rel, status, "
                    "retry_of, created_at) VALUES (?, 'copy_to_cache', ?, ?, ?, 'queued', ?, ?)",
                    (account["account_id"], path, int(it.get("is_dir", False)), dest_rel, retry_of,
                     now_iso())).lastrowid
            made.append(tid)
        self.mgr.log("info", "transfer", f"queued {len(made)} cloud->cache copies")
        self._ensure_worker()
        return [self.get(t) for t in made]

    def cancel(self, tid):
        with self._lock:
            t = self.get(tid)
            if t["status"] not in ("queued", "running"):
                raise CloudError("That transfer has already finished.", status=409, code="not_active")
            self._cancel.add(tid)
            proc = self._procs.get(tid)
        if t["status"] == "queued":
            self._update(tid, status="cancelled", finished_at=now_iso(), error="Cancelled before it started.")
            self._cancel.discard(tid)
        elif proc is not None:
            proc.terminate()                          # our own child only
        return self.get(tid)

    def retry(self, tid):
        t = self.get(tid)
        if t["status"] not in ("failed", "cancelled"):
            raise CloudError("Only failed or cancelled transfers can be retried.", status=409, code="not_retryable")
        acc = self.mgr.get_account_row(t["account_id"])
        new = self.enqueue(acc, [{"path": t["remote_path"], "is_dir": t["is_dir"]}], retry_of=tid)[0]
        with self.mgr._db() as c:
            c.execute("UPDATE cloud_transfers SET attempts=attempts+1 WHERE transfer_id=?", (new["transfer_id"],))
        return self.get(new["transfer_id"])

    def _update(self, tid, **kv):
        cols = ", ".join(f"{k}=?" for k in kv)
        with self.mgr._db() as c:
            c.execute(f"UPDATE cloud_transfers SET {cols} WHERE transfer_id=?", (*kv.values(), tid))

    # ---- worker --------------------------------------------------------
    def resume(self):
        """After a restart: interrupted runs are failed (never silently re-run), queued ones continue."""
        with self.mgr._db() as c:
            c.execute("UPDATE cloud_transfers SET status='failed', finished_at=?, error=? WHERE status='running'",
                      (now_iso(), "Interrupted because CLOUDPLAY X was closed. Use Retry."))
            n = c.execute("SELECT COUNT(*) FROM cloud_transfers WHERE status='queued'").fetchone()[0]
        if n:
            self._ensure_worker()

    def _ensure_worker(self):
        if self._thread and self._thread.is_alive():
            self._wake.set()
            return
        self._thread = threading.Thread(target=self._loop, name="cloud-transfers", daemon=True)
        self._thread.start()

    def _loop(self):
        while True:
            with self.mgr._db() as c:
                r = c.execute("SELECT * FROM cloud_transfers WHERE status='queued' ORDER BY transfer_id LIMIT 1").fetchone()
            if r is None:
                self._prune()
                self._wake.clear()
                if not self._wake.wait(30):          # idle: exit; restarted on the next enqueue
                    return
                continue
            try:
                self._run(dict(r))
            except Exception as exc:                  # noqa: BLE001
                self._update(r["transfer_id"], status="failed", finished_at=now_iso(),
                             error=redact(f"{type(exc).__name__}: {exc}")[:300])

    def _prune(self):
        with self.mgr._db() as c:
            c.execute("DELETE FROM cloud_transfers WHERE status NOT IN ('queued','running') AND transfer_id NOT IN "
                      "(SELECT transfer_id FROM cloud_transfers ORDER BY transfer_id DESC LIMIT ?)", (KEEP_ROWS,))

    def _run(self, r):
        tid = r["transfer_id"]
        try:
            acc = self.mgr.get_account_row(r["account_id"])
        except CloudError:
            return self._update(tid, status="failed", finished_at=now_iso(), error="The account no longer exists.")
        exe = rclone._find_rclone()
        if exe is None:
            return self._update(tid, status="failed", finished_at=now_iso(), error="rclone is not installed.")
        base = self.mgr.cache_dir
        dest = base / r["dest_rel"]
        spec = f"{acc['remote_name']}:{r['remote_path']}"
        self._update(tid, status="running", started_at=now_iso(), error=None, bytes_done=0, progress_known=0)
        try:
            base.mkdir(parents=True, exist_ok=True, mode=0o700)
            _no_symlinks(base, dest)
            if not r["is_dir"]:
                st = rclone.lsjson(spec, stat=True, timeout=60)
                if st.get("IsDir"):
                    raise CloudError("That item is a folder; select it as a folder.", code="is_dir")
                size = st.get("Size") if isinstance(st.get("Size"), int) and st["Size"] >= 0 else None
                if size is not None:
                    self._update(tid, bytes_total=size, progress_known=1)
                    if shutil.disk_usage(base).free - size < MIN_FREE_BYTES:
                        raise CloudError("There is not enough free disk space for this file.", code="no_space")
                stage = base / ".staging" / f"cloud-{tid}" / dest.name
                stage.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                target, cmd = stage, "copyto"
            else:
                dest.mkdir(parents=True, exist_ok=True, mode=0o700)
                target, cmd = dest, "copy"
            args = [exe, "--ask-password=false", cmd, "--use-json-log", "--stats", "1s",
                    "--stats-log-level", "NOTICE", "--retries", "3", "--low-level-retries", "5",
                    "--timeout", "60s", "--contimeout", "20s", "--", spec, str(target)]
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True, bufsize=1, start_new_session=True)
            with self._lock:
                self._procs[tid] = proc
                cancelled_early = tid in self._cancel      # cancel() raced with process start
            if cancelled_early:
                proc.terminate()
            errors, last = [], 0.0
            for line in proc.stderr:
                try:
                    j = json.loads(line)
                except ValueError:
                    continue
                if j.get("level") in ("error", "critical"):
                    errors.append(str(j.get("msg", "")))
                s = j.get("stats")
                if s and time.monotonic() - last >= 1.0:
                    last = time.monotonic()
                    kv = {"bytes_done": int(s.get("bytes") or 0), "speed_bps": int(s.get("speed") or 0),
                          "files_done": int(s.get("transfers") or 0)}
                    if not r["is_dir"] and s.get("totalBytes"):
                        kv["bytes_total"], kv["progress_known"] = int(s["totalBytes"]), 1
                    elif r["is_dir"]:
                        kv["bytes_total"], kv["progress_known"] = None, 0
                    self._update(tid, **kv)
            rc = proc.wait()
            with self._lock:
                self._procs.pop(tid, None)
            if tid in self._cancel:
                self._cancel.discard(tid)
                shutil.rmtree(base / ".staging" / f"cloud-{tid}", ignore_errors=True)
                return self._update(tid, status="cancelled", finished_at=now_iso(), error="Cancelled.", speed_bps=None)
            if rc != 0:
                shutil.rmtree(base / ".staging" / f"cloud-{tid}", ignore_errors=True)
                msg = redact((errors or [f"rclone exited with code {rc}"])[-1])[:300]
                return self._update(tid, status="failed", finished_at=now_iso(), error=msg, speed_bps=None)
            if not r["is_dir"]:
                if not stage.is_file():
                    raise CloudError("The file was not written.", code="copy_failed")
                final_size = stage.stat().st_size
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.replace(stage, dest)
                shutil.rmtree(base / ".staging" / f"cloud-{tid}", ignore_errors=True)
                self._update(tid, bytes_done=final_size, bytes_total=final_size, progress_known=1)
            else:
                n = sum(1 for p in dest.rglob("*") if p.is_file())
                self._update(tid, files_done=n)
            self._update(tid, status="succeeded", finished_at=now_iso(), speed_bps=None)
            self.mgr.log("info", "transfer", f"transfer {tid} finished")
        except (CloudError, rclone.RcloneError) as exc:
            shutil.rmtree(base / ".staging" / f"cloud-{tid}", ignore_errors=True)
            self._update(tid, status="failed", finished_at=now_iso(), error=redact(str(exc))[:300])
