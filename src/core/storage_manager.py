"""Unified storage interface for the Intelligent Cloud Storage & Cache Platform.

Phase 3 implementation: real data streaming through the rclone CLI.

Public API
----------
pin_to_cache(asset_id, asset_type)
    Downloads the asset from its cloud source into the local cache
    directory (~/.cloudplay/cache by default, override with the
    CLOUDPLAY_CACHE env var) using the rclone CLI.
    Deduplicates: if the destination file already exists, no download is
    performed.  Returns the new block id in ``cache_blocks``.

evict_lru(asset_type)
    Finds the least-recently-used block for *asset_type*, physically
    deletes the app-owned cache file from the local cache directory,
    then removes the bookkeeping rows.

verify_integrity(asset_id, asset_type)
    Audits existence in the catalogue + presence of cached blocks.

Helpers
-------
Cache layout: <cache_dir>/<asset_type>/<asset_id>/<file>
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path

from src.db import database as db
from src.core import rclone as rclone_mod
from src.core import cache_audit
from src.core import manifest as manifest_mod

# asset_type values actually used in cache_blocks.asset_type.  Keep one
# source of truth so the UI cannot send a typo'd type.
ASSET_TYPE_GAME = "game"
ASSET_TYPE_AI_MODEL = "ai_model"
ASSET_TYPE_AI_AGENT = "ai_agent"
ASSET_TYPE_SKILL = "skill"
VALID_ASSET_TYPES = (ASSET_TYPE_GAME, ASSET_TYPE_AI_MODEL,
                     ASSET_TYPE_AI_AGENT, ASSET_TYPE_SKILL)

# Safety limits (all overridable by environment variable).
DEFAULT_BUDGET_BYTES = 8 * 1024 ** 3        # CLOUDPLAY_BUDGET_BYTES
DEFAULT_MIN_FREE_BYTES = 1024 ** 3          # CLOUDPLAY_MIN_FREE_BYTES
ENV_BUDGET = "CLOUDPLAY_BUDGET_BYTES"
ENV_MIN_FREE = "CLOUDPLAY_MIN_FREE_BYTES"
ENV_ALLOW_UNKNOWN = "CLOUDPLAY_ALLOW_UNKNOWN_SIZE"


# Columns holding the asset identity per asset_type.
_ID_COLUMNS = {
    ASSET_TYPE_GAME: "game_id",
    ASSET_TYPE_AI_MODEL: "model_id",
    ASSET_TYPE_AI_AGENT: "agent_id",
    ASSET_TYPE_SKILL: "skill_id",
}

# Catalogue table per asset_type.
_ASSET_TABLES = {
    ASSET_TYPE_GAME: "games",
    ASSET_TYPE_AI_MODEL: "ai_models",
    ASSET_TYPE_AI_AGENT: "ai_agents",
    ASSET_TYPE_SKILL: "skills",
}

# Columns that carry the asset size (bytes), 0 when not applicable.
_SIZE_COLUMNS = {
    ASSET_TYPE_GAME: "size_bytes",
    ASSET_TYPE_AI_MODEL: "size_bytes",
    ASSET_TYPE_AI_AGENT: "size_bytes",
    ASSET_TYPE_SKILL: "size_bytes",
}

# Column carrying the on-drive file path of the asset.
_PATH_COLUMNS = {
    ASSET_TYPE_GAME: "cloud_path",
    ASSET_TYPE_AI_MODEL: "model_path",
    ASSET_TYPE_AI_AGENT: "config",
    ASSET_TYPE_SKILL: "skill_directory",
}


class StorageError(Exception):
    """Base class for storage-manager failures.  ``code`` is a stable,
    machine-readable reason the API returns next to the human message."""
    code = "storage_error"


class AssetNotFoundError(StorageError):
    """Asset id does not exist in its table."""
    code = "not_found"


class CacheError(StorageError):
    """Raised when the cache cannot satisfy a requested operation."""
    code = "cache_error"


class CacheBudgetError(CacheError):
    """The download would push the cache over CLOUDPLAY_BUDGET_BYTES."""
    code = "budget_exceeded"


class InsufficientSpaceError(CacheError):
    """The download would leave less free disk than the safety reserve."""
    code = "insufficient_disk_space"


class UnknownSizeError(CacheError):
    """The asset size cannot be determined, so safety cannot be proven."""
    code = "size_unknown"


class UnsafeSourceError(StorageError):
    """The recorded cloud source is malformed or could inject options."""
    code = "unsafe_source"


class UnsupportedSourceError(StorageError):
    """The source is valid but not something this phase can pin."""
    code = "unsupported_source"


# ----------------------------------------------------------------------
# Configuration and path-safety helpers (module level so the API/UI and
# the eviction code share exactly one definition).
# ----------------------------------------------------------------------
def _env_bytes(name):
    """(value|None, error|None) for a byte-count environment variable."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None, None
    try:
        value = int(raw.strip())
    except ValueError:
        return None, f"{name} must be a whole number of bytes, got {raw!r}"
    if value < 0:
        return None, f"{name} must not be negative"
    return value, None


def budget_info() -> dict:
    """Effective cache budget and free-space reserve.  Never raises; an
    invalid environment value is reported in ``errors`` so pin_to_cache
    can fail closed instead of silently using a default."""
    errors = []
    budget, err = _env_bytes(ENV_BUDGET)
    if err:
        errors.append(err)
    min_free, err2 = _env_bytes(ENV_MIN_FREE)
    if err2:
        errors.append(err2)
    return {
        "budget_bytes": DEFAULT_BUDGET_BYTES if budget is None else budget,
        "budget_source": ("env " + ENV_BUDGET) if budget is not None else "default",
        "min_free_bytes": DEFAULT_MIN_FREE_BYTES if min_free is None else min_free,
        "min_free_source": ("env " + ENV_MIN_FREE) if min_free is not None else "default",
        "allow_unknown_size": os.environ.get(ENV_ALLOW_UNKNOWN, "") == "1",
        "errors": errors,
    }


def classify_cache_file(cache_dir, local_path, _root=None):
    """Decide what eviction may do with a recorded cache file.

    Returns ``(state, reason, resolved_path)`` where state is

    ``safe``       a regular file (not a symlink) inside *cache_dir*;
    ``missing``    inside *cache_dir* but the file is already gone;
    ``protected``  anything else: outside the cache, a symlink, a
                   directory or other non-regular file, a relative or
                   unreadable path.  Protected files are never deleted
                   and their bookkeeping is left untouched.
    """
    if not local_path:
        return "missing", "no local file recorded", None
    try:
        raw = Path(local_path)
        if not raw.is_absolute():
            return "protected", "recorded path is not absolute", None
        if raw.name in ("", ".", ".."):
            return "protected", "recorded path has no file name", None
        root = _root if _root is not None else Path(cache_dir).resolve()
        parent = raw.parent.resolve()
        if parent != root and root not in parent.parents:
            return "protected", "file is outside the cache directory", None
        target = parent / raw.name
        if target.is_symlink():
            return "protected", "path is a symbolic link", None
        if not target.exists():
            return "missing", "file no longer exists", target
        if not target.is_file():
            return "protected", "not a regular file", None
        return "safe", "", target
    except (OSError, RuntimeError) as exc:
        return "protected", f"path could not be inspected ({type(exc).__name__})", None


_REMOTE_SPEC = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\- ]*:")


def validate_source(source) -> str:
    """Reject sources that are empty, oversized, or could be read by
    rclone as an option or an inline backend definition."""
    if not isinstance(source, str) or not source.strip():
        raise UnsafeSourceError("asset has no cloud source path recorded")
    if len(source) > 1024 or any(c in source for c in "\x00\r\n"):
        raise UnsafeSourceError("cloud source path is malformed")
    if source.startswith("-"):
        raise UnsafeSourceError("cloud source path must not start with '-'")
    if source.startswith(":"):
        raise UnsafeSourceError(
            "inline rclone backend definitions (':backend,...:') are not accepted")
    return source


def _join_remote(base, rel):
    """Join a drive/account remote with a relative path.  A *rel* that is
    already a full ``remote:path`` spec is used as-is."""
    rel = (rel or "").strip()
    if not rel:
        return ""
    if _REMOTE_SPEC.match(rel) or rel.startswith("/") and not base:
        return rel
    if not base:
        return rel
    return base.rstrip("/") + "/" + rel.lstrip("/")


@contextmanager
def _conn(db_path=None):
    """Scoped SQLite connection with dict rows, matching src.db conventions."""
    if db_path is None:
        db_path = db.DEFAULT_DB_PATH
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        yield conn
    finally:
        conn.close()


class StorageManager:
    """Unified, protocol-agnostic cache interface with real rclone streaming."""

    def __init__(self, db_path=None, cache_dir=None):
        self.db_path = db_path or db.DEFAULT_DB_PATH
        self.cache_dir = Path(cache_dir) if cache_dir else self._default_cache_dir()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        # Serialises pin/evict so two requests cannot race past the budget
        # check or fight over the same temporary file.
        self._lock = threading.RLock()
        self._max_bytes_hint = None

    # ------------------------------------------------------------------
    # Cache location helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _default_cache_dir():
        """Cache root: CLOUDPLAY_CACHE env var, else ~/.cloudplay/cache."""
        env = os.environ.get("CLOUDPLAY_CACHE")
        return Path(env) if env else Path.home() / ".cloudplay" / "cache"

    # ------------------------------------------------------------------
    # Unified cache operations (real streaming)
    # ------------------------------------------------------------------
    def pin_to_cache(self, asset_id: int, asset_type: str) -> int:
        """Download *asset_id* into the local cache directory.

        Safety sequence (nothing large is created until every check passes):

        1. validate asset type / existence and the recorded cloud source;
        2. dedup: an existing regular file in the cache is reused; a symlink
           or other non-regular file at the target is refused;
        3. learn the remote size (``rclone lsjson --stat``), falling back to
           the catalogue size; unknown size is refused unless
           ``CLOUDPLAY_ALLOW_UNKNOWN_SIZE=1`` (then rclone ``--max-transfer``
           bounds the transfer);
        4. enforce ``CLOUDPLAY_BUDGET_BYTES`` against bytes already cached
           and ``CLOUDPLAY_MIN_FREE_BYTES`` against real free disk space;
        5. download to a ``.tmp`` file, re-check the real size, then
           atomically rename.  Any failure removes the temp file.

        Nothing is ever evicted or deleted to make room: if the asset does
        not fit, the pin is rejected and the caller decides what to evict.
        Returns the new (or existing) block id.
        """
        if asset_type not in VALID_ASSET_TYPES:
            raise StorageError(
                f"unknown asset_type {asset_type!r}; "
                f"choose from {VALID_ASSET_TYPES}"
            )
        if not self._asset_exists(asset_type, asset_id):
            raise AssetNotFoundError(
                f"{asset_type} {asset_id} does not exist in the catalogue"
            )

        with self._lock:
            source = validate_source(self._resolve_source(asset_type, asset_id))
            disk_path = self._local_path(asset_type, asset_id, source)

            state, reason, _ = classify_cache_file(self.cache_dir, disk_path)
            if state == "safe":
                return self._record_pin(asset_type, asset_id, disk_path, source)
            if state == "protected":
                raise CacheError(
                    f"cache target {disk_path} is not usable: {reason}")

            limit, size = self._check_capacity(asset_type, asset_id, source)

            tmp_path = disk_path.with_name(disk_path.name + ".tmp")
            self._cleanup_partials(disk_path)
            try:
                self._download(source, tmp_path, max_bytes=limit)
                if tmp_path.is_symlink() or not tmp_path.is_file():
                    raise CacheError(
                        "transfer produced no regular file (the source may "
                        "exceed the size limit or be a directory)")
                actual = tmp_path.stat().st_size
                if limit is not None and actual > limit:
                    raise CacheBudgetError(
                        f"downloaded file is {actual} bytes, above the "
                        f"{limit} byte allowance; discarded")
                digest = self._baseline_digest(tmp_path, asset_type, asset_id)
                tmp_path.replace(disk_path)  # atomic rename, same filesystem
            except BaseException:
                self._cleanup_partials(disk_path)
                raise

            return self._record_pin(asset_type, asset_id, disk_path, source,
                                    digest=digest)

    # ------------------------------------------------------------------
    # Budget / disk safety
    # ------------------------------------------------------------------
    def _remote_size(self, source: str) -> dict:
        """Remote metadata; isolated so tests can mock rclone."""
        return rclone_mod.stat_remote(source)

    def _catalogue_size(self, asset_type, asset_id):
        col = _SIZE_COLUMNS.get(asset_type)
        if not col:
            return None
        try:
            with _conn(self.db_path) as conn:
                row = conn.execute(
                    f"SELECT {col} AS s FROM {_ASSET_TABLES[asset_type]} "
                    f"WHERE {_ID_COLUMNS[asset_type]} = ?", (asset_id,)
                ).fetchone()
        except sqlite3.Error:
            return None
        v = row["s"] if row is not None else None
        return int(v) if isinstance(v, int) and v > 0 else None

    def capacity_snapshot(self) -> dict:
        """Current budget, cache usage and free disk, for the API/UI."""
        info = budget_info()
        used = self.used_bytes()
        try:
            free = shutil.disk_usage(self.cache_dir).free
        except OSError:
            free = None
        info.update({
            "used_bytes": used,
            "used_basis": "max(registered, physical)",
            "free_disk_bytes": free,
            "budget_remaining_bytes": max(info["budget_bytes"] - used, 0),
            "enforced": not info["errors"],
        })
        return info

    def _check_capacity(self, asset_type, asset_id, source):
        """Raise before any download if the asset cannot safely fit.

        Returns ``(max_bytes|None, known_size|None)``.  ``max_bytes`` is the
        largest transfer allowed (passed to rclone ``--max-transfer``).
        """
        info = budget_info()
        if info["errors"]:
            raise CacheError("; ".join(info["errors"]))

        meta = self._remote_size(source)
        if meta.get("is_dir"):
            raise UnsupportedSourceError(
                "the cloud source is a directory; only single-file assets "
                "can be pinned")
        size = meta.get("size")
        size_origin = "remote"
        if size is None:
            size = self._catalogue_size(asset_type, asset_id)
            size_origin = "catalogue"

        used = self.used_bytes()
        headroom = info["budget_bytes"] - used
        try:
            free = shutil.disk_usage(self.cache_dir).free
        except OSError as exc:
            raise CacheError(f"cannot read free disk space: {exc}") from exc
        disk_room = free - info["min_free_bytes"]
        allowance = min(headroom, disk_room)

        if size is None:
            if not info["allow_unknown_size"]:
                raise UnknownSizeError(
                    "the asset size is unknown (remote did not report it: "
                    f"{meta.get('error') or 'no size'}); refusing to download. "
                    f"Set {ENV_ALLOW_UNKNOWN}=1 to allow a transfer bounded by "
                    "the remaining budget/disk allowance.")
            if allowance <= 0:
                self._raise_for(size_unknown=True, headroom=headroom,
                                disk_room=disk_room, info=info)
            return allowance, None

        if size > headroom:
            raise CacheBudgetError(
                f"asset is {size} bytes ({size_origin} size) but only "
                f"{max(headroom, 0)} bytes remain in the {info['budget_bytes']} "
                f"byte cache budget ({used} used)")
        if size > disk_room:
            raise InsufficientSpaceError(
                f"asset is {size} bytes ({size_origin} size) but only "
                f"{max(disk_room, 0)} bytes may be used: {free} bytes free "
                f"minus the {info['min_free_bytes']} byte reserve")
        # Tolerate a catalogue size that is a slight under-estimate: still
        # bound the real transfer by the allowance, never by the estimate.
        return allowance, size

    @staticmethod
    def _raise_for(size_unknown, headroom, disk_room, info):
        if headroom <= 0:
            raise CacheBudgetError("cache budget is exhausted")
        raise InsufficientSpaceError(
            "free disk space is at or below the safety reserve")

    @staticmethod
    def _cleanup_partials(disk_path: Path) -> None:
        """Remove leftover temp/partial files for one cache target."""
        for suffix in (".tmp", ".partial"):
            leftover = disk_path.with_name(disk_path.name + suffix)
            try:
                if leftover.is_symlink() or leftover.is_file():
                    leftover.unlink()
            except OSError:
                pass
        # rclone's own partials look like "<name>.<random>.partial"
        try:
            for extra in disk_path.parent.glob(disk_path.name + ".*.partial"):
                if extra.is_file() and not extra.is_symlink():
                    extra.unlink()
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Physical accounting, access tracking, locks, verification
    # ------------------------------------------------------------------
    def _block_rows(self):
        with _conn(self.db_path) as conn:
            return [{"block_id": int(r["block_id"]), "length": r["length"],
                     "locked": bool(r["lru_locked"]), "local_path": r["local_path"]}
                    for r in conn.execute(
                        "SELECT b.block_id, b.length, b.lru_locked, "
                        "(SELECT local_path FROM cache_locations l "
                        " WHERE l.block_id = b.block_id LIMIT 1) AS local_path "
                        "FROM cache_blocks b")]

    def physical_report(self) -> dict:
        """Registered vs physical vs temporary vs orphan vs protected bytes."""
        try:
            free = shutil.disk_usage(self.cache_dir).free
        except OSError:
            free = None
        return cache_audit.account(self.cache_dir, self._block_rows(), free)

    def used_bytes(self) -> int:
        """Bytes counted against the budget: the larger of what the
        database registers and what is physically on disk, so orphans and
        interrupted transfers cannot hide from the budget."""
        rep = cache_audit.account(self.cache_dir, self._block_rows())
        return max(rep["registered_bytes"], rep["physical_bytes"])

    def touch_block(self, block_id: int) -> bool:
        """Record an app-level use of a block (drives LRU order)."""
        with self._lock, _conn(self.db_path) as conn:
            n = conn.execute(
                "UPDATE cache_blocks SET last_accessed_at = "
                "strftime('%Y-%m-%dT%H:%M:%fZ','now'), "
                "access_count = access_count + 1 WHERE block_id = ?",
                (int(block_id),)).rowcount
            conn.commit()
        return bool(n)

    def set_block_lock(self, block_id: int, locked: bool) -> bool:
        """Lock a block so neither LRU nor exact eviction removes it."""
        with self._lock, _conn(self.db_path) as conn:
            n = conn.execute("UPDATE cache_blocks SET lru_locked = ? "
                             "WHERE block_id = ?",
                             (1 if locked else 0, int(block_id))).rowcount
            conn.commit()
        return bool(n)

    def _catalogue_checksum(self, asset_type, asset_id):
        if asset_type == ASSET_TYPE_AI_MODEL:
            with _conn(self.db_path) as conn:
                r = conn.execute("SELECT checksum FROM ai_models "
                                 "WHERE model_id = ?", (asset_id,)).fetchone()
            return r["checksum"] if r else None
        return None

    def verify_block(self, block_id: int) -> dict:
        """Real SHA-256 verification of one block; stores the result."""
        with self._lock, _conn(self.db_path) as conn:
            blk = conn.execute(
                "SELECT block_id, asset_type, asset_id, length, sha256 "
                "FROM cache_blocks WHERE block_id = ?",
                (int(block_id),)).fetchone()
            if blk is None:
                return {"block_id": int(block_id), "state": "Failed",
                        "reason": "no such cache block", "sha256": None,
                        "source": None}
            locs = conn.execute("SELECT local_path FROM cache_locations "
                                "WHERE block_id = ?", (int(block_id),)).fetchall()
            res = {"state": cache_audit.FAILED, "sha256": None, "source": None,
                   "reason": "no cache location recorded"}
            if locs:
                state, reason, target = classify_cache_file(
                    self.cache_dir, locs[0]["local_path"])
                if state == "safe":
                    res = cache_audit.verify_file(
                        target, blk["length"],
                        self._catalogue_checksum(blk["asset_type"], int(blk["asset_id"])),
                        blk["sha256"])
                elif state == "protected":
                    res["reason"] = f"not verified, protected path: {reason}"
                else:
                    res["reason"] = "cache file is missing"
            conn.execute(
                "UPDATE cache_blocks SET verify_state = ?, verified_at = "
                "strftime('%Y-%m-%dT%H:%M:%SZ','now') WHERE block_id = ?",
                (res["state"], int(block_id)))
            conn.commit()
        return {"block_id": int(block_id), **res}

    def _baseline_digest(self, file_path, asset_type, asset_id):
        """Hash a freshly cached file; refuse it if it contradicts a
        catalogue checksum.  Raises CacheError (caller discards the file)."""
        digest = cache_audit.sha256_file(file_path)
        want = self._catalogue_checksum(asset_type, asset_id)
        if cache_audit.is_sha256(want) and want.lower() != digest:
            raise CacheError(
                "downloaded file does not match the catalogue SHA-256 "
                f"(expected {want.lower()[:12]}..., got {digest[:12]}...); discarded")
        return digest

    # ------------------------------------------------------------------
    # Eviction
    # ------------------------------------------------------------------
    def evict_block(self, block_id: int) -> dict:
        """Evict exactly one cache block.

        Result ``status``:

        ``evicted``              file deleted, bookkeeping removed;
        ``stale_record_removed`` no file was left to delete (already gone or
                                 never recorded); only the stale rows were
                                 removed;
        ``protected``            a recorded path is outside the cache, a
                                 symlink or not a regular file: NOTHING was
                                 deleted and bookkeeping is untouched;
        ``failed``               the file could not be deleted; bookkeeping
                                 is untouched;
        ``not_found``            no such block.

        Only files inside the cache directory are ever unlinked, never cloud
        originals.
        """
        with self._lock, _conn(self.db_path) as conn:
            blk = conn.execute(
                "SELECT block_id, asset_type, asset_id FROM cache_blocks "
                "WHERE block_id = ?", (int(block_id),)).fetchone()
            if blk is None:
                return {"block_id": int(block_id), "status": "not_found",
                        "reason": "no such cache block", "freed_bytes": 0}
            asset_type, asset_id = blk["asset_type"], int(blk["asset_id"])
            out = {"block_id": int(block_id), "asset_type": asset_type,
                   "asset_id": asset_id, "freed_bytes": 0}
            if conn.execute("SELECT lru_locked FROM cache_blocks WHERE "
                            "block_id = ?", (int(block_id),)).fetchone()[0]:
                return {**out, "status": "locked",
                        "reason": "block is locked; unlock it before evicting"}

            locs = conn.execute(
                "SELECT local_path FROM cache_locations WHERE block_id = ?",
                (int(block_id),)).fetchall()
            plan = []
            for loc in locs:
                state, reason, target = classify_cache_file(
                    self.cache_dir, loc["local_path"])
                if state == "protected":
                    return {**out, "status": "protected", "reason": reason}
                plan.append((state, target))

            freed, deleted = 0, 0
            for state, target in plan:
                if state != "safe":
                    continue
                try:
                    size = target.stat().st_size
                    target.unlink()
                    freed += size
                    deleted += 1
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    return {**out, "status": "failed",
                            "reason": f"could not delete file ({type(exc).__name__})",
                            "freed_bytes": freed}

            conn.execute("DELETE FROM cache_locations WHERE block_id = ?",
                         (int(block_id),))
            conn.execute("DELETE FROM cache_blocks WHERE block_id = ?",
                         (int(block_id),))
            remaining = conn.execute(
                "SELECT COUNT(*) AS c FROM cache_blocks "
                "WHERE asset_type = ? AND asset_id = ?",
                (asset_type, asset_id)).fetchone()["c"]
            if remaining == 0:
                conn.execute(
                    "DELETE FROM cache_jobs WHERE asset_type = ? AND asset_id = ?",
                    (asset_type, asset_id))
                conn.execute(
                    f"UPDATE {_ASSET_TABLES[asset_type]} SET local_status = "
                    f"'Not Cached' WHERE {_ID_COLUMNS[asset_type]} = ?",
                    (asset_id,))
            elif (self._manifest_dir() / f"{asset_type}-{asset_id}.json").is_file():
                conn.execute(                   # a multi-file asset lost a member
                    f"UPDATE {_ASSET_TABLES[asset_type]} SET local_status = "
                    f"'Partial' WHERE {_ID_COLUMNS[asset_type]} = ? "
                    f"AND local_status = 'Cached'", (asset_id,))
            conn.commit()
        if deleted:
            return {**out, "status": "evicted", "reason": "", "freed_bytes": freed}
        return {**out, "status": "stale_record_removed",
                "reason": "no cache file remained; stale record removed"}

    def evict_lru_detailed(self, asset_type: str) -> dict:
        """Evict the oldest *safely evictable* block of *asset_type*.

        Protected and failing blocks are skipped (left untouched); stale
        records met on the way are cleaned.  Reports everything it did.
        """
        if asset_type not in VALID_ASSET_TYPES:
            raise StorageError(
                f"unknown asset_type {asset_type!r}; "
                f"choose from {VALID_ASSET_TYPES}"
            )
        with _conn(self.db_path) as conn:
            ids = [int(r["block_id"]) for r in conn.execute(
                "SELECT block_id FROM cache_blocks WHERE asset_type = ? "
                "AND lru_locked = 0 "
                "ORDER BY COALESCE(last_accessed_at, cached_at) ASC, "
                "cached_at ASC, block_id ASC", (asset_type,))]
        result = {"asset_type": asset_type, "evicted": None,
                  "stale_removed": [], "skipped": []}
        for bid in ids:
            r = self.evict_block(bid)
            if r["status"] == "evicted":
                result["evicted"] = r
                break
            if r["status"] == "stale_record_removed":
                result["stale_removed"].append(r)
            else:
                result["skipped"].append(r)
        return result

    def evict_lru(self, asset_type: str) -> int:
        """Backward-compatible: evict the oldest safely evictable block.

        Returns 1 only if a cache file was really deleted, else 0.  Blocks
        pointing outside the cache are skipped, never counted as evicted
        and keep their bookkeeping.
        """
        return 1 if self.evict_lru_detailed(asset_type)["evicted"] else 0

    def verify_integrity(self, asset_id: int, asset_type: str) -> dict:
        """Audit *asset_id*: catalogue existence, cached blocks and a real
        SHA-256 check of every block (see ``cache_audit.verify_file``).

        ``integrity_ok`` is True only when the asset exists, has blocks and
        every block is *Verified*.  ``state`` is Verified / Failed /
        Unavailable (no hash to compare with) / NotCached.
        """
        if asset_type not in VALID_ASSET_TYPES:
            return {"asset_id": asset_id, "asset_type": asset_type,
                    "exists": False, "cached_blocks": 0, "state": "Failed",
                    "integrity_ok": False, "blocks": [],
                    "problems": [f"unknown asset_type {asset_type!r}"]}
        exists = self._asset_exists(asset_type, asset_id)
        with _conn(self.db_path) as conn:
            ids = [int(r["block_id"]) for r in conn.execute(
                "SELECT block_id FROM cache_blocks WHERE asset_type = ? "
                "AND asset_id = ? ORDER BY block_id", (asset_type, asset_id))]
        problems, blocks = [], [self.verify_block(i) for i in ids]
        if not exists:
            problems.append(f"{asset_type} {asset_id} not found in catalogue")
        if exists and not ids:
            problems.append(f"no cached blocks for {asset_type} {asset_id}")
        for b in blocks:
            if b["state"] != cache_audit.VERIFIED:
                problems.append(f"block {b['block_id']}: {b['state']} - {b['reason']}")
        states = {b["state"] for b in blocks}
        if not exists or cache_audit.FAILED in states:
            state = cache_audit.FAILED
        elif not blocks:
            state = "NotCached"
        elif cache_audit.UNAVAILABLE in states:
            state = cache_audit.UNAVAILABLE
        else:
            state = cache_audit.VERIFIED
        return {"asset_id": asset_id, "asset_type": asset_type,
                "exists": exists, "cached_blocks": len(ids), "state": state,
                "integrity_ok": exists and bool(blocks) and state == cache_audit.VERIFIED,
                "blocks": blocks, "problems": problems}

    def dependency_plan(self, agent_id: int) -> dict:
        """Read-only plan: what an agent needs cached (nothing is run or
        downloaded here).  Lists the model the agent is bound to and every
        skill attached to it, each with its own state:

        ``cached``     a cache block exists;
        ``ready``      not cached, a usable cloud source is recorded;
        ``unavailable`` cannot be pinned (``reason`` says why).
        """
        if not self._asset_exists(ASSET_TYPE_AI_AGENT, agent_id):
            raise AssetNotFoundError(f"agent {agent_id} not found")
        with _conn(self.db_path) as conn:
            agent = conn.execute(
                "SELECT agent_id, name, model_id FROM ai_agents "
                "WHERE agent_id = ?", (agent_id,)).fetchone()
            model = (conn.execute(
                "SELECT model_id, name FROM ai_models WHERE model_id = ?",
                (agent["model_id"],)).fetchone()
                if agent["model_id"] else None)
            skills = conn.execute(
                "SELECT skill_id, name FROM skills WHERE agent_id = ? "
                "ORDER BY skill_id", (agent_id,)).fetchall()

        def item(role, atype, aid, name):
            row = {"role": role, "asset_type": atype, "asset_id": aid,
                   "name": name, "state": "unavailable", "reason": ""}
            if self.cache_block_count(atype, aid) > 0:
                row["state"] = "cached"
                return row
            try:
                validate_source(self._resolve_source(atype, aid))
                row["state"] = "ready"
            except StorageError as exc:
                row["reason"] = str(exc)
            return row

        items = []
        if model is not None:
            items.append(item("model", ASSET_TYPE_AI_MODEL,
                              int(model["model_id"]), model["name"]))
        elif agent["model_id"]:
            items.append({"role": "model", "asset_type": ASSET_TYPE_AI_MODEL,
                          "asset_id": int(agent["model_id"]), "name": None,
                          "state": "unavailable",
                          "reason": "the referenced model is not in the catalogue"})
        for sk in skills:
            items.append(item("skill", ASSET_TYPE_SKILL,
                              int(sk["skill_id"]), sk["name"]))
        return {"agent_id": int(agent["agent_id"]), "agent_name": agent["name"],
                "dependencies": items,
                "note": "Planning only: nothing is executed or downloaded."}

    # ------------------------------------------------------------------
    # Read-only helpers
    # ------------------------------------------------------------------
    def list_cached_blocks(self, asset_type=None, asset_id=None):
        """Every cache_blocks row as a dict, optionally filtered."""
        with _conn(self.db_path) as conn:
            if asset_type is not None and asset_id is not None:
                rows = conn.execute(
                    "SELECT * FROM cache_blocks "
                    "WHERE asset_type = ? AND asset_id = ? "
                    "ORDER BY path, offset",
                    (asset_type, asset_id),
                ).fetchall()
            elif asset_type is not None:
                rows = conn.execute(
                    "SELECT * FROM cache_blocks "
                    "WHERE asset_type = ? ORDER BY path, offset",
                    (asset_type,),
                ).fetchall()
            elif asset_id is not None:
                rows = conn.execute(
                    "SELECT * FROM cache_blocks "
                    "WHERE asset_id = ? ORDER BY path, offset",
                    (asset_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM cache_blocks ORDER BY path, offset"
                ).fetchall()
        return [dict(row) for row in rows]

    def cache_stats(self, asset_type=None):
        """(used_bytes, block_count, distinct_assets) summary."""
        with _conn(self.db_path) as conn:
            if asset_type is not None:
                used = conn.execute(
                    "SELECT COALESCE(SUM(length), 0) AS s, "
                    "COUNT(*) AS c FROM cache_blocks "
                    "WHERE asset_type = ?", (asset_type,)
                ).fetchone()
                assets = conn.execute(
                    "SELECT COUNT(DISTINCT asset_id) AS c FROM cache_blocks "
                    "WHERE asset_type = ?", (asset_type,)
                ).fetchone()["c"]
            else:
                used = conn.execute(
                    "SELECT COALESCE(SUM(length), 0) AS s, COUNT(*) AS c "
                    "FROM cache_blocks"
                ).fetchone()
                assets = conn.execute(
                    "SELECT COUNT(DISTINCT asset_id) AS c FROM cache_blocks"
                ).fetchone()["c"]
        return int(used["s"]), int(used["c"]), int(assets)

    def asset_local_status(self, asset_type: str, asset_id: int) -> str:
        """Read-only view of an asset's cache presence."""
        if asset_type not in VALID_ASSET_TYPES:
            raise StorageError(
                f"unknown asset_type {asset_type!r}; "
                f"choose from {VALID_ASSET_TYPES}"
            )
        table = _ASSET_TABLES[asset_type]
        id_col = _ID_COLUMNS[asset_type]
        with _conn(self.db_path) as conn:
            row = conn.execute(
                f"SELECT local_status FROM {table} WHERE {id_col} = ?",
                (asset_id,),
            ).fetchone()
        return row["local_status"] if row is not None else "Not Cached"

    def asset_is_cached(self, asset_type: str, asset_id: int) -> bool:
        """True when at least one cache block is registered for the asset."""
        if asset_type not in VALID_ASSET_TYPES:
            raise StorageError(
                f"unknown asset_type {asset_type!r}; "
                f"choose from {VALID_ASSET_TYPES}"
            )
        return self.cache_block_count(asset_type, asset_id) > 0

    def cache_block_count(self, asset_type: str, asset_id: int) -> int:
        """Number of rows registered for one asset."""
        with _conn(self.db_path) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM cache_blocks "
                "WHERE asset_type = ? AND asset_id = ?",
                (asset_type, asset_id),
            ).fetchone()
        return int(row["c"])

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _asset_exists(self, asset_type: str, asset_id: int) -> bool:
        with _conn(self.db_path) as conn:
            row = conn.execute(
                f"SELECT 1 FROM {_ASSET_TABLES[asset_type]} "
                f"WHERE {_ID_COLUMNS[asset_type]} = ? LIMIT 1",
                (asset_id,),
            ).fetchone()
        return row is not None

    @staticmethod
    def _model_drive_base(conn, model_id):
        """Remote path of the drive that holds *model_id*, if known."""
        if not model_id:
            return ""
        row = conn.execute(
            "SELECT drive_id FROM ai_models WHERE model_id = ?",
            (model_id,)).fetchone()
        if row is None or not row["drive_id"]:
            return ""
        vd = conn.execute(
            "SELECT remote_path FROM virtual_drives WHERE drive_id = ?",
            (row["drive_id"],)).fetchone()
        return (vd["remote_path"] or "") if vd else ""

    def _resolve_source(self, asset_type: str, asset_id: int) -> str:
        """Return the rclone source recorded for *asset_id*.

        No remote name or folder is invented.  Sources come only from
        catalogue data:

        * game  -> ``games.cloud_path`` verbatim;
        * model -> ``<virtual drive remote_path>/<model_path>`` or the
          bare ``model_path`` (which must itself be ``remote:path``);
        * agent -> ``ai_agents.manifest_path``;
        * skill -> ``skills.skill_directory`` (must name a single file).

        A relative agent/skill path is joined to the drive of the model the
        agent uses.  When nothing usable is recorded
        :class:`UnsupportedSourceError` is raised.
        """
        with _conn(self.db_path) as conn:
            if asset_type == ASSET_TYPE_GAME:
                row = conn.execute(
                    "SELECT cloud_path FROM games WHERE game_id = ?",
                    (asset_id,)).fetchone()
                if row is None:
                    raise AssetNotFoundError(f"game {asset_id} not found")
                return row["cloud_path"] or ""

            if asset_type == ASSET_TYPE_AI_MODEL:
                row = conn.execute(
                    "SELECT drive_id, model_path FROM ai_models "
                    "WHERE model_id = ?", (asset_id,)).fetchone()
                if row is None:
                    raise AssetNotFoundError(f"model {asset_id} not found")
                model_path = row["model_path"] or ""
                if row["drive_id"]:
                    vd = conn.execute(
                        "SELECT remote_path FROM virtual_drives "
                        "WHERE drive_id = ?", (row["drive_id"],)).fetchone()
                    if vd and vd["remote_path"]:
                        return _join_remote(vd["remote_path"], model_path)
                return model_path

            if asset_type == ASSET_TYPE_AI_AGENT:
                row = conn.execute(
                    "SELECT manifest_path, model_id FROM ai_agents "
                    "WHERE agent_id = ?", (asset_id,)).fetchone()
                if row is None:
                    raise AssetNotFoundError(f"agent {asset_id} not found")
                rel = (row["manifest_path"] or "").strip()
                if not rel:
                    raise UnsupportedSourceError(
                        f"agent {asset_id} has no cloud manifest path recorded")
                return _join_remote(
                    self._model_drive_base(conn, row["model_id"]), rel)

            if asset_type == ASSET_TYPE_SKILL:
                row = conn.execute(
                    "SELECT s.skill_directory AS d, a.model_id AS m "
                    "FROM skills s LEFT JOIN ai_agents a "
                    "ON a.agent_id = s.agent_id WHERE s.skill_id = ?",
                    (asset_id,)).fetchone()
                if row is None:
                    raise AssetNotFoundError(f"skill {asset_id} not found")
                rel = (row["d"] or "").strip()
                if not rel:
                    raise UnsupportedSourceError(
                        f"skill {asset_id} has no cloud path recorded")
                return _join_remote(self._model_drive_base(conn, row["m"]), rel)

        raise StorageError(f"unknown asset_type {asset_type!r}")

    def _is_inside_cache(self, path: Path) -> bool:
        """True only if *path* resolves to a regular file under cache_dir.

        Symlinks are resolved first, so a link planted in the cache that
        points at a file elsewhere is refused as well.
        """
        try:
            resolved = Path(path).resolve()
            root = self.cache_dir.resolve()
            return resolved != root and root in resolved.parents
        except (OSError, RuntimeError):
            return False

    def _local_path(self, asset_type: str, asset_id: int, source: str) -> Path:
        """One app-owned cache file for the asset, on the local disk."""
        name = Path(source.rstrip("/")).name
        name = name.split(":")[-1] if ":" in name else name
        if name in ("", ".", ".."):
            name = f"{asset_type}-{asset_id}.bin"
        return self.cache_dir / asset_type / str(asset_id) / name

    def _download(self, source: str, dest: Path, max_bytes=None) -> None:
        """Stream *source* into *dest* through the rclone CLI (copyto only;
        never ``sync``/``move``/``delete`` - cloud originals are untouched)."""
        validate_source(source)
        exe = rclone_mod._find_rclone()
        if exe is None:
            raise StorageError(
                "rclone is not installed or not on PATH; "
                "cannot stream assets into the cache"
            )
        dest.parent.mkdir(parents=True, exist_ok=True)
        cmd = [exe, "copyto"]
        if max_bytes is not None:
            # --max-transfer (NOT --max-size): real rclone rejects --max-size
            # together with copyto of a single file ("can't limit to single
            # files when using filters").  --max-transfer aborts the copy once
            # the limit is exceeded and leaves no destination file.
            cmd += ["--max-transfer", str(max(int(max_bytes), 0))]
        cmd += ["--", source, str(dest)]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired as exc:
            raise CacheError("rclone copyto timed out after 600 seconds") from exc
        except OSError as exc:
            raise StorageError(f"could not run rclone: {exc}") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise CacheError(
                f"rclone copyto {source} failed (rc={proc.returncode}): "
                f"{detail or 'unknown error'}"
            )

    # ------------------------------------------------------------------
    # Multi-file assets (manifest transfer)
    # ------------------------------------------------------------------
    def _list_remote(self, source):
        """Recursive file listing of a remote directory; isolated for tests."""
        return rclone_mod.list_remote_files(source)

    def _staging_dir(self, asset_type, asset_id):
        return self.cache_dir / ".staging" / f"{asset_type}-{asset_id}"

    def _manifest_dir(self):
        return self.cache_dir / ".manifests"

    def _check_bytes(self, needed):
        """Budget + free-disk check for *needed* additional bytes."""
        info = budget_info()
        if info["errors"]:
            raise CacheError("; ".join(info["errors"]))
        used = self.used_bytes()
        headroom = info["budget_bytes"] - used
        try:
            free = shutil.disk_usage(self.cache_dir).free
        except OSError as exc:
            raise CacheError(f"cannot read free disk space: {exc}") from exc
        disk_room = free - info["min_free_bytes"]
        if needed > headroom:
            raise CacheBudgetError(
                f"asset needs {needed} more bytes but only {max(headroom, 0)} remain "
                f"in the {info['budget_bytes']} byte cache budget ({used} used)")
        if needed > disk_room:
            raise InsufficientSpaceError(
                f"asset needs {needed} more bytes but only {max(disk_room, 0)} may be "
                f"used: {free} free minus the {info['min_free_bytes']} byte reserve")

    def transfer_status(self, asset_type, asset_id):
        """State of an in-progress/failed multi-file transfer, or None."""
        return manifest_mod.load_state(
            self._manifest_dir() / f"{asset_type}-{asset_id}.state.json")

    def pin_manifest(self, asset_type, asset_id, manifest=None, progress=None):
        """Pin a directory-shaped asset file by file.

        Downloads into ``.staging`` (counted as temporary by the physical
        accounting), verifies every file, and only then swaps the directory
        into place and registers one block per file.  Until that moment the
        asset stays ``Not Cached``/``Partial`` and is never reported ready.
        A retry resumes at file granularity.
        """
        if asset_type not in VALID_ASSET_TYPES:
            raise CacheError(f"unknown asset_type {asset_type!r}")
        if not self._asset_exists(asset_type, asset_id):
            raise AssetNotFoundError(f"{asset_type} {asset_id} not found")
        with self._lock:
            source = validate_source(self._resolve_source(asset_type, asset_id))
            if manifest is None:
                try:
                    manifest = manifest_mod.manifest_from_listing(self._list_remote(source))
                except manifest_mod.ManifestError as exc:
                    raise CacheError(f"cannot build a manifest: {exc}") from exc
            else:
                try:
                    manifest = manifest_mod.parse_manifest(manifest)
                except manifest_mod.ManifestError as exc:
                    raise CacheError(f"invalid manifest: {exc}") from exc
            if asset_type == ASSET_TYPE_AI_MODEL:
                with _conn(self.db_path) as conn:
                    fmt = conn.execute("SELECT format FROM ai_models WHERE model_id = ?",
                                       (asset_id,)).fetchone()[0]
                bad = manifest_mod.check_model_layout(manifest, fmt)
                if bad:
                    raise CacheError("model layout incomplete: " + "; ".join(bad))

            staging = self._staging_dir(asset_type, asset_id)
            mdir = self._manifest_dir()
            for d in (self.cache_dir, staging.parent, mdir):
                d.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(d, 0o700)
                except OSError:
                    pass
            state_path = mdir / f"{asset_type}-{asset_id}.state.json"
            key = f"{source}|{manifest['total_bytes']}|{len(manifest['files'])}"
            already = 0
            prior = manifest_mod.load_state(state_path)
            if prior and prior.get("key") == key:
                already = sum(v["size"] for v in prior["files"].values()
                              if v["status"] == "verified")
            self._check_bytes(max(manifest["total_bytes"] - already, 0))

            def dl(src, dest):
                self._download(src, dest)

            manifest_mod.transfer(manifest, source, staging, state_path, dl,
                                  key=key, progress=progress)
            return self._finalize_manifest(asset_type, asset_id, manifest,
                                           source, staging, state_path)

    def _finalize_manifest(self, asset_type, asset_id, manifest, source,
                           staging, state_path):
        table, id_col = _ASSET_TABLES[asset_type], _ID_COLUMNS[asset_type]
        final = self.cache_dir / asset_type / str(asset_id)
        old = staging.parent / f"{asset_type}-{asset_id}.old"
        state = manifest_mod.load_state(state_path)
        final.parent.mkdir(parents=True, exist_ok=True)
        moved_old = False
        if old.exists():
            shutil.rmtree(old)
        if final.is_symlink():
            raise CacheError("refusing to replace a symlinked cache directory")
        if final.exists():
            os.replace(final, old)
            moved_old = True
        try:
            os.replace(staging, final)
            with _conn(self.db_path) as conn:
                conn.execute("DELETE FROM cache_locations WHERE asset_type = ? "
                             "AND asset_id = ?", (asset_type, asset_id))
                conn.execute("DELETE FROM cache_blocks WHERE asset_type = ? "
                             "AND asset_id = ?", (asset_type, asset_id))
                for f in manifest["files"]:
                    sha = state["files"][f["path"]]["sha256"]
                    cur = conn.execute(
                        "INSERT INTO cache_blocks (asset_type, game_id, asset_id, path, "
                        "offset, length, cached_at, sha256, sha256_source, "
                        "last_accessed_at, access_count) VALUES (?, 0, ?, ?, 0, ?, "
                        "datetime('now'), ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'), 1)",
                        (asset_type, asset_id, f"{asset_type}/{asset_id}/{f['path']}",
                         f["size"], sha, "manifest" if f["sha256"] else "baseline"))
                    conn.execute(
                        "INSERT INTO cache_locations (block_id, asset_type, asset_id, "
                        "display_path, local_path) VALUES (?, ?, ?, ?, ?)",
                        (int(cur.lastrowid), asset_type, asset_id, f["path"],
                         str(final / f["path"])))
                conn.execute(f"UPDATE {table} SET local_status = 'Cached' "
                             f"WHERE {id_col} = ?", (asset_id,))
                conn.commit()
        except BaseException:
            # roll the directory swap back; the DB transaction was not committed
            try:
                if final.exists():
                    os.replace(final, staging)
                if moved_old:
                    os.replace(old, final)
            except OSError:
                pass
            raise
        if moved_old:
            shutil.rmtree(old, ignore_errors=True)
        mf = self._manifest_dir() / f"{asset_type}-{asset_id}.json"
        tmp = mf.with_name(mf.name + ".w")
        tmp.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, mf)
        try:
            state_path.unlink()
        except OSError:
            pass
        return {"asset_type": asset_type, "asset_id": asset_id,
                "files": len(manifest["files"]), "bytes": manifest["total_bytes"],
                "status": "Cached"}

    def asset_readiness(self, asset_type, asset_id):
        """Is a multi-file asset fully ready?  Re-checks size on disk."""
        mf = self._manifest_dir() / f"{asset_type}-{asset_id}.json"
        try:
            manifest = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"ready": False, "reason": "no manifest recorded",
                    "missing_required": [], "files_present": 0, "files_total": 0}
        base = self.cache_dir / asset_type / str(asset_id)
        present = {}
        for f in manifest["files"]:
            try:
                p = manifest_mod.safe_join(base, f["path"])
                if p.is_file() and not p.is_symlink():
                    present[f["path"]] = p.stat().st_size
            except (manifest_mod.ManifestError, OSError):
                pass
        return manifest_mod.readiness(manifest, present)

    def _record_pin(self, asset_type: str, asset_id: int,
                    disk_path: Path, source: str, digest=None) -> int:
        """Persist one cached asset, reusing its block if one exists.

        ``cache_blocks.path`` is namespaced ``<type>/<id>/<file>`` so two
        assets with the same file name from different remotes no longer
        collide on UNIQUE(game_id, path, offset).  Re-pinning updates the
        single location row instead of adding duplicates.
        """
        table = _ASSET_TABLES[asset_type]
        id_col = _ID_COLUMNS[asset_type]
        filename = disk_path.name
        block_path = f"{asset_type}/{asset_id}/{filename}"
        size = disk_path.stat().st_size

        with _conn(self.db_path) as conn:
            row = conn.execute(
                "SELECT block_id FROM cache_blocks "
                "WHERE asset_type = ? AND asset_id = ? AND offset = 0 "
                "ORDER BY block_id LIMIT 1", (asset_type, asset_id)).fetchone()
            if row is not None:
                block_id = int(row["block_id"])
                conn.execute("UPDATE cache_blocks SET length = ? "
                             "WHERE block_id = ?", (size, block_id))
                if digest:
                    conn.execute(
                        "UPDATE cache_blocks SET sha256 = ?, sha256_source = "
                        "'baseline', verify_state = NULL, verified_at = NULL "
                        "WHERE block_id = ?", (digest, block_id))
            else:
                cur = conn.execute(
                    "INSERT INTO cache_blocks (asset_type, game_id, asset_id, "
                    "path, offset, length, cached_at, sha256, sha256_source) "
                    "VALUES (?, 0, ?, ?, 0, ?, datetime('now'), ?, ?)",
                    (asset_type, asset_id, block_path, size, digest,
                     "baseline" if digest else None))
                block_id = int(cur.lastrowid)
            conn.execute(
                "UPDATE cache_blocks SET last_accessed_at = "
                "strftime('%Y-%m-%dT%H:%M:%fZ','now'), "
                "access_count = access_count + 1 WHERE block_id = ?",
                (block_id,))

            updated = conn.execute(
                "UPDATE cache_locations SET local_path = ?, display_path = ? "
                "WHERE block_id = ?",
                (str(disk_path), block_path, block_id)).rowcount
            if not updated:
                conn.execute(
                    "INSERT INTO cache_locations (block_id, asset_type, "
                    "asset_id, display_path, local_path) VALUES (?,?,?,?,?)",
                    (block_id, asset_type, asset_id, block_path, str(disk_path)))

            if not conn.execute(
                    "SELECT 1 FROM cache_jobs WHERE asset_type = ? "
                    "AND asset_id = ? AND block_path = ? LIMIT 1",
                    (asset_type, asset_id, str(disk_path))).fetchone():
                conn.execute(
                    "INSERT INTO cache_jobs (asset_type, asset_id, block_path, "
                    "status) VALUES (?, ?, ?, 'pinned')",
                    (asset_type, asset_id, str(disk_path)))
            conn.execute(
                f"UPDATE {table} SET local_status = 'Cached' WHERE {id_col} = ?",
                (asset_id,))
            conn.commit()
        return block_id
