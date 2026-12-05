"""Physical cache accounting and SHA-256 verification (Phase 5.2).

Pure helpers: no database access, nothing here deletes anything.

Accounting vocabulary (all in bytes):

registered  sum of ``cache_blocks.length`` - what the database *claims*.
physical    regular files actually present under the cache directory
            (symlinks are never followed and never counted).
temporary   ``*.tmp`` / ``*.partial`` leftovers of interrupted transfers.
orphan      regular files that no cache record points at (and are not
            temporary).  They are *reported*, never deleted silently.
protected   registered bytes whose block is locked against eviction.
"""
import hashlib
import os
from pathlib import Path

CHUNK = 1024 * 1024          # 1 MiB: bounded memory on a 2.8 GiB machine
TEMP_SUFFIXES = (".tmp", ".partial")
ORPHAN_LIST_LIMIT = 50

VERIFIED = "Verified"
FAILED = "Failed"
UNAVAILABLE = "Unavailable"


def is_sha256(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdefABCDEF" for c in value))


def sha256_file(path, chunk=CHUNK) -> str:
    """Stream *path* through SHA-256 (never reads the whole file at once)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            buf = fh.read(chunk)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _is_temp(name: str) -> bool:
    return name.endswith(TEMP_SUFFIXES) or ".partial" in name


def scan_physical(cache_dir):
    """Walk *cache_dir* without following symlinks.

    Returns ``(files, symlinks, errors)`` where ``files`` maps an absolute
    path string to its size for every regular file.
    """
    files, symlinks, errors = {}, [], []
    root = Path(cache_dir)
    stack = [str(root)]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            symlinks.append(e.path)
                        elif e.is_dir(follow_symlinks=False):
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            files[e.path] = e.stat(follow_symlinks=False).st_size
                    except OSError as exc:
                        errors.append(f"{e.path}: {exc.strerror or exc}")
        except FileNotFoundError:
            if cur != str(root):
                errors.append(f"{cur}: vanished during scan")
        except OSError as exc:
            errors.append(f"{cur}: {exc.strerror or exc}")
    return files, symlinks, errors


def account(cache_dir, blocks, free_disk_bytes=None):
    """Compare database records with the disk.

    *blocks* is an iterable of dicts with ``block_id``, ``local_path``
    (may be None), ``length`` and ``locked``.  Returns the full report.
    """
    files, symlinks, errors = scan_physical(cache_dir)
    registered = protected = 0
    registered_paths = {}
    missing, mismatched = [], []
    for b in blocks:
        length = int(b.get("length") or 0)
        registered += length
        lp = b.get("local_path")
        key = os.path.abspath(lp) if lp else None
        if key is not None:
            registered_paths[key] = b
        present = key in files if key else False
        if b.get("locked"):
            protected += files.get(key, 0) if present else 0
        if not present:
            missing.append(int(b["block_id"]))
        elif files[key] != length:
            mismatched.append({"block_id": int(b["block_id"]),
                               "recorded": length, "on_disk": files[key]})

    physical = sum(files.values())
    temp = orphan = meta = n_orphans = 0
    orphans = []
    root = os.path.abspath(str(cache_dir))
    for path, size in files.items():
        if os.path.abspath(path) in registered_paths:
            continue
        top = os.path.relpath(os.path.abspath(path), root).split(os.sep)[0]
        if top in (".manifests", "cloud"):
            meta += size          # bookkeeping / user-requested cloud copies (cache/cloud/): never "orphans"
        elif top == ".staging" or _is_temp(os.path.basename(path)):
            temp += size
        else:
            orphan += size
            n_orphans += 1
            if len(orphans) < ORPHAN_LIST_LIMIT:
                orphans.append({"path": os.path.relpath(path, str(cache_dir)),
                                "bytes": size})
    return {
        "registered_bytes": registered,
        "physical_bytes": physical,
        "temporary_bytes": temp,
        "metadata_bytes": meta,
        "orphan_bytes": orphan,
        "protected_bytes": protected,
        "available_disk_bytes": free_disk_bytes,
        "file_count": len(files),
        "missing_block_ids": missing,
        "size_mismatches": mismatched,
        "orphans": orphans,
        "orphans_truncated": n_orphans > len(orphans),
        "symlinks_ignored": len(symlinks),
        "scan_errors": errors[:20],
        "note": ("Orphans and temporary files are reported only; nothing is "
                 "deleted automatically."),
    }


def verify_file(path, recorded_length, catalogue_checksum=None, baseline=None):
    """Verify one cached file.

    Returns ``{"state", "reason", "sha256", "source"}`` where state is
    Verified / Failed / Unavailable:

    * missing file, symlink, non-regular file or wrong size -> Failed;
    * a 64-hex catalogue checksum is the authority (source ``catalogue``);
    * otherwise the SHA-256 recorded when the file was cached is used
      (source ``baseline``): this detects later corruption/tampering but
      cannot prove the original download was right;
    * with neither, state is Unavailable (the computed hash is returned).
    """
    p = Path(path)
    out = {"state": FAILED, "reason": "", "sha256": None, "source": None}
    try:
        if p.is_symlink() or not p.is_file():
            out["reason"] = "cache file is missing or not a regular file"
            return out
        size = p.stat().st_size
        if recorded_length is not None and size != int(recorded_length):
            out["reason"] = (f"size mismatch: {size} bytes on disk, "
                             f"{int(recorded_length)} recorded")
            return out
        digest = sha256_file(p)
    except OSError as exc:
        out["reason"] = f"cannot read file: {exc.strerror or exc}"
        return out
    out["sha256"] = digest
    if is_sha256(catalogue_checksum):
        out["source"] = "catalogue"
        expected = catalogue_checksum.lower()
    elif is_sha256(baseline):
        out["source"] = "baseline"
        expected = baseline.lower()
    else:
        out["state"] = UNAVAILABLE
        out["reason"] = "no SHA-256 recorded to compare against"
        return out
    if digest == expected:
        out["state"] = VERIFIED
    else:
        out["reason"] = f"SHA-256 differs from the {out['source']} value"
    return out
