"""systemd user service: one canonical unit, install/uninstall, migration.

systemctl is replaced by an in-memory fake (no real systemd is touched);
real-systemd behaviour is NOT verified here.  The persistent-service
cooperation test starts the real serve-api process (no systemd).
"""
import json
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.cli.main as cli_main
from src.core import appdirs, instance, service as svc

ROOT = Path(__file__).resolve().parent.parent


class FakeSystemd:
    """Behaves like `systemctl --user` for the verbs the code uses."""

    def __init__(self, reachable=True):
        self.reachable = reachable
        self.active, self.enabled = set(), set()
        self.calls, self.fail = [], {}

    def __call__(self, cmd, **kw):
        assert cmd[:2] == ["systemctl", "--user"], cmd
        verb, args = cmd[2], cmd[3:]
        self.calls.append((verb, *args))
        if verb in self.fail:
            return SimpleNamespace(returncode=1, stdout="", stderr=self.fail[verb])
        if verb == "show-environment":
            return SimpleNamespace(returncode=0 if self.reachable else 1, stdout="", stderr="")
        if verb == "is-active":
            return SimpleNamespace(returncode=0 if args[0] in self.active else 3, stdout="", stderr="")
        if verb == "is-enabled":
            on = args[0] in self.enabled
            return SimpleNamespace(returncode=0 if on else 1,
                                   stdout="enabled\n" if on else "disabled\n", stderr="")
        if verb == "stop":
            self.active.discard(args[0])
        elif verb == "restart":
            self.active.add(args[0])
        elif verb == "enable":
            self.enabled.add(args[0])
        elif verb == "disable":
            self.enabled.discard(args[0])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def verbs(self):
        return [c[0] for c in self.calls]


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in ("HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    (tmp_path / "home").mkdir()
    return SimpleNamespace(tmp=tmp_path, sd=FakeSystemd(),
                           units=tmp_path / "config" / "systemd" / "user",
                           data=tmp_path / "data" / "cloudplayx")


def _install(env, **kw):
    msgs = []
    path = svc.install(runner=env.sd, which=lambda n: "/usr/bin/systemctl",
                       say=msgs.append, **kw)
    return path, msgs


def _uninstall(env, which=lambda n: "/usr/bin/systemctl"):
    msgs = []
    removed = svc.uninstall(runner=env.sd, which=which, say=msgs.append)
    return removed, msgs


LEGACY = "[Unit]\nDescription=CloudPlay X Linux JSON REST API\n[Service]\nExecStart=/x\n"


# ----------------------------------------------------------------- template
def test_single_canonical_template_and_no_legacy_name_in_code():
    assert (ROOT / "src/core/services/cloudplayx.service").is_file()
    assert not (ROOT / "src/core/services/hermes-cloudplayx.service").exists()
    offenders = []
    for f in list((ROOT / "src").rglob("*.py")) + list((ROOT / "packaging").glob("*.sh")) + [ROOT / "README.md"]:
        if "hermes-cloudplayx" in f.read_text(encoding="utf-8") and f.name not in ("service.py", "install.sh"):
            offenders.append(str(f.relative_to(ROOT)))
    assert not offenders, offenders


def test_template_directives():
    t = (ROOT / "src/core/services/cloudplayx.service").read_text()
    for needle in ("[Unit]", "[Service]", "[Install]",
                   "Description=CloudPlay X Linux JSON REST API",
                   "WorkingDirectory=@APP_ROOT@", "PYTHONPATH=@APP_ROOT@",
                   "CLOUDPLAY_DB=@DATA_DIR@/cloudplay.db",
                   "CLOUDPLAY_CACHE=@DATA_DIR@/cache",
                   "--host 127.0.0.1", "--port @PORT@", "--register",
                   "Restart=on-failure", "UMask=0077", "NoNewPrivileges=yes",
                   "WantedBy=default.target"):
        assert needle in t, needle


def test_render_fills_paths_and_keeps_data_out_of_install_dir(env):
    unit = svc.render_unit(app_root="/opt/cloudplayx", python="/usr/bin/python3",
                           data_dir=str(env.data), port=8123)
    assert "@" not in unit.replace("@", "", 0) or not re.search(r"@[A-Z_]+@", unit)
    assert f'CLOUDPLAY_DB={env.data}/cloudplay.db"' in unit
    assert "WorkingDirectory=/opt/cloudplayx" in unit
    assert "--port 8123" in unit and "/opt/cloudplayx/cloudplay.db" not in unit
    assert "0.0.0.0" not in unit


def test_render_rejects_unsafe_values(env):
    with pytest.raises(svc.ServiceError):
        svc.render_unit(app_root="/opt/x\nExecStart=/bin/evil", python="/usr/bin/python3")
    with pytest.raises(svc.ServiceError):
        svc.render_unit(python="/usr/bin/python3", port=0)
    with pytest.raises(svc.ServiceError):
        svc.render_unit(python="/usr/bin/python3", port="8000")
    with pytest.raises(svc.ServiceError):
        svc.render_unit(python="/path with space/python3")
    assert "100%%" in svc.render_unit(app_root="/opt/100%", python="/usr/bin/python3")


# ------------------------------------------------------------------ install
def test_install_writes_one_unit_and_runs_expected_commands(env):
    path, msgs = _install(env)
    assert path == env.units / "cloudplayx.service" and path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    text = path.read_text()
    assert f'CLOUDPLAY_DB={env.data}/cloudplay.db' in text
    assert f'CLOUDPLAY_CACHE={env.data}/cache' in text
    assert f"WorkingDirectory={svc.APP_ROOT}" in text
    assert [f.name for f in env.units.iterdir()] == ["cloudplayx.service"]
    v = env.sd.verbs()
    assert v.index("daemon-reload") < v.index("enable") < v.index("restart")
    assert ("enable", "cloudplayx.service") in env.sd.calls
    assert stat.S_IMODE(env.data.stat().st_mode) == 0o700
    assert "cloudplayx.service" in env.sd.active


def test_install_no_start_does_not_start(env):
    _install(env, start=False)
    assert "restart" not in env.sd.verbs() and "cloudplayx.service" not in env.sd.active


def test_repeated_install_is_idempotent_upgrade(env):
    p1, _ = _install(env)
    first = p1.read_text()
    p2, _ = _install(env)
    assert p1 == p2 and p2.read_text() == first
    assert len(list(env.units.iterdir())) == 1
    assert not list(env.units.glob("*.tmp"))


def test_install_refuses_to_overwrite_a_foreign_unit(env):
    env.units.mkdir(parents=True)
    (env.units / "cloudplayx.service").write_text("[Service]\nExecStart=/bin/other\n")
    with pytest.raises(svc.ServiceError, match="not created by CloudPlay X"):
        _install(env)
    assert "other" in (env.units / "cloudplayx.service").read_text()


def test_install_migrates_only_our_legacy_unit(env):
    env.units.mkdir(parents=True)
    (env.units / "hermes-cloudplayx.service").write_text(LEGACY)
    env.sd.active.add("hermes-cloudplayx.service"); env.sd.enabled.add("hermes-cloudplayx.service")
    _, msgs = _install(env)
    assert not (env.units / "hermes-cloudplayx.service").exists()
    assert "hermes-cloudplayx.service" not in env.sd.active | env.sd.enabled
    assert any("migrated" in m for m in msgs)


def test_foreign_unit_with_legacy_name_is_left_alone(env):
    env.units.mkdir(parents=True)
    foreign = env.units / "hermes-cloudplayx.service"
    foreign.write_text("[Unit]\nDescription=Someone else's thing\n")
    env.sd.active.add("hermes-cloudplayx.service")
    _, msgs = _install(env)
    assert foreign.exists() and "hermes-cloudplayx.service" in env.sd.active
    assert ("stop", "hermes-cloudplayx.service") not in env.sd.calls


def test_install_reports_missing_or_unreachable_systemd(env):
    with pytest.raises(svc.ServiceError, match="systemd is not available"):
        svc.install(runner=env.sd, which=lambda n: None, say=lambda m: None)
    env.sd.reachable = False
    with pytest.raises(svc.ServiceError, match="not reachable"):
        _install(env)


@pytest.mark.parametrize("verb", ["enable", "daemon-reload", "restart"])
def test_install_surfaces_systemctl_failures(env, verb):
    env.sd.fail[verb] = "boom"
    with pytest.raises(svc.ServiceError, match="boom"):
        _install(env)


# ---------------------------------------------------------------- uninstall
def test_uninstall_order_and_data_preserved(env):
    _install(env)
    (env.data / "cache").mkdir(); (env.data / "cloudplay.db").write_text("DATA")
    env.sd.calls.clear()
    removed, msgs = _uninstall(env)
    assert removed and not (env.units / "cloudplayx.service").exists()
    v = env.sd.verbs()
    assert v.index("stop") < v.index("disable") < v.index("daemon-reload")
    assert (env.data / "cloudplay.db").read_text() == "DATA" and (env.data / "cache").is_dir()
    assert not env.sd.active and not env.sd.enabled


def test_uninstall_is_idempotent(env):
    _install(env)
    assert _uninstall(env)[0] is True
    n = len(env.sd.calls)
    removed, msgs = _uninstall(env)
    assert removed is False and any("nothing to do" in m for m in msgs)
    later = [c[0] for c in env.sd.calls[n:]]
    assert not {"stop", "disable", "daemon-reload"} & set(later)


def test_uninstall_skips_stop_when_not_running_and_disable_when_not_enabled(env):
    _install(env, start=False)
    env.sd.enabled.clear()
    env.sd.calls.clear()
    _uninstall(env)
    assert "stop" not in env.sd.verbs() and "disable" not in env.sd.verbs()
    assert not (env.units / "cloudplayx.service").exists()


def test_uninstall_leaves_unrelated_units_untouched(env):
    _install(env)
    other = env.units / "other.service"
    other.write_text("[Service]\nExecStart=/bin/true\n")
    foreign_same_name = env.units / "hermes-cloudplayx.service"
    foreign_same_name.write_text("[Unit]\nDescription=not ours\n")
    _uninstall(env)
    assert other.exists() and foreign_same_name.exists()


def test_uninstall_without_systemd_removes_files_only(env):
    _install(env)
    removed, msgs = _uninstall(env, which=lambda n: None)
    assert removed and any("not available" in m for m in msgs)
    assert not (env.units / "cloudplayx.service").exists()


def test_uninstall_failure_to_stop_keeps_unit_file(env):
    _install(env)
    env.sd.fail["stop"] = "refused"
    with pytest.raises(svc.ServiceError, match="refused"):
        _uninstall(env)
    assert (env.units / "cloudplayx.service").exists()      # not orphaned running


def test_install_uninstall_cycles(env):
    for _ in range(3):
        _install(env)
        assert _uninstall(env)[0] is True
    assert list(env.units.iterdir()) == []


# ----------------------------------------------------------- CLI wrappers
def test_cli_wrappers_exit_nonzero_with_clear_message(env, capsys):
    from unittest import mock
    with mock.patch.object(svc, "install", side_effect=svc.ServiceError("systemd is not available")):
        with pytest.raises(SystemExit) as e:
            cli_main.cmd_install_service(SimpleNamespace(port=8000, no_start=False))
    assert e.value.code == 1 and "systemd is not available" in capsys.readouterr().err
    with mock.patch.object(svc, "uninstall", side_effect=svc.ServiceError("nope")):
        with pytest.raises(SystemExit):
            cli_main.cmd_uninstall_service(SimpleNamespace())


def test_cli_install_service_flags_exist():
    out = subprocess.run([sys.executable, "-m", "src.cli.main", "install-service", "--help"],
                         cwd=ROOT, capture_output=True, text=True)
    assert "--port" in out.stdout and "--no-start" in out.stdout


# ------------------------------- GUI + persistent service cooperation (real)
def _wait(pred, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.1)
    return None


def test_gui_attaches_to_persistent_service_and_never_stops_it(env):
    """serve-api --register (what systemd runs) + the launcher's backend logic."""
    from src.gui import app
    e = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1",
             CLOUDPLAY_DB=str(env.data / "cloudplay.db"), CLOUDPLAY_CACHE=str(env.data / "cache"))
    proc = subprocess.Popen([sys.executable, "-m", "src.cli.main", "serve-api",
                             "--host", "127.0.0.1", "--port", "0", "--register"],
                            cwd=ROOT, env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        reg = env.data / instance.REGISTRY_NAME
        info = _wait(lambda: reg.exists() and json.loads(reg.read_text()))
        assert info and info["owner"] == "service" and info["pid"] == proc.pid
        assert "shutdown_token" not in info                       # service has no remote shutdown
        os.environ["CLOUDPLAY_DB"] = str(env.data / "cloudplay.db")
        try:
            be = app.resolve_backend()
        finally:
            os.environ.pop("CLOUDPLAY_DB", None)
        assert not be.owned and be.owner == "service" and be.url == info["url"]
        be.stop()                                                  # closing the GUI
        assert proc.poll() is None
        st = instance.fetch_identity(info["port"])
        assert st and st["owner"] == "service"
        assert stat.S_IMODE((env.data / "cloudplay.db").stat().st_mode) == 0o600
        # shutdown is not available for the service
        import urllib.request, urllib.error
        req = urllib.request.Request(info["url"] + "/api/shutdown", data=b"{}", method="POST",
                                     headers={"X-CloudPlay-Shutdown": "x"})
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(req, timeout=3)
        assert err.value.code == 404
    finally:
        proc.send_signal(signal.SIGTERM)
        rc = proc.wait(timeout=10)
    assert rc == 0                                                 # clean SIGTERM exit
    assert not (env.data / instance.REGISTRY_NAME).exists()
    assert _wait(lambda: instance.fetch_identity(info["port"]) is None, 3)
