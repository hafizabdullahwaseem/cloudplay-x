"""Cloud file browser data (read-only listing, folder creation) and the local folder picker."""
from __future__ import annotations

import os
from pathlib import Path

from src.core import rclone

from .errors import CloudError
from .mounts import is_mounted, mount_roots
from .util import norm_remote_path, valid_entry_name

MAX_ENTRIES = 5000


def breadcrumbs(path: str) -> list:
    out, acc = [{"name": "Root", "path": ""}], []
    for part in [p for p in path.split("/") if p]:
        acc.append(part)
        out.append({"name": part, "path": "/".join(acc)})
    return out


def pinned_sources(mgr) -> set:
    """rclone specs of catalogue assets that are cached (pinned) locally."""
    out = set()
    with mgr._db() as c:
        for r in c.execute("SELECT cloud_path FROM games WHERE local_status IN ('Cached','Partial')"):
            if r[0]:
                out.add(r[0].replace(":/", ":", 1) if r[0].count(":") else r[0])
        for r in c.execute(
                "SELECT m.model_path, d.remote_path FROM ai_models m LEFT JOIN virtual_drives d "
                "ON d.drive_id=m.drive_id WHERE m.local_status IN ('Cached','Partial')"):
            if r[0]:
                base = (r[1] or "").rstrip("/")
                out.add((f"{base}/{r[0]}" if base and ":" not in r[0] else r[0]).replace(":/", ":", 1))
    return out


def browse(mgr, account, path, q="", deep=False):
    path = norm_remote_path(path)
    remote = account["remote_name"]
    spec = f"{remote}:{path}"
    q = (q or "").strip().lower()
    if len(q) > 200:
        raise CloudError("The search text is too long.", code="invalid_input")
    try:
        items = rclone.lsjson(spec, recursive=bool(deep and q), max_depth=3 if (deep and q) else None,
                              timeout=90 if deep else 60)
    except rclone.RcloneError as exc:
        status = {"rclone_missing": 503, "timeout": 504, "not_found": 404}.get(exc.code, 502)
        raise CloudError(str(exc), status=status, code=exc.code)
    if q:
        items = [i for i in items if q in (i.get("Path") or i.get("Name", "")).lower()]
    items.sort(key=lambda i: (not i.get("IsDir"), (i.get("Path") or i.get("Name", "")).lower()))
    truncated = len(items) > MAX_ENTRIES
    items = items[:MAX_ENTRIES]
    pinned = pinned_sources(mgr)
    with mgr._db() as c:
        drives = [dict(r) for r in c.execute(
            "SELECT mount_path, remote_path FROM virtual_drives WHERE managed=1 AND account_id=? AND status='mounted'",
            (account["account_id"],))]
    live = [d for d in drives if is_mounted(d["mount_path"])]
    cache_root = mgr.cache_dir / "cloud" / remote
    entries = []
    for i in items:
        rel = i.get("Path") or i["Name"]
        full = f"{path}/{rel}".strip("/") if path else rel
        mounted = None
        for d in live:
            sub = d["remote_path"].split(":", 1)[1].strip("/")
            if not sub or full == sub or full.startswith(sub + "/"):
                mounted = os.path.join(d["mount_path"], full[len(sub):].lstrip("/"))
                break
        size = i.get("Size")
        entries.append({
            "name": i.get("Name", rel), "path": full, "is_dir": bool(i.get("IsDir")),
            "size": size if isinstance(size, int) and size >= 0 else None,
            "modified": i.get("ModTime"), "mime": i.get("MimeType"), "cloud_original": True,
            "cached": (not i.get("IsDir")) and (cache_root / full).is_file(),
            "mounted_path": mounted, "pinned": f"{remote}:{full}" in pinned})
    parent = None if not path else "/".join(path.split("/")[:-1])
    return {"account_id": account["account_id"], "path": path, "parent": parent,
            "breadcrumbs": breadcrumbs(path), "entries": entries, "count": len(entries), "truncated": truncated}


def make_folder(account, path, name):
    path = norm_remote_path(path)
    name = valid_entry_name(name)
    full = f"{path}/{name}" if path else name
    spec = f"{account['remote_name']}:{full}"
    try:
        exists = rclone.lsjson(spec, stat=True, timeout=45)
        if exists:
            raise CloudError("A file or folder with that name already exists.", status=409, code="exists")
    except rclone.RcloneError:
        pass                                          # not found -> go ahead
    try:
        rclone.mkdir(spec)
    except rclone.RcloneError as exc:
        raise CloudError(str(exc), status=502, code=exc.code)
    return full


# ---------------------------------------------------------- local picker
def _allowed(p: str):
    for label, root in mount_roots():
        r = os.path.abspath(str(root))
        if p == r or p.startswith(r + "/"):
            return r
    return None


def list_local_dirs(path):
    roots = [{"label": "Home" if l == "home" else l, "path": os.path.abspath(str(r))}
             for l, r in mount_roots() if os.path.isdir(str(r))]
    p = os.path.abspath(os.path.expanduser(path or "~"))
    if _allowed(p) is None or os.path.realpath(p) != p:
        raise CloudError("That folder is outside the places you can choose from.", code="invalid_path")
    if not os.path.isdir(p):
        raise CloudError("That folder does not exist.", status=404, code="not_found")
    dirs = []
    try:
        with os.scandir(p) as it:
            for e in sorted(it, key=lambda x: x.name.lower()):
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_symlink() or not e.is_dir(follow_symlinks=False):
                        if e.is_symlink() and e.is_dir():
                            dirs.append({"name": e.name, "path": e.path, "writable": False, "selectable": False})
                        continue
                except OSError:
                    continue
                dirs.append({"name": e.name, "path": e.path, "selectable": True,
                             "writable": os.access(e.path, os.W_OK | os.X_OK)})
                if len(dirs) >= 1000:
                    break
    except OSError:
        raise CloudError("That folder cannot be read.", status=403, code="forbidden")
    parent = os.path.dirname(p)
    return {"path": p, "parent": parent if _allowed(parent) and parent != p else None,
            "writable": os.access(p, os.W_OK | os.X_OK), "roots": roots, "dirs": dirs}


def make_local_dir(parent, name):
    name = valid_entry_name(name)
    if name.startswith("."):
        raise CloudError("Folder names cannot start with a dot.", code="invalid_name")
    par = os.path.abspath(os.path.expanduser(parent or ""))
    if _allowed(par) is None or os.path.realpath(par) != par or not os.path.isdir(par):
        raise CloudError("That location is not allowed.", code="invalid_path")
    if not os.access(par, os.W_OK | os.X_OK):
        raise CloudError("You do not have permission to create a folder there.", status=403, code="forbidden")
    target = os.path.join(par, name)
    if os.path.lexists(target):
        raise CloudError("A file or folder with that name already exists.", status=409, code="exists")
    os.mkdir(target, 0o700)
    return target
