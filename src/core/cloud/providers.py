"""Provider discovery: what the INSTALLED rclone supports AND the app can drive safely.

* ``browser`` providers authenticate through rclone's own OAuth flow (the
  system browser); the app never sees or asks for tokens, client ids or secrets.
* ``credentials`` providers need a user name / password or SSH key.  Passwords
  are masked fields, obscured through ``rclone obscure -`` (stdin) and written
  without ever appearing on a command line, in a log, in the DB or in a response.
Anything not listed here is simply not offered.
"""
from __future__ import annotations

import re

from src.core import rclone

from .errors import CloudError

# id -> (label, description, icon, auth)
FEATURED = {
    "drive": ("Google Drive", "Files and folders in your Google account. You sign in through your web browser.", "gdrive", "browser"),
    "onedrive": ("Microsoft OneDrive", "Personal or work OneDrive. You sign in through your web browser.", "onedrive", "browser"),
    "dropbox": ("Dropbox", "Your Dropbox files. You sign in through your web browser.", "dropbox", "browser"),
    "box": ("Box", "Box.com storage. You sign in through your web browser.", "box", "browser"),
    "webdav": ("WebDAV", "Nextcloud, ownCloud, SharePoint or any WebDAV server (user name and password).", "webdav", "credentials"),
    "sftp": ("SFTP", "Any server reachable over SSH. Use your SSH agent or a key file, or a password.", "sftp", "credentials"),
}
OTHER = {
    "pcloud": ("pCloud", "pCloud storage. You sign in through your web browser.", "cloud", "browser"),
    "yandex": ("Yandex Disk", "Yandex Disk. You sign in through your web browser.", "cloud", "browser"),
    "hidrive": ("HiDrive", "Strato HiDrive. You sign in through your web browser.", "cloud", "browser"),
    "putio": ("put.io", "put.io storage. You sign in through your web browser.", "cloud", "browser"),
    "premiumizeme": ("premiumize.me", "premiumize.me storage. You sign in through your web browser.", "cloud", "browser"),
    "ftp": ("FTP", "A classic FTP / FTPS server (user name and password).", "cloud", "credentials"),
    "smb": ("SMB / Windows share", "A Windows or Samba network share (user name and password).", "cloud", "credentials"),
}

# Never accepted from the GUI: OAuth secrets, tokens, raw key material and
# anything that makes rclone run a local command.
BLOCKED_EXACT = {"token", "client_id", "client_secret", "auth_url", "token_url",
                 "service_account_credentials", "service_account_file", "key_pem",
                 "bearer_token", "headers", "ssh", "env_auth", "config_is_local"}
_SIMPLE_TYPES = {"string", "bool", "int", "Duration", "SizeSuffix", "CommaSepList"}
_DURATION = re.compile(r"^(off|\d+(\.\d+)?(ns|us|ms|s|m|h)?)$")
_SIZE = re.compile(r"^(off|\d+(\.\d+)?[KMGTP]?(i?B)?)$", re.I)
_CTRL = re.compile(r"[\x00-\x1f\x7f]")


def _blocked(name: str) -> bool:
    n = name.lower()
    return (n in BLOCKED_EXACT or n.endswith("_command") or "secret" in n
            or n.endswith("token") or n.startswith("token_"))


def _field(o: dict) -> dict | None:
    name = o.get("Name", "")
    typ = o.get("Type", "string")
    if not name or _blocked(name) or (o.get("Hide", 0) or 0) & 2 or typ not in _SIMPLE_TYPES:
        return None
    examples = [{"value": e.get("Value", ""), "help": (e.get("Help") or "").split("\n")[0]}
                for e in (o.get("Examples") or [])]
    if o.get("IsPassword"):
        ftype = "password"
    elif typ == "bool":
        ftype = "bool"
    elif typ == "int":
        ftype = "int"
    elif examples and o.get("Exclusive"):
        ftype = "enum"
    else:
        ftype = "string"
    default = o.get("DefaultStr", o.get("Default"))
    return {"name": name, "label": name.replace("_", " ").capitalize(),
            "help": (o.get("Help") or "").strip().split("\n\n")[0][:300],
            "type": ftype, "required": bool(o.get("Required")),
            "advanced": bool(o.get("Advanced")),
            "default": default if isinstance(default, (str, int, bool)) else None,
            "choices": examples, "_rtype": typ}


def catalog(force=False) -> dict:
    """``{id: provider}`` for backends the installed rclone has."""
    installed = {p["Name"]: p for p in rclone.providers_raw(max_age=0 if force else 300.0)}
    out = {}
    for table, featured in ((FEATURED, True), (OTHER, False)):
        for pid, (label, desc, icon, auth) in table.items():
            meta = installed.get(pid)
            if not meta:
                continue
            fields = [f for f in (_field(o) for o in meta.get("Options", [])) if f]
            if auth == "browser":
                fields = [f for f in fields if f["type"] != "password"]
            out[pid] = {"id": pid, "label": label, "description": desc, "icon": icon,
                        "auth": auth, "featured": featured, "fields": fields,
                        "tested_with_real_provider": False}
    return out


def public(p: dict) -> dict:
    q = dict(p)
    q["fields"] = [{k: v for k, v in f.items() if not k.startswith("_")} for f in p["fields"]]
    return q


def validate_values(provider: dict, options, secrets, partial=False):
    """Return ``(plain: dict[str,str], secret: dict[str,str])`` or raise CloudError."""
    options = options or {}
    secrets = secrets or {}
    if not isinstance(options, dict) or not isinstance(secrets, dict):
        raise CloudError("options and secrets must be objects.", code="invalid_options")
    by_name = {f["name"]: f for f in provider["fields"]}
    plain, secret = {}, {}
    for src, bucket, want_secret in ((options, plain, False), (secrets, secret, True)):
        for key, value in src.items():
            f = by_name.get(key)
            if f is None:
                raise CloudError(f"'{key}' is not a setting this provider accepts.",
                                 code="invalid_options")
            if (f["type"] == "password") != want_secret:
                raise CloudError(f"'{key}' must be sent as a {'secret' if f['type']=='password' else 'plain option'}.",
                                 code="invalid_options")
            if isinstance(value, bool):
                value = "true" if value else "false"
            value = str(value)
            if _CTRL.search(value) or len(value) > 2000:
                raise CloudError(f"'{key}' contains invalid characters.", code="invalid_options")
            if value == "":
                continue
            rt = f["_rtype"]
            ok = (value in ("true", "false") if rt == "bool"
                  else re.fullmatch(r"-?\d{1,12}", value) if rt == "int"
                  else _DURATION.match(value) if rt == "Duration"
                  else _SIZE.match(value) if rt == "SizeSuffix" else True)
            if not ok:
                raise CloudError(f"'{key}' has an invalid value.", code="invalid_options")
            if f["type"] == "enum" and value not in [c["value"] for c in f["choices"]]:
                raise CloudError(f"'{key}' must be one of the listed choices.", code="invalid_options")
            bucket[key] = value
    for f in ([] if partial else provider["fields"]):
        if f["required"] and not f["advanced"] and f["name"] not in plain and f["name"] not in secret:
            raise CloudError(f"'{f['label']}' is required.", code="missing_field", field=f["name"])
    return plain, secret
