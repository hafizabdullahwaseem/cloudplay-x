"""Phase 5.3 pure-logic tests: redaction, validation, config editing, mount rules,
provider safety.  No network, no real rclone required."""
import os
import re
import stat
from pathlib import Path

import pytest

from src.core.cloud import config_ini, mounts, providers
from src.core.cloud.errors import CloudError
from src.core.cloud.util import norm_remote_path, valid_entry_name, valid_remote_name
from src.core.redact import redact

ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------ redaction
@pytest.mark.parametrize("text,secret", [
    ('{"access_token":"ya29.SECRETVALUE","token_type":"Bearer"}', "ya29.SECRETVALUE"),
    ('{"refresh_token": "1//0gREFRESH"}', "1//0gREFRESH"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ("http://127.0.0.1:53682/auth?state=zSIJDwz9khNsecret", "zSIJDwz9khNsecret"),
    ('token = {\\"access_token\\":\\"nestedSecret\\"}', "nestedSecret"),
    ("pass = hunter2hunter2", "hunter2hunter2"),
    ("client_secret=GOCSPX-abc123", "GOCSPX-abc123"),
])
def test_secrets_are_redacted(text, secret):
    out = redact(text)
    assert secret not in out and "[REDACTED]" in out


def test_redact_keeps_harmless_text_and_hides_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert redact(f"error at {tmp_path}/x exit code=1") == "error at ~/x exit code=1"


# ----------------------------------------------------------- validators
@pytest.mark.parametrize("name", ["gdrive", "My_Drive-2", "a", "x" * 40])
def test_valid_remote_names(name):
    assert valid_remote_name(name) == name


@pytest.mark.parametrize("name", ["", "-x", "has space", "a:b", "a/b", "x" * 41, "é", None, 5, "..", "a\nb"])
def test_invalid_remote_names(name):
    with pytest.raises(CloudError) as e:
        valid_remote_name(name)
    assert e.value.code == "invalid_remote_name"


def test_remote_path_normalisation_blocks_traversal():
    assert norm_remote_path("/a//b/./c/") == "a/b/c"
    assert norm_remote_path(None) == ""
    for bad in ("a/../b", "..", "x\x00y", "a" * 1100):
        with pytest.raises(CloudError):
            norm_remote_path(bad)


@pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b", "x\ny", "n" * 300])
def test_entry_names_reject_separators_and_controls(bad):
    with pytest.raises(CloudError):
        valid_entry_name(bad)


# ----------------------------------------------------------- config_ini
def _cfg(tmp_path, text):
    p = tmp_path / "rclone.conf"
    p.write_text(text)
    return p


def test_set_keys_updates_in_place_atomically_and_keeps_other_sections(tmp_path):
    p = _cfg(tmp_path, "[a]\ntype = webdav\nurl = http://x\n\n[b]\ntype = drive\ntoken = {\"t\":1}\n")
    config_ini.set_keys(p, "a", {"pass": "OBSCURED", "url": "http://y"})
    text = p.read_text()
    assert "url = http://y" in text and "pass = OBSCURED" in text
    assert 'token = {"t":1}' in text and "[b]" in text
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert (tmp_path / "rclone.conf.cloudplayx-bak").exists()
    assert config_ini.section_keys(p, "a") == {"type", "url", "pass"}


def test_set_keys_refuses_newline_injection_and_missing_section(tmp_path):
    p = _cfg(tmp_path, "[a]\ntype = webdav\n")
    with pytest.raises(CloudError):
        config_ini.set_keys(p, "a", {"pass": "x\n[evil]\ntype = local"})
    with pytest.raises(CloudError):
        config_ini.set_keys(p, "nope", {"pass": "x"})
    assert "[evil]" not in p.read_text()


def test_rename_section_keeps_token_and_refuses_duplicates(tmp_path):
    p = _cfg(tmp_path, "[old]\ntype = drive\ntoken = T\n[other]\ntype = local\n")
    config_ini.rename_section(p, "old", "new")
    assert config_ini.section_names(p) == ["new", "other"]
    assert "token = T" in p.read_text()
    with pytest.raises(CloudError) as e:
        config_ini.rename_section(p, "new", "other")
    assert e.value.code == "duplicate_remote"


def test_encrypted_config_is_detected(tmp_path):
    p = _cfg(tmp_path, "RCLONE_ENCRYPT_V0:abcdef\n")
    assert config_ini.is_encrypted(p)
    assert not config_ini.is_encrypted(tmp_path / "missing")


def test_section_keys_never_return_values(tmp_path):
    p = _cfg(tmp_path, "[a]\ntype = x\ntoken = SECRETTOKEN\n")
    assert "SECRETTOKEN" not in repr(config_ini.section_keys(p, "a"))


# ------------------------------------------------------------ providers
def _field(name, typ="string", **kw):
    d = {"name": name, "label": name, "help": "", "type": "string", "required": False, "advanced": False,
         "default": None, "choices": [], "_rtype": typ}
    d.update(kw)
    return d


PROV = {"id": "webdav", "auth": "credentials", "fields": [
    _field("url", required=True), _field("user"), _field("pass", type="password"),
    _field("vendor", type="enum", choices=[{"value": "nextcloud", "help": ""}]),
    _field("timeout", typ="Duration", advanced=True), _field("port", typ="int", advanced=True),
    _field("flag", typ="bool", advanced=True)]}


def test_validate_values_splits_plain_and_secret_and_checks_types():
    plain, secret = providers.validate_values(PROV, {"url": "http://h", "port": 22, "flag": True,
                                                     "vendor": "nextcloud", "timeout": "30s"}, {"pass": "pw"})
    assert plain["flag"] == "true" and plain["port"] == "22" and secret == {"pass": "pw"}


@pytest.mark.parametrize("opts,secrets", [
    ({"url": "http://h", "token": "x"}, {}),                      # unknown / blocked key
    ({"url": "http://h", "pass": "x"}, {}),                       # password sent as plain
    ({"url": "http://h"}, {"user": "x"}),                          # plain sent as secret
    ({"url": "http://h", "port": "abc"}, {}),
    ({"url": "http://h", "flag": "maybe"}, {}),
    ({"url": "http://h", "vendor": "nope"}, {}),
    ({"url": "http://h\nnext = 1"}, {}),
    ({"user": "u"}, {}),                                           # required url missing
])
def test_validate_values_rejects_bad_input(opts, secrets):
    with pytest.raises(CloudError):
        providers.validate_values(PROV, opts, secrets)


@pytest.mark.parametrize("name", ["token", "client_secret", "client_id", "ssh", "key_pem", "bearer_token_command",
                                  "md5sum_command", "service_account_credentials", "auth_url", "access_token"])
def test_dangerous_or_secret_options_are_never_exposed(name):
    assert providers._blocked(name)
    assert providers._field({"Name": name, "Type": "string"}) is None


def test_provider_catalog_only_lists_installed_and_supported(monkeypatch):
    fake = [{"Name": n, "Options": [{"Name": "x", "Type": "string"}, {"Name": "token", "Type": "string"}]}
            for n in ("drive", "webdav", "s3", "local", "crypt")]
    monkeypatch.setattr(providers.rclone, "providers_raw", lambda max_age=0: fake)
    cat = providers.catalog()
    assert set(cat) == {"drive", "webdav"}              # s3/local/crypt are not offered; dropbox etc. not installed
    assert all(f["name"] != "token" for p in cat.values() for f in p["fields"])
    assert all(p["tested_with_real_provider"] is False for p in cat.values())


# ------------------------------------------------------- mount options
def test_default_mount_options_are_conservative():
    o = mounts.normalize_options({})
    assert o["read_only"] and o["vfs_cache_mode"] == "off" and o["dir_cache_time_s"] == 300
    cmd = mounts.build_mount_cmd("/usr/bin/rclone", "r:", "/home/u/CloudPlayX/x", o, "/tmp/v")
    assert "--read-only" in cmd and "--allow-non-empty" not in cmd and "--daemon" not in cmd
    assert cmd[cmd.index("--buffer-size") + 1] == "8M"
    assert all(isinstance(c, str) for c in cmd)


@pytest.mark.parametrize("opts", [
    {"read_only": False},                                  # RW with cache mode off
    {"vfs_cache_mode": "turbo"}, {"vfs_cache_max_size": "lots"}, {"vfs_cache_max_size": "1G; rm -rf /"},
    {"dir_cache_time_s": 1}, {"dir_cache_time_s": "300"}, {"reconnect": "always"}, {"shell": "x"},
    {"auto_mount": "yes"},
])
def test_invalid_mount_options_rejected(opts):
    with pytest.raises(CloudError) as e:
        mounts.normalize_options(opts)
    assert e.value.code == "invalid_options"


def test_read_write_with_writes_cache_is_accepted():
    o = mounts.normalize_options({"read_only": False, "vfs_cache_mode": "writes"})
    assert "--read-only" not in mounts.build_mount_cmd("r", "r:", "/p", o, "/v")


# --------------------------------------------------------- mount paths
@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setattr(mounts, "PROC_MOUNTS", str(tmp_path / "mounts"))
    (tmp_path / "mounts").write_text("")
    return h


def _failed(checks):
    return {c["id"] for c in checks if not c["ok"]}


def test_valid_new_mount_path(home):
    p, checks = mounts.check_mount_path(str(home / "CloudPlayX" / "x"))
    assert p == str(home / "CloudPlayX" / "x") and not _failed(checks)


@pytest.mark.parametrize("rel", ["", ".ssh/key", ".config/x", "../elsewhere"])
def test_paths_outside_or_hidden_are_rejected(home, rel):
    p, checks = mounts.check_mount_path(str(home / rel) if rel else str(home))
    assert p is None and "path_valid" in _failed(checks)


def test_system_paths_rejected(home):
    for bad in ("/etc/cloud", "/", "/usr/local/x", "relative/path"):
        p, checks = mounts.check_mount_path(bad)
        assert p is None and _failed(checks)


def test_symlinked_path_rejected(home, tmp_path):
    real = home / "real"; real.mkdir()
    (home / "link").symlink_to(real)
    p, checks = mounts.check_mount_path(str(home / "link"))
    assert p is None and "path_valid" in _failed(checks)
    p, checks = mounts.check_mount_path(str(home / "link" / "sub"))
    assert p is None


def test_non_empty_directory_rejected(home):
    d = home / "full"; d.mkdir(); (d / "keep.txt").write_text("user data")
    p, checks = mounts.check_mount_path(str(d))
    assert p is None and "path_empty" in _failed(checks)
    assert (d / "keep.txt").read_text() == "user data"


def test_existing_mount_detected(home, tmp_path):
    d = home / "m"; d.mkdir()
    (tmp_path / "mounts").write_text(f"r: {d} fuse.rclone rw 0 0\n")
    p, checks = mounts.check_mount_path(str(d))
    assert p is None and "not_mounted" in _failed(checks)
    p, checks = mounts.check_mount_path(str(d / "inside"))
    assert p is None and "not_mounted" in _failed(checks)


def test_protected_and_overlapping_managed_paths_rejected(home):
    prot = home / "appdata"; prot.mkdir()
    p, checks = mounts.check_mount_path(str(prot / "x"), protected=[prot])
    assert p is None
    p, checks = mounts.check_mount_path(str(home / "a" / "b"), managed_paths=[str(home / "a")])
    assert p is None and "no_duplicate" in _failed(checks)


def test_unwritable_parent_rejected(home):
    if os.getuid() == 0:
        pytest.skip("root bypasses permission checks")
    ro = home / "ro"; ro.mkdir(); ro.chmod(0o500)
    p, checks = mounts.check_mount_path(str(ro / "x"))
    assert p is None and "path_writable" in _failed(checks)


def test_mount_table_decodes_escaped_spaces(tmp_path, monkeypatch):
    f = tmp_path / "m"; f.write_text("r: /home/u/My\\040Drive fuse.rclone rw 0 0\n")
    monkeypatch.setattr(mounts, "PROC_MOUNTS", str(f))
    assert mounts.is_mounted("/home/u/My Drive")


def test_process_identity_never_matches_a_stranger():
    assert not mounts.is_our_process(os.getpid(), mounts.start_ticks(os.getpid()), "/x")   # not rclone
    assert not mounts.is_our_process(os.getpid(), "1", "/x")
    assert not mounts.is_our_process(None, None, "/x")
    assert not mounts.is_our_process(999999999, "1", "/x")


# ------------------------------------------------------ static security
def test_no_shell_true_and_no_os_system_in_cloud_code():
    files = list((ROOT / "src" / "core" / "cloud").glob("*.py")) + [ROOT / "src" / "api" / "cloud_routes.py",
                                                                    ROOT / "src" / "core" / "rclone.py"]
    for f in files:
        text = f.read_text()
        assert not re.search(r"shell\s*=\s*True", text), f
        assert "os.system" not in text and "os.popen" not in text, f
        assert "eval(" not in text and "exec(" not in text.replace("os.exec", ""), f


def test_routes_do_not_expose_arbitrary_execution():
    from src.api import cloud_routes
    for _, rx, _, _ in cloud_routes._COMPILED:
        assert not re.search(r"exec|shell|command|run", rx.pattern)
