"""Read-only data providers behind the CloudPlay X UI endpoints.

Nothing in this module writes to the database or touches the network.
Every function opens SQLite in read-only mode and returns plain,
JSON-serialisable dicts.  Values the backend cannot measure are returned
as ``None`` (never a made-up number) so the UI can show a
"not integrated" state.

SECURITY: ``cloud_accounts.credentials`` is intentionally never selected.
All text that leaves this module through logs/health is passed through
:func:`redact`.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from src.core import rclone as rclone_mod
from src.core import storage_manager as sm
from src.core import cache_audit

DEFAULT_BUDGET_BYTES = 8 * 1024 ** 3          # mirrors the CLI default
ASSET_TYPES = ("game", "ai_model", "ai_agent", "skill")
_NAME_SQL = {
    "game": "SELECT game_id AS id, name FROM games",
    "ai_model": "SELECT model_id AS id, name FROM ai_models",
    "ai_agent": "SELECT agent_id AS id, name FROM ai_agents",
    "skill": "SELECT skill_id AS id, name FROM skills",
}


# ----------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------
@contextmanager
def _ro(db_path):
    """Read-only SQLite connection with dict-like rows."""
    uri = "file:%s?mode=ro" % quote(str(Path(db_path).resolve()))
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _rows(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _one(conn, sql, args=()):
    row = conn.execute(sql, args).fetchone()
    return dict(row) if row is not None else {}


def _iso(ts):
    """Normalise SQLite timestamps to ISO-8601 UTC ('...Z')."""
    if not ts:
        return None
    ts = str(ts).replace(" ", "T")
    return ts if ts.endswith("Z") else ts + "Z"


from src.core.redact import redact, _SECRET_RE  # noqa: E402,F401  (shared implementation)


def _home() -> str:
    return os.path.expanduser("~")


def _tilde(path):
    return redact(path) if path else path


def _inside(path, root, resolved_root=None) -> bool:
    try:
        p = Path(path).resolve()
        r = resolved_root if resolved_root is not None else Path(root).resolve()
        return p != r and r in p.parents
    except (OSError, RuntimeError):
        return False


def _decode_mount(field: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _live_mounts() -> set | None:
    """Mount points the kernel reports right now (None if unreadable)."""
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as fh:
            return {_decode_mount(line.split()[1])
                    for line in fh if len(line.split()) > 1}
    except OSError:
        return None


_rclone_lock = threading.Lock()
_rclone_cache = {"at": 0.0, "value": None}


def rclone_info(max_age: float = 30.0) -> dict:
    """rclone presence/version/remotes, cached so polling stays cheap."""
    with _rclone_lock:
        now = time.monotonic()
        if _rclone_cache["value"] is not None and \
                now - _rclone_cache["at"] < max_age:
            return _rclone_cache["value"]
        installed, summary = rclone_mod.rclone_version()
        remotes = rclone_mod.list_remotes() if installed else []
        value = {"installed": bool(installed), "version": summary or None,
                 "remotes": remotes}
        _rclone_cache.update(at=now, value=value)
        return value


def _names(conn) -> dict:
    out = {}
    for atype, sql in _NAME_SQL.items():
        try:
            out[atype] = {r["id"]: r["name"] for r in conn.execute(sql)}
        except sqlite3.Error:
            out[atype] = {}
    return out


def _disk(path):
    try:
        u = shutil.disk_usage(path)
        return {"total_bytes": u.total, "used_bytes": u.used,
                "free_bytes": u.free}
    except OSError:
        return None


# ----------------------------------------------------------------------
# /api/cloud
# ----------------------------------------------------------------------
def cloud(db_path) -> dict:
    mounts = _live_mounts()
    with _ro(db_path) as conn:
        accounts = _rows(
            conn,
            "SELECT account_id, name, remote_name, provider, remote_path, fallback_to, is_default, managed, "
            "state, last_test_at, last_test_ok, last_test_error, created_at FROM cloud_accounts "
            "WHERE state='active' ORDER BY account_id")
        drives = _rows(
            conn,
            "SELECT drive_id, account_id, name, mount_path, remote_path, size_bytes, used_bytes, status, "
            "managed, last_error FROM virtual_drives ORDER BY drive_id")
        trows = _rows(conn, "SELECT transfer_id, account_id, remote_path, status, bytes_done, bytes_total, error "
                            "FROM cloud_transfers ORDER BY transfer_id DESC LIMIT 5")
        active = conn.execute("SELECT COUNT(*) FROM cloud_transfers WHERE status='running'").fetchone()[0]
        queued = conn.execute("SELECT COUNT(*) FROM cloud_transfers WHERE status='queued'").fetchone()[0]
    for a in accounts:
        a["managed"] = bool(a["managed"])
        a["last_test_ok"] = None if a["last_test_ok"] is None else bool(a["last_test_ok"])
        from src.core import rclone as _rc
        from src.core.cloud import providers as _pv
        a["needs_reconnect"] = a["last_test_ok"] is False and a["last_test_error"] == _rc.FRIENDLY["auth_expired"]
        a["provider_label"] = (_pv.FEATURED.get(a["provider"]) or _pv.OTHER.get(a["provider"]) or (a["provider"],))[0]
    for d in drives:
        d["mounted_live"] = (None if mounts is None
                             else d["mount_path"] in mounts)
        d["managed"] = bool(d["managed"])
    return {"accounts": accounts, "drives": drives,
            "rclone": rclone_info(),
            "transfers": {"active": active, "queued": queued, "recent": trows}}


# ----------------------------------------------------------------------
# /api/cache
# ----------------------------------------------------------------------
def _block_state(cache_dir, paths):
    """Combined eviction state for every file recorded for one block.

    Same classifier StorageManager.evict_block uses, so what the UI
    labels safe is exactly what eviction will delete.
    """
    if not paths:
        return "missing", "no local file recorded"
    worst = ("missing", "file no longer exists")
    root = Path(cache_dir).resolve()          # once per row set, not per file
    for lp in paths:
        state, reason, _ = sm.classify_cache_file(cache_dir, lp, _root=root)
        if state == "protected":
            return state, reason
        if state == "safe":
            worst = ("safe", "")
    return worst


def cache_overview(db_path, cache_dir, budget_bytes=None) -> dict:
    info = sm.budget_info()
    if budget_bytes is not None:
        info["budget_bytes"], info["budget_source"] = int(budget_bytes), "argument"
    budget_bytes = info["budget_bytes"]
    budget_source = info["budget_source"]

    with _ro(db_path) as conn:
        names = _names(conn)
        blocks = _rows(
            conn,
            "SELECT b.block_id, b.asset_type, b.asset_id, b.path, b.length, "
            "b.cached_at, b.last_accessed_at, b.access_count, b.lru_locked, "
            "b.sha256, b.sha256_source, b.verify_state, b.verified_at "
            "FROM cache_blocks b "
            "ORDER BY COALESCE(b.last_accessed_at, b.cached_at) ASC, "
            "b.cached_at ASC, b.block_id ASC")
        locs = {}
        for r in _rows(conn, "SELECT block_id, local_path, display_path "
                             "FROM cache_locations ORDER BY location_id"):
            locs.setdefault(r["block_id"], []).append(r)
        policies = _rows(
            conn,
            "SELECT policy_id, name, asset_type, strategy, max_bytes, "
            "max_blocks, enabled FROM cache_policies ORDER BY policy_id")

    entries, phys_rows = [], []
    by_type = {t: {"bytes": 0, "blocks": 0} for t in ASSET_TYPES}
    for b in blocks:
        atype = b["asset_type"]
        slot = by_type.setdefault(atype, {"bytes": 0, "blocks": 0})
        slot["bytes"] += int(b["length"] or 0)
        slot["blocks"] += 1
        rows = locs.get(b["block_id"], [])
        paths = [r["local_path"] for r in rows if r["local_path"]]
        state, reason = _block_state(cache_dir, paths)
        lp = paths[0] if paths else None
        entries.append({
            "block_id": b["block_id"],
            "asset_type": atype,
            "asset_id": b["asset_id"],
            "name": names.get(atype, {}).get(b["asset_id"]) or b["path"],
            "file": b["path"],
            "bytes": int(b["length"] or 0),
            "cached_at": _iso(b["cached_at"]),
            # Recency is what the app recorded (pin / verify / touch); file
            # reads by games are NOT observable without FUSE, so LRU order
            # is an estimate of real use.
            "last_accessed_at": _iso(b["last_accessed_at"] or b["cached_at"]),
            "access_recorded": b["last_accessed_at"] is not None,
            "access_count": int(b["access_count"] or 0),
            "locked": bool(b["lru_locked"]),
            "sha256_recorded": bool(b["sha256"]),
            "verify_state": b["verify_state"] or "Not verified",
            "verified_at": _iso(b["verified_at"]),
            "local_path": _tilde(lp),
            "file_present": (Path(lp).is_file() if lp else None),
            # safe      -> eviction deletes a regular file inside the cache
            # missing   -> file already gone; eviction only removes the stale row
            # protected -> outside the cache / symlink / not a regular file:
            #              eviction refuses and leaves the record alone
            "eviction_state": state,
            "eviction_reason": reason,
            "evictable": state == "safe" and not b["lru_locked"],
        })
        phys_rows.append({"block_id": b["block_id"], "length": b["length"],
                          "locked": bool(b["lru_locked"]), "local_path": lp})

    disk = _disk(cache_dir)
    physical = cache_audit.account(
        cache_dir, phys_rows, (disk or {}).get("free_bytes") if isinstance(disk, dict) else None)
    # Budget safety uses the larger of registered and physical bytes.
    used = max(sum(v["bytes"] for v in by_type.values()), physical["physical_bytes"])
    # Oldest SAFE entry per type: exactly what evict_lru would delete next
    # (protected entries are skipped by the backend as well).
    lru = {}
    for e in entries:
        if e["evictable"]:
            lru.setdefault(e["asset_type"], e)
    return {
        "cache_dir": _tilde(str(cache_dir)),
        "budget": {"bytes": budget_bytes, "source": budget_source,
                   "used_bytes": used, "used_basis": "max(registered, physical)",
                   "over_budget": used > budget_bytes,
                   "min_free_bytes": info["min_free_bytes"],
                   "min_free_source": info["min_free_source"],
                   "allow_unknown_size": info["allow_unknown_size"],
                   "config_errors": info["errors"],
                   # Pre-download enforcement exists in StorageManager.pin_to_cache
                   "enforced_on_pin": not info["errors"]},
        "by_type": by_type,
        "disk": disk,
        "physical": physical,
        "entries": entries,
        "lru_candidates": list(lru.values()),
        "policies": policies,
        "history": None,                # backend keeps no cache history
    }


# ----------------------------------------------------------------------
# /api/engine
# ----------------------------------------------------------------------
def engine(db_path) -> dict:
    with _ro(db_path) as conn:
        pred = _one(
            conn,
            "SELECT COUNT(*) AS events, "
            "COALESCE(SUM(resolved_at IS NOT NULL), 0) AS resolved, "
            "AVG(accuracy) AS avg_accuracy, "
            "COUNT(DISTINCT sequence_hash) AS distinct_sequences, "
            "MAX(predicted_at) AS last_event FROM prediction_events")
        reads = _one(
            conn,
            "SELECT COUNT(*) AS total, COUNT(DISTINCT game_id) AS games, "
            "MAX(access_time) AS last_read FROM access_log")
        per_game = _rows(
            conn,
            "SELECT g.game_id, g.name, COUNT(a.log_id) AS reads, "
            "MAX(a.access_time) AS last_read FROM games g "
            "LEFT JOIN access_log a ON a.game_id = g.game_id "
            "GROUP BY g.game_id ORDER BY reads DESC, g.game_id")
    pred["last_event"] = _iso(pred.get("last_event"))
    reads["last_read"] = _iso(reads.get("last_read"))
    for g in per_game:
        g["last_read"] = _iso(g["last_read"])
    return {
        "prediction": pred,             # avg_accuracy is None until resolved
        "reads": reads,
        "per_game": per_game,
        # Held in-process by the optimizer; not exposed over the API yet.
        "not_integrated": ["prefetch_queue", "useful_prefetch",
                           "wasted_prefetch", "sequential_prediction",
                           "startup_prediction", "workload_priorities",
                           "enable_disable_control"],
    }


# ----------------------------------------------------------------------
# /api/system  (raw cumulative counters; the UI computes rates)
# ----------------------------------------------------------------------
def _read(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def _cpu():
    try:
        parts = [int(x) for x in _read("/proc/stat").splitlines()[0].split()[1:9]]
        total = sum(parts)
        idle = parts[3] + parts[4]
        return {"busy_jiffies": total - idle, "total_jiffies": total,
                "cores": os.cpu_count()}
    except (OSError, ValueError, IndexError):
        return None


def _mem():
    try:
        info = {}
        for line in _read("/proc/meminfo").splitlines():
            k, _, v = line.partition(":")
            info[k] = int(v.split()[0]) * 1024
        total, avail = info["MemTotal"], info["MemAvailable"]
        return {"total_bytes": total, "available_bytes": avail,
                "used_bytes": total - avail}
    except (OSError, ValueError, KeyError):
        return None


def _net():
    try:
        rx = tx = 0
        for line in _read("/proc/net/dev").splitlines()[2:]:
            name, _, rest = line.partition(":")
            if name.strip() == "lo":
                continue
            cols = rest.split()
            rx += int(cols[0])
            tx += int(cols[8])
        return {"rx_bytes": rx, "tx_bytes": tx}
    except (OSError, ValueError, IndexError):
        return None


_DISK_RE = re.compile(r"^(sd[a-z]+|vd[a-z]+|xvd[a-z]+|nvme\d+n\d+|mmcblk\d+)$")


def _diskio():
    try:
        rd = wr = 0
        for line in _read("/proc/diskstats").splitlines():
            cols = line.split()
            if len(cols) > 9 and _DISK_RE.match(cols[2]):
                rd += int(cols[5]) * 512
                wr += int(cols[9]) * 512
        return {"read_bytes": rd, "write_bytes": wr}
    except (OSError, ValueError, IndexError):
        return None


def system(cache_dir) -> dict:
    try:
        load = list(os.getloadavg())
    except (OSError, AttributeError):
        load = None
    try:
        uptime = float(_read("/proc/uptime").split()[0])
    except (OSError, ValueError, IndexError):
        uptime = None
    return {"ts": time.time(), "cpu": _cpu(), "memory": _mem(),
            "network": _net(), "disk_io": _diskio(),
            "disk": _disk(cache_dir), "loadavg": load,
            "host_uptime_seconds": uptime,
            # Not measured by the backend today:
            "read_latency": None, "active_transfers": None,
            "game_sessions": None, "model_load": None,
            "cache_hit_rate": None}


# ----------------------------------------------------------------------
# /api/dashboard extras (merged into the existing payload)
# ----------------------------------------------------------------------
def dashboard_extras(db_path, cache_dir, budget_bytes=None) -> dict:
    mounts = _live_mounts()
    with _ro(db_path) as conn:
        counts = _one(
            conn,
            "SELECT (SELECT COUNT(*) FROM cloud_accounts) AS accounts, "
            "(SELECT COUNT(*) FROM virtual_drives) AS drives, "
            "(SELECT COUNT(*) FROM games WHERE local_status='Cached') AS g, "
            "(SELECT COUNT(*) FROM ai_models WHERE local_status='Cached') AS m, "
            "(SELECT COUNT(*) FROM ai_agents WHERE local_status='Cached') AS a, "
            "(SELECT COUNT(*) FROM ai_agents WHERE status='active') AS act")
        mount_paths = [r["mount_path"] for r in conn.execute(
            "SELECT mount_path FROM virtual_drives")]
        names = _names(conn)
        events = []
        for r in conn.execute(
                "SELECT asset_type, asset_id, path, cached_at FROM cache_blocks "
                "ORDER BY cached_at DESC, block_id DESC LIMIT 8"):
            label = names.get(r["asset_type"], {}).get(r["asset_id"]) or r["path"]
            events.append({"kind": "cache", "text": "Cached " + str(label),
                           "at": _iso(r["cached_at"])})
        for r in conn.execute(
                "SELECT g.name, a.access_time FROM access_log a "
                "LEFT JOIN games g ON g.game_id = a.game_id "
                "ORDER BY a.access_time DESC, a.log_id DESC LIMIT 8"):
            events.append({"kind": "read",
                           "text": "Read from " + str(r["name"] or "unknown game"),
                           "at": _iso(r["access_time"])})
    events.sort(key=lambda e: e["at"] or "", reverse=True)
    live = None if mounts is None else sum(1 for p in mount_paths if p in mounts)
    return {
        "cloud": {"accounts": counts["accounts"], "drives": counts["drives"],
                  "drives_mounted_live": live},
        "cached": {"games": counts["g"], "models": counts["m"],
                   "agents": counts["a"]},
        "active_agents": counts["act"],
        "disk": _disk(cache_dir),
        "budget_bytes": cache_overview_budget(budget_bytes),
        "recent_activity": events[:10],
        # Backend does not track these yet -> UI shows "not integrated".
        "background_tasks": None,
        "cache_hit_rate": None,
    }


def cache_overview_budget(budget_bytes=None) -> int:
    if budget_bytes:
        return int(budget_bytes)
    try:
        return int(os.environ.get("CLOUDPLAY_BUDGET_BYTES", "")) or \
            DEFAULT_BUDGET_BYTES
    except ValueError:
        return DEFAULT_BUDGET_BYTES


# ----------------------------------------------------------------------
# /api/health
# ----------------------------------------------------------------------
_QC = {}            # db path -> (mtime_ns, size, checked_at, result)
_QC_TTL = 300.0


def _quick_check(conn, db_path):
    """PRAGMA quick_check reads the whole database; on a slow CPU doing it
    on every /api/health call is wasteful.  Re-run it when the file changed
    or after five minutes, otherwise reuse the last result."""
    try:
        st = os.stat(str(db_path))
        key = (st.st_mtime_ns, st.st_size)
    except OSError:
        return conn.execute("PRAGMA quick_check").fetchone()[0]
    hit = _QC.get(str(db_path))
    now = time.monotonic()
    if hit and hit[0] == key and now - hit[1] < _QC_TTL:
        return hit[2]
    res = conn.execute("PRAGMA quick_check").fetchone()[0]
    _QC[str(db_path)] = (key, now, res)
    return res


def health(db_path, cache_dir, started_at, version=None) -> dict:
    problems = {"cache": [], "cloud": [], "models": [], "agents": []}
    mounts = _live_mounts()
    sqlite_info = {"ok": False}
    try:
        root_resolved = Path(cache_dir).resolve()
    except (OSError, RuntimeError):
        root_resolved = None

    with _ro(db_path) as conn:
        try:
            quick = _quick_check(conn, db_path)
            ver = conn.execute(
                "SELECT COALESCE(MAX(version),0) FROM schema_migrations"
            ).fetchone()[0]
            sqlite_info = {
                "ok": quick == "ok", "quick_check": quick,
                "schema_version": ver,
                "size_bytes": Path(db_path).stat().st_size,
                "path": _tilde(str(db_path))}
        except sqlite3.Error as exc:
            sqlite_info = {"ok": False, "quick_check": redact(exc)}

        names = _names(conn)
        for r in conn.execute(
                "SELECT b.asset_type, b.asset_id, b.path, l.local_path "
                "FROM cache_blocks b LEFT JOIN (SELECT block_id, "
                "MAX(local_path) AS local_path FROM cache_locations "
                "GROUP BY block_id) l ON l.block_id = b.block_id"):
            label = names.get(r["asset_type"], {}).get(r["asset_id"]) or r["path"]
            lp = r["local_path"]
            if not lp:
                problems["cache"].append({
                    "severity": "warning",
                    "message": "%s: cached block has no recorded file" % label})
            elif not Path(lp).is_file():
                problems["cache"].append({
                    "severity": "error",
                    "message": "%s: cached file is missing on disk" % label})
            elif not _inside(lp, cache_dir, root_resolved):
                problems["cache"].append({
                    "severity": "warning",
                    "message": "%s: file is outside the cache directory; "
                               "it will never be evicted" % label})

        cached_models = {r["model_id"] for r in conn.execute(
            "SELECT DISTINCT asset_id AS model_id FROM cache_blocks "
            "WHERE asset_type='ai_model'")}
        for m in conn.execute(
                "SELECT model_id, name, local_status, checksum FROM ai_models"):
            if m["local_status"] == "Cached" and m["model_id"] not in cached_models:
                problems["models"].append({
                    "severity": "error",
                    "message": "%s: marked Cached but no cache block exists"
                               % m["name"]})
            if m["local_status"] == "Cached" and not m["checksum"]:
                problems["models"].append({
                    "severity": "warning",
                    "message": "%s: no checksum recorded, integrity cannot be "
                               "verified" % m["name"]})

        for a in conn.execute(
                "SELECT a.agent_id, a.name, a.model_id, m.name AS model_name, "
                "m.local_status FROM ai_agents a "
                "LEFT JOIN ai_models m ON m.model_id = a.model_id"):
            if a["model_name"] is None:
                problems["agents"].append({
                    "severity": "error",
                    "message": "%s: required model #%s does not exist"
                               % (a["name"], a["model_id"])})
            elif a["local_status"] != "Cached":
                problems["agents"].append({
                    "severity": "warning",
                    "message": "%s: required model '%s' is not cached locally"
                               % (a["name"], a["model_name"])})
        for s in conn.execute(
                "SELECT s.name, s.agent_id FROM skills s LEFT JOIN ai_agents a "
                "ON a.agent_id = s.agent_id WHERE s.agent_id IS NOT NULL "
                "AND a.agent_id IS NULL"):
            problems["agents"].append({
                "severity": "error",
                "message": "skill %s: bound agent #%s does not exist"
                           % (s["name"], s["agent_id"])})

        n_accounts = conn.execute(
            "SELECT COUNT(*) FROM cloud_accounts").fetchone()[0]
        for d in conn.execute(
                "SELECT name, mount_path, status FROM virtual_drives"):
            if d["status"] == "mounted" and mounts is not None \
                    and d["mount_path"] not in mounts:
                problems["cloud"].append({
                    "severity": "error",
                    "message": "drive %s: recorded as mounted but %s is not "
                               "mounted on this system"
                               % (d["name"], _tilde(d["mount_path"]))})

    rc = rclone_info()
    if n_accounts and not rc["installed"]:
        problems["cloud"].append({
            "severity": "error",
            "message": "rclone is not installed; cloud accounts cannot be used"})

    cdir = Path(cache_dir)
    fuse = {"fusermount3": shutil.which("fusermount3") is not None,
            "dev_fuse": os.path.exists("/dev/fuse")}
    fuse["ok"] = fuse["fusermount3"] and fuse["dev_fuse"]
    return {
        "app": {"ok": True, "version": version},
        "api": {"ok": True,
                "uptime_seconds": int(time.time() - started_at)},
        "sqlite": sqlite_info,
        "rclone": rc,
        "fuse3": fuse,
        "cache_dir": {"path": _tilde(str(cdir)), "exists": cdir.is_dir(),
                      "writable": os.access(cdir, os.W_OK)},
        "problems": problems,
    }
