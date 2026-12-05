"""Multi-file asset manifests and the resumable transfer engine (Phase 5.2).

A *manifest* describes a directory-shaped asset: a game folder, a model
with its config/tokenizer, an agent bundle or a skill directory::

    {"version": 1, "name": "phi-3-mini",
     "files": [{"path": "model.safetensors", "size": 123, "sha256": "<hex>|null",
                "role": "weights", "required": true}, ...]}

Nothing here executes manifest content: it is data, validated strictly.
The transfer engine downloads into a private staging directory, verifies
every file (size, then SHA-256 when the manifest supplies one) and only
reports success when all required files are verified.  The caller does the
atomic finalize.  Resume granularity is one *file*: a verified file is kept
across retries; a half-written file is discarded (rclone ``copyto`` cannot
continue a partial file).
"""
import json
import os
import re
from pathlib import Path

from src.core import cache_audit

MANIFEST_VERSION = 1
MAX_FILES = 50000
MAX_PATH_LEN = 1024
MAX_COMPONENT_LEN = 255
ROLES = {"weights", "config", "tokenizer", "data", "executable", "manifest", "other"}
_CTRL = re.compile(r"[\x00-\x1f\x7f\\]")
_RESERVED_SUFFIX = (".partial", ".tmp")


class ManifestError(ValueError):
    """The manifest is malformed or unsafe."""


class TransferError(RuntimeError):
    """A file failed to transfer or verify; verified files are kept."""

    def __init__(self, rel, reason):
        super().__init__(f"{rel}: {reason}")
        self.rel, self.reason = rel, reason


def _clean_rel(rel):
    if not isinstance(rel, str) or not rel:
        raise ManifestError("file path must be a non-empty string")
    if len(rel) > MAX_PATH_LEN:
        raise ManifestError("file path is too long")
    if _CTRL.search(rel):
        raise ManifestError(f"file path has control characters or backslashes: {rel!r}")
    if rel.startswith("/") or rel.endswith("/"):
        raise ManifestError(f"file path must be relative and name a file: {rel!r}")
    parts = rel.split("/")
    for p in parts:
        if p in ("", ".", ".."):
            raise ManifestError(f"path traversal or empty component in {rel!r}")
        if len(p) > MAX_COMPONENT_LEN:
            raise ManifestError("path component is too long")
    if parts[-1].lower().endswith(_RESERVED_SUFFIX):
        raise ManifestError(f"{rel!r} uses a reserved temporary suffix")
    return "/".join(parts)


def parse_manifest(obj):
    """Validate *obj* and return a normalised manifest dict (with ``total_bytes``)."""
    if not isinstance(obj, dict):
        raise ManifestError("manifest must be a JSON object")
    if obj.get("version", MANIFEST_VERSION) != MANIFEST_VERSION:
        raise ManifestError(f"unsupported manifest version {obj.get('version')!r}")
    files = obj.get("files")
    if not isinstance(files, list) or not files:
        raise ManifestError("manifest needs a non-empty 'files' list")
    if len(files) > MAX_FILES:
        raise ManifestError(f"manifest lists more than {MAX_FILES} files")
    seen, out, total = set(), [], 0
    for i, f in enumerate(files):
        if not isinstance(f, dict):
            raise ManifestError(f"files[{i}] must be an object")
        rel = _clean_rel(f.get("path"))
        key = rel.casefold()
        if key in seen:
            raise ManifestError(f"duplicate path (case-insensitive): {rel!r}")
        seen.add(key)
        size = f.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ManifestError(f"{rel}: size must be a non-negative integer")
        sha = f.get("sha256")
        if sha is not None and not cache_audit.is_sha256(sha):
            raise ManifestError(f"{rel}: sha256 must be 64 hex characters or null")
        role = f.get("role", "other")
        if role not in ROLES:
            raise ManifestError(f"{rel}: unknown role {role!r}")
        req = f.get("required", True)
        if not isinstance(req, bool):
            raise ManifestError(f"{rel}: required must be true or false")
        out.append({"path": rel, "size": size, "sha256": sha.lower() if sha else None,
                    "role": role, "required": req})
        total += size
    # a file may not also be a directory prefix of another file
    prefixes = {k for f in out for k in _prefixes(f["path"].casefold())}
    for f in out:
        if f["path"].casefold() in prefixes:
            raise ManifestError(f"{f['path']!r} is both a file and a directory")
    return {"version": MANIFEST_VERSION, "name": str(obj.get("name") or "")[:200],
            "files": out, "total_bytes": total}


def _prefixes(p):
    parts = p.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def load_manifest_file(path, max_bytes=16 * 1024 * 1024):
    """Read a local manifest JSON (data only; never executed)."""
    p = Path(path)
    if p.is_symlink() or not p.is_file():
        raise ManifestError("manifest must be a regular file")
    if p.stat().st_size > max_bytes:
        raise ManifestError("manifest file is too large")
    try:
        return parse_manifest(json.loads(p.read_text(encoding="utf-8")))
    except (ValueError, OSError) as exc:
        if isinstance(exc, ManifestError):
            raise
        raise ManifestError(f"cannot read manifest: {exc}") from exc


def manifest_from_listing(entries, name=""):
    """Build a manifest from ``rclone lsjson -R --files-only`` output.

    Sizes come from the remote; hashes are unknown (``null``) so the first
    verified copy becomes the baseline.  Entries without a usable size are
    rejected: an unknown size cannot be budget-checked.
    """
    files = []
    for e in entries:
        if e.get("IsDir"):
            continue
        size = e.get("Size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise ManifestError(f"remote did not report a size for {e.get('Path')!r}")
        files.append({"path": e.get("Path"), "size": size, "role": guess_role(e.get("Path", ""))})
    return parse_manifest({"version": MANIFEST_VERSION, "name": name, "files": files})


def guess_role(rel):
    n = rel.lower().rsplit("/", 1)[-1]
    if n.endswith((".gguf", ".safetensors", ".onnx", ".bin", ".pt")) and "tokenizer" not in n:
        return "weights"
    if n in ("config.json", "generation_config.json") or n.endswith(".yaml"):
        return "config"
    if "tokenizer" in n or n in ("vocab.json", "merges.txt", "special_tokens_map.json"):
        return "tokenizer"
    return "other"


def check_model_layout(manifest, fmt):
    """Return a list of problems for a model *fmt* (GGUF/SafeTensors/ONNX)."""
    fmt = (fmt or "").lower()
    paths = [f["path"].lower() for f in manifest["files"]]
    need = {"gguf": ".gguf", "safetensors": ".safetensors", "onnx": ".onnx"}.get(fmt)
    problems = []
    if need and not any(p.endswith(need) for p in paths):
        problems.append(f"no {need} weights file in the manifest")
    if fmt == "safetensors":
        base = [p.rsplit("/", 1)[-1] for p in paths]
        if "config.json" not in base:
            problems.append("config.json is missing")
        if not any("tokenizer" in b or b in ("vocab.json", "merges.txt") for b in base):
            problems.append("no tokenizer file (tokenizer.json / vocab.json) in the manifest")
    return problems


def safe_join(root, rel):
    """Join *rel* under *root*; refuse traversal and symlinked components."""
    rel = _clean_rel(rel)
    root = Path(root)
    cur = root
    for part in rel.split("/"):
        cur = cur / part
        if os.path.lexists(cur) and cur.is_symlink():
            raise ManifestError(f"refusing to follow a symlink at {rel!r}")
    resolved_parent = cur.parent.resolve()
    rr = root.resolve()
    if resolved_parent != rr and rr not in resolved_parent.parents:
        raise ManifestError(f"{rel!r} escapes the target directory")
    return cur


def _write_state(path, state):
    tmp = Path(str(path) + ".w")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def load_state(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def new_state(manifest, key):
    return {"key": key, "status": "pending", "total_bytes": manifest["total_bytes"],
            "bytes_done": 0, "error": None,
            "files": {f["path"]: {"status": "pending", "size": f["size"], "sha256": None,
                                  "error": None} for f in manifest["files"]}}


def transfer(manifest, source_base, staging, state_path, download, key="",
             progress=None, hash_chunk=cache_audit.CHUNK):
    """Download and verify every file of *manifest* into *staging*.

    ``download(src, dest)`` must write *dest* or raise.  Returns the final
    state (``status == "verified"``) or raises :class:`TransferError`; the
    state file always reflects what is verified so a retry resumes.
    """
    staging = Path(staging)
    staging.mkdir(parents=True, exist_ok=True)
    prior = load_state(state_path)
    state = prior if prior and prior.get("key") == key and \
        set(prior.get("files", {})) == {f["path"] for f in manifest["files"]} \
        else new_state(manifest, key)
    state["status"], state["error"] = "running", None

    def emit(current=None):
        done = sum(v["size"] for v in state["files"].values() if v["status"] == "verified")
        state["bytes_done"] = done
        state["current"] = current
        _write_state(state_path, state)
        if progress:
            progress(state)

    emit()
    for f in manifest["files"]:
        rel, st = f["path"], state["files"][f["path"]]
        try:
            dest = safe_join(staging, rel)
        except ManifestError as exc:
            st.update(status="failed", error=str(exc))
            state["status"], state["error"] = "failed", f"{rel}: {exc}"
            emit()
            raise TransferError(rel, str(exc)) from exc
        if st["status"] == "verified" and _still_good(dest, f, st):
            continue                                   # resume: keep the verified file
        st.update(status="running", error=None)
        emit(rel)
        part = dest.with_name(dest.name + ".partial")
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            for stale in (dest, part):
                if stale.is_symlink() or stale.exists():
                    stale.unlink()
            src = source_base.rstrip("/") + "/" + rel
            download(src, part)
            if part.is_symlink() or not part.is_file():
                raise TransferError(rel, "download did not produce a regular file")
            size = part.stat().st_size
            if size != f["size"]:
                raise TransferError(rel, f"size mismatch: got {size}, manifest says {f['size']}")
            digest = cache_audit.sha256_file(part, hash_chunk)
            if f["sha256"] and digest != f["sha256"]:
                raise TransferError(rel, "SHA-256 differs from the manifest")
            os.replace(part, dest)
            st.update(status="verified", sha256=digest, error=None)
        except BaseException as exc:
            for junk in (part,):
                try:
                    junk.unlink()
                except OSError:
                    pass
            reason = exc.reason if isinstance(exc, TransferError) else f"{type(exc).__name__}: {exc}"
            st.update(status="failed", error=reason)
            state["status"], state["error"] = "failed", f"{rel}: {reason}"
            emit()
            if isinstance(exc, TransferError):
                raise
            if isinstance(exc, Exception):
                raise TransferError(rel, reason) from exc
            raise                                        # KeyboardInterrupt etc.: state saved
        emit()

    extra = _unexpected(staging, manifest)
    if extra:
        state["status"], state["error"] = "failed", f"unexpected file in staging: {extra[0]}"
        emit()
        raise TransferError(extra[0], "unexpected file in staging area")
    state["status"] = "verified"
    emit()
    return state


def _still_good(dest, f, st):
    try:
        if dest.is_symlink() or not dest.is_file() or dest.stat().st_size != f["size"]:
            return False
        want = f["sha256"] or st.get("sha256")
        return bool(want) and cache_audit.sha256_file(dest) == want
    except OSError:
        return False


def _unexpected(staging, manifest):
    expected = {f["path"] for f in manifest["files"]}
    found = []
    for root, _dirs, files in os.walk(staging):
        for n in files:
            rel = os.path.relpath(os.path.join(root, n), staging).replace(os.sep, "/")
            if rel not in expected:
                found.append(rel)
    return sorted(found)


def readiness(manifest, present):
    """*present* maps rel path -> on-disk size for verified/registered files.

    ``ready`` only when every *required* file is present with the right size.
    """
    missing = [f["path"] for f in manifest["files"] if f["required"]
               and present.get(f["path"]) != f["size"]]
    have = sum(1 for f in manifest["files"] if present.get(f["path"]) == f["size"])
    return {"ready": not missing, "missing_required": missing,
            "files_present": have, "files_total": len(manifest["files"])}
