"""HTTP routes for the Phase 5.3 cloud manager (see docs/PHASE_5_3_API.md).

``dispatch`` is called by the server for any ``/api/cloud/...`` path.  Every
non-GET route requires the Bearer key when one is configured, bodies are
size-limited JSON objects, and every failure is a CloudError -> JSON.  No
route accepts a command, a shell string or an arbitrary executable path.
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs

from src.core import rclone
from src.core.cloud import CloudError, CloudManager
from src.core.cloud import providers as prov
from src.core.cloud.mounts import fuse_status

_MGR: CloudManager | None = None


def configure(db_path, cache_dir, start=True) -> CloudManager:
    global _MGR
    if _MGR is not None:
        _MGR.shutdown()
    _MGR = CloudManager(db_path, cache_dir)
    if start:
        _MGR.start()
    return _MGR


def manager() -> CloudManager:
    if _MGR is None:
        raise CloudError("The cloud manager is not running.", status=503, code="not_ready")
    return _MGR


def shutdown():
    if _MGR is not None:
        _MGR.shutdown()


def _id(v):
    return int(v)


def _q(query, key, default=""):
    return (parse_qs(query).get(key) or [default])[0]


def _int_q(query, key, default=None):
    v = _q(query, key, "")
    if v == "":
        return default
    if not re.fullmatch(r"\d{1,12}", v):
        raise CloudError(f"'{key}' must be a whole number.", code="invalid_input")
    return int(v)


# --- handlers: (m, ids, query, body) -> (status, payload) -----------------
def providers_(m, ids, query, body):
    cat = m.provider_catalog()
    ok, ver = rclone.rclone_version()
    order = sorted(cat.values(), key=lambda p: (not p["featured"], p["label"].lower()))
    return 200, {"rclone": {"installed": ok, "version": ver}, "providers": [prov.public(p) for p in order]}


def create_account(m, ids, query, body):
    res = m.create_account(body)
    return (202 if res["auth"]["required"] else 201), res


ROUTES = [
    # method, regex, writes?, handler
    ("GET", r"/api/cloud/providers", False, providers_),
    ("GET", r"/api/cloud/settings", False, lambda m, i, q, b: (200, {"settings": m.settings()})),
    ("PUT", r"/api/cloud/settings", True, lambda m, i, q, b: (200, {"settings": m.set_settings(b)})),
    ("GET", r"/api/cloud/remotes", False, lambda m, i, q, b: (200, m.list_remotes())),
    ("POST", r"/api/cloud/remotes/import", True, lambda m, i, q, b: (201, {"account": m.import_remote(b)})),
    ("POST", r"/api/cloud/remotes/(\d+)/rename", True,
     lambda m, i, q, b: (200, {"account": m.rename_remote(_id(i[0]), b.get("new_remote_name"))})),
    ("GET", r"/api/cloud/accounts", False, lambda m, i, q, b: (200, {"accounts": m.list_accounts()})),
    ("POST", r"/api/cloud/accounts", True, create_account),
    ("POST", r"/api/cloud/accounts/test", True, lambda m, i, q, b: (200, m.test_account(_account_id(b)))),
    ("GET", r"/api/cloud/accounts/(\d+)/auth", False, lambda m, i, q, b: (200, m.auth_status(_id(i[0])))),
    ("POST", r"/api/cloud/accounts/(\d+)/auth/cancel", True,
     lambda m, i, q, b: (200, {"account": m.cancel_auth(_id(i[0]))})),
    ("POST", r"/api/cloud/accounts/(\d+)/reconnect", True,
     lambda m, i, q, b: (202, m.reconnect_account(_id(i[0])))),
    ("POST", r"/api/cloud/accounts/(\d+)/finish", True,
     lambda m, i, q, b: (200, {"account": m.finish_account(_id(i[0]))})),
    ("PUT", r"/api/cloud/accounts/(\d+)", True,
     lambda m, i, q, b: (200, {"account": m.update_account(_id(i[0]), b)})),
    ("DELETE", r"/api/cloud/accounts/(\d+)", True,
     lambda m, i, q, b: (200, m.delete_account(_id(i[0]), _q(q, "confirm")))),
    ("GET", r"/api/cloud/localdirs", False,
     lambda m, i, q, b: (200, __import__("src.core.cloud.browser", fromlist=["x"]).list_local_dirs(_q(q, "path")))),
    ("POST", r"/api/cloud/localdirs", True,
     lambda m, i, q, b: (201, {"path": __import__("src.core.cloud.browser", fromlist=["x"]).make_local_dir(
         b.get("parent"), b.get("name"))})),
    ("GET", r"/api/cloud/drives", False,
     lambda m, i, q, b: (200, {"drives": m.list_drives(), "fuse": fuse_status(),
                               "supervisor": m.mounts.status_info(), "settings": m.settings()})),
    ("POST", r"/api/cloud/mount/check", True, lambda m, i, q, b: (200, m.mount_check(b))),
    ("POST", r"/api/cloud/mount", True, lambda m, i, q, b: (201, {"drive": m.mount(b)})),
    ("POST", r"/api/cloud/unmount/check", True,
     lambda m, i, q, b: (200, m.mounts.unmount_check(_drive_id(b)))),
    ("POST", r"/api/cloud/unmount", True, lambda m, i, q, b: (200, {"drive": _unmount(m, b)})),
    ("POST", r"/api/cloud/reconnect", True,
     lambda m, i, q, b: (200, {"drive": (m.mounts.reconnect(_drive_id(b)), m.get_drive(_drive_id(b)))[1]})),
    ("PUT", r"/api/cloud/drives/(\d+)", True, lambda m, i, q, b: (200, m.update_drive(_id(i[0]), b))),
    ("DELETE", r"/api/cloud/drives/(\d+)", True, lambda m, i, q, b: (200, m.delete_drive(_id(i[0])))),
    ("POST", r"/api/cloud/open", True, lambda m, i, q, b: (200, m.open_drive(_drive_id(b)))),
    ("GET", r"/api/cloud/browse", False,
     lambda m, i, q, b: (200, m.browse(_int_q(q, "account_id"), _q(q, "path"), _q(q, "q"), _q(q, "deep") == "1"))),
    ("POST", r"/api/cloud/folder", True,
     lambda m, i, q, b: (201, {"path": m.make_folder(b.get("account_id"), b.get("path"), b.get("name"))})),
    ("POST", r"/api/cloud/sync", True,
     lambda m, i, q, b: (202, {"transfers": m.sync(b.get("account_id"), b.get("items"))})),
    ("GET", r"/api/cloud/transfers", False, lambda m, i, q, b: (200, m.transfers.list(_int_q(q, "limit", 50)))),
    ("GET", r"/api/cloud/transfers/(\d+)", False, lambda m, i, q, b: (200, {"transfer": m.transfers.get(_id(i[0]))})),
    ("POST", r"/api/cloud/transfers/(\d+)/cancel", True,
     lambda m, i, q, b: (200, {"transfer": m.transfers.cancel(_id(i[0]))})),
    ("POST", r"/api/cloud/transfers/(\d+)/retry", True,
     lambda m, i, q, b: (202, {"transfer": m.transfers.retry(_id(i[0]))})),
    ("GET", r"/api/cloud/diagnostics", False, lambda m, i, q, b: (200, m.diagnostics())),
]
_COMPILED = [(me, re.compile(rx + r"$"), w, fn) for me, rx, w, fn in ROUTES]


def _account_id(b):
    v = b.get("account_id")
    if isinstance(v, bool) or not isinstance(v, int):
        raise CloudError("account_id must be a number.", code="invalid_input")
    return v


def _drive_id(b):
    v = b.get("drive_id")
    if isinstance(v, bool) or not isinstance(v, int):
        raise CloudError("drive_id must be a number.", code="invalid_input")
    return v


def _unmount(m, b):
    did = _drive_id(b)
    if b.get("confirm") is not True:
        raise CloudError("Confirmation is required to unmount.", code="confirm_required")
    m.mounts.unmount(did, lazy=bool(b.get("lazy")))
    return m.get_drive(did)


def dispatch(handler, method, path, query, read_body, authorized):
    """Return True if the path belongs to the cloud API (a response was sent)."""
    path = path.rstrip("/") or "/"
    if not path.startswith("/api/cloud"):
        return False
    send = handler._send_json
    matched = None
    path_known = False
    for me, rx, writes, fn in _COMPILED:
        m = rx.match(path)
        if m:
            path_known = True
            if me == method:
                matched = (rx, writes, fn, m.groups())
                break
    if matched is None:
        if path_known:
            send(405, {"error": "method not allowed", "detail": f"{method} is not supported here"})
        elif path == "/api/cloud":
            return False                     # the overview is served by the legacy route
        else:
            send(404, {"error": "not found", "path": path})
        return True
    _, writes, fn, groups = matched
    if writes and not authorized(handler):
        send(401, {"error": "unauthorized", "detail": "missing or invalid Bearer token"})
        return True
    try:
        body = {}
        if method in ("POST", "PUT"):
            body = read_body(handler)
        status, payload = fn(manager(), groups, query, body)
    except CloudError as exc:
        send(exc.status, exc.payload())
        return True
    except rclone.RcloneError as exc:
        st = {"rclone_missing": 503, "timeout": 504}.get(exc.code, 502)
        send(st, {"error": "rclone failure", "detail": str(exc), "code": exc.code})
        return True
    except ValueError as exc:
        send(400, {"error": "Bad request", "detail": str(exc), "code": "invalid_input"})
        return True
    send(status, payload)
    return True
