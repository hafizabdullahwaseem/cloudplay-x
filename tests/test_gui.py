"""Desktop launcher tests (temporary HOME/XDG, real loopback servers).

The real GTK/WebKit window is NOT exercised: failure recovery is tested with
a fake toolkit, which proves our control flow, not GTK itself.
"""
import json
import os
import signal
import socket
import stat
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from src.core import appdirs, instance
from src.gui import app, geometry, native
from src.gui.origin import EXTERNAL, LOCAL, REJECT, classify, parse_origin

LOCAL_ORIGIN = ("http", "127.0.0.1", 8000)


@pytest.fixture
def home(tmp_path, monkeypatch):
    for k in ("HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("CLOUDPLAY_DB", raising=False)
    monkeypatch.delenv("CLOUDPLAY_CACHE", raising=False)
    monkeypatch.delenv("CLOUDPLAY_API_KEY", raising=False)
    monkeypatch.delenv("CLOUDPLAY_IDLE_TIMEOUT", raising=False)
    app.apply_default_env()
    return tmp_path


def _port_closed(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _get(url, headers=None, method="GET", data=None):
    req = urllib.request.Request(url, headers=headers or {}, method=method, data=data)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


# ------------------------------------------------------------ exact origin
@pytest.mark.parametrize("uri,expected", [
    ("http://127.0.0.1:8000/", LOCAL),
    ("http://127.0.0.1:8000/#/cache?x=1", LOCAL),
    ("HTTP://127.0.0.1:8000/a", LOCAL),                      # scheme case
    ("http://127.0.0.1:8001/", EXTERNAL),                    # different port
    ("http://127.0.0.1/", EXTERNAL),                         # default port 80
    ("http://localhost:8000/", EXTERNAL),                    # different hostname
    ("http://127.0.0.2:8000/", EXTERNAL),
    ("http://127.0.0.1.evil.com:8000/", EXTERNAL),           # prefix host attack
    ("http://127.0.0.1:8000.evil.com/", REJECT),             # prefix port attack
    ("http://127.0.0.1:80001/", REJECT),
    ("http://127.0.0.1:8000@evil.com/", REJECT),             # userinfo trick
    ("http://evil.com#@127.0.0.1:8000/", EXTERNAL),
    ("https://127.0.0.1:8000/", EXTERNAL),                   # https vs http
    ("https://example.com/page", EXTERNAL),
    ("http://example.com", EXTERNAL),
    ("javascript:alert(1)", REJECT),
    ("JaVaScRiPt:alert(1)", REJECT),
    ("file:///etc/passwd", REJECT),
    ("data:text/html,<script>1</script>", REJECT),
    ("ftp://127.0.0.1:8000/", REJECT),
    ("cloudplay://open", REJECT),
    ("about:blank", REJECT),
    ("", REJECT),
    ("http://", REJECT),
    ("http://127.0.0.1:8000/ with space", REJECT),
    ("http://127.0.0.1:8000/\n", REJECT),
])
def test_origin_classification(uri, expected):
    assert classify(uri, LOCAL_ORIGIN) == expected


def test_origin_default_ports_and_non_strings():
    assert parse_origin("https://x.org") == ("https", "x.org", 443)
    assert parse_origin("http://x.org") == ("http", "x.org", 80)
    assert parse_origin(None) is None and parse_origin(123) is None
    assert classify("http://x" + "a" * 5000, LOCAL_ORIGIN) == REJECT


# ---------------------------------------------------------------- geometry
def test_geometry_fits_small_and_target_screens():
    g = geometry.compute_geometry(1280, 720)
    assert g["width"] <= 1280 and g["height"] <= 720          # never exceeds screen
    g = geometry.compute_geometry(1024, 600)
    assert g["width"] <= 1024 and g["height"] <= 600
    assert g["min_width"] <= g["width"] and g["min_height"] <= g["height"]
    g = geometry.compute_geometry(1920, 1080)
    assert (g["width"], g["height"]) == (1280, 720)
    tiny = geometry.compute_geometry(640, 400)
    assert tiny["min_width"] <= tiny["width"] <= 640


def test_geometry_saved_clamped_and_garbage_ignored():
    g = geometry.compute_geometry(1366, 768, {"width": 5000, "height": 5000})
    assert g["width"] <= 1366 and g["height"] <= 768
    g = geometry.compute_geometry(1366, 768, {"width": 10, "height": 10})
    assert g["width"] >= g["min_width"]
    g = geometry.compute_geometry(1366, 768, {"width": "x"})
    # garbage saved value -> defaults (1280x720) clamped to 92% of 1366x768
    assert (g["width"], g["height"]) == (1256, 706)
    assert geometry.compute_geometry(None, None)["width"] > 0


def test_geometry_roundtrip_private_file(home):
    geometry.save(900, 600, False)
    assert geometry.load_saved()["width"] == 900
    f = appdirs.state_dir() / "window.json"
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


# --------------------------------------------------- native: failure paths
class _Fake:
    """Configurable fake toolkit pieces."""


def _gi(require=None, init_ok=True, repo=True):
    class GI:
        def require_version(self, ns, ver):
            if require and require(ns, ver):
                raise ValueError("Namespace not available")
    return GI()


def test_load_toolkit_reports_each_missing_piece(monkeypatch):
    def no_gi():
        raise ImportError("no gi")
    with pytest.raises(native.NativeUnavailable, match="python3-gi"):
        native.load_toolkit(no_gi)
    with pytest.raises(native.NativeUnavailable, match="GTK 3"):
        native.load_toolkit(lambda: _gi(lambda ns, v: ns == "Gtk"))
    with pytest.raises(native.NativeUnavailable, match="WebKit2"):
        native.load_toolkit(lambda: _gi(lambda ns, v: ns == "WebKit2"))


def _fake_toolkit(webview_raises=None, window_raises=None, remote=False,
                  register_raises=False):
    events = SimpleNamespace(destroyed=[], quit=0, activated=0, loaded=[])

    class Widget:
        def __init__(self, name):
            self.name = name
        def destroy(self): events.destroyed.append(self.name)
        def connect(self, *a, **k): pass
        def set_title(self, *a): pass
        def set_icon_name(self, *a): pass
        def set_size_request(self, *a): pass
        def set_default_size(self, *a): pass
        def maximize(self): pass
        def add(self, *a): pass
        def show_all(self): pass
        def present(self): pass
        def grab_focus(self): pass
        def load_html(self, html, base): events.loaded.append(html)
        def load_uri(self, uri): events.loaded.append(uri)

    class Win(Widget):
        def __init__(self, application=None):
            if window_raises:
                raise window_raises
            super().__init__("window")

    class View(Widget):
        def __init__(self):
            if webview_raises:
                raise webview_raises
            super().__init__("view")

    class App:
        def register(self, c):
            if register_raises:
                raise RuntimeError("no session bus")
        def get_is_remote(self): return remote
        def activate(self): events.activated += 1
        def connect(self, *a): self.cb = a[1]
        def quit(self): events.quit += 1
        def run(self, argv): self.cb(self)

    Gtk = SimpleNamespace(
        Application=SimpleNamespace(new=lambda i, f: App()),
        ApplicationWindow=Win)
    PD = SimpleNamespace(NAVIGATION_ACTION=1, NEW_WINDOW_ACTION=2, RESPONSE=3)
    tk = SimpleNamespace(
        Gtk=Gtk, Gdk=SimpleNamespace(Display=SimpleNamespace(get_default=lambda: None)),
        GLib=SimpleNamespace(PRIORITY_DEFAULT=0,
                             unix_signal_add=lambda *a: 1,
                             idle_add=lambda f, *a: None),
        WebKit2=SimpleNamespace(WebView=View, PolicyDecisionType=PD))
    return tk, events


def test_webview_failure_cleans_up_and_reports(home):
    tk, ev = _fake_toolkit(webview_raises=RuntimeError("webkit boom"))
    na = native.NativeApp(tk)
    assert na.register() is False
    with pytest.raises(native.NativeUnavailable, match="WebKit view"):
        na.run("http://127.0.0.1:1", ("http", "127.0.0.1", 1), lambda u: (True, ""), None)
    assert "window" in ev.destroyed and ev.quit >= 1    # partial window destroyed


def test_window_failure_reports(home):
    tk, ev = _fake_toolkit(window_raises=RuntimeError("no screen"))
    na = native.NativeApp(tk)
    na.register()
    with pytest.raises(native.NativeUnavailable, match="window could not be created"):
        na.run("http://127.0.0.1:1", ("http", "127.0.0.1", 1), lambda u: (True, ""), None)


def test_register_remote_instance_raises_existing_window(home):
    tk, ev = _fake_toolkit(remote=True)
    assert native.NativeApp(tk).register() is True and ev.activated == 1


def test_register_without_session_bus_still_runs(home):
    tk, ev = _fake_toolkit(register_raises=True)
    assert native.NativeApp(tk).register() is False


def _decision(uri):
    ignored = []
    act = SimpleNamespace(get_request=lambda: SimpleNamespace(get_uri=lambda: uri))
    return SimpleNamespace(get_navigation_action=lambda: act,
                           ignore=lambda: ignored.append(uri)), ignored


def test_navigation_policy(home):
    tk, ev = _fake_toolkit()
    na = native.NativeApp(tk)
    na.register()
    opened = []
    na.origin, na.open_external = LOCAL_ORIGIN, opened.append
    na.view = SimpleNamespace(load_html=lambda *a: None)
    na._start_health_check = lambda: None
    NAV = 1
    d, ig = _decision("http://127.0.0.1:8000/#/cache")
    assert na._on_policy(None, d, NAV) is False and not ig       # allowed
    d, ig = _decision("https://example.com/x")
    assert na._on_policy(None, d, NAV) is True and ig and opened == ["https://example.com/x"]
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "foo://x",
                "http://127.0.0.1:8000.evil.com/"):
        d, ig = _decision(bad)
        assert na._on_policy(None, d, NAV) is True and ig, bad
    assert opened == ["https://example.com/x"]                    # nothing else opened
    d, ig = _decision("http://127.0.0.1:8000/")                  # new window -> never
    assert na._on_policy(None, d, 2) is True and ig
    d, ig = _decision(native.RETRY_URI)
    assert na._on_policy(None, d, NAV) is True and ig


def test_error_page_escapes_html():
    page = native.error_page("<script>x</script>", "a&b")
    assert "<script>x" not in page and "&lt;script&gt;" in page


# -------------------------------------------- backend ownership / identity
def test_owned_backend_identity_registry_and_clean_stop(home):
    be = app.start_owned()
    port = be.server.server_address[1]
    reg = appdirs.data_dir() / instance.REGISTRY_NAME
    assert stat.S_IMODE(reg.stat().st_mode) == 0o600
    assert stat.S_IMODE(appdirs.data_dir().stat().st_mode) == 0o700
    info = json.loads(reg.read_text())
    assert info["owner"] == "gui" and info["pid"] == os.getpid()
    assert instance.verify_instance(info) and be.alive()
    assert be.url.startswith("http://127.0.0.1:") and info["host"] == "127.0.0.1"
    be.stop(); be.stop()                                   # idempotent
    assert not be.alive() and _port_closed(port) and not reg.exists()


def test_second_launch_attaches_and_never_stops_the_first(home):
    first = app.resolve_backend()
    try:
        second = app.resolve_backend()
        assert first.owned and not second.owned and second.url == first.url
        second.stop()                                      # attached: no-op
        assert first.alive() and _get(first.url + "/api/health")[0] == 200
    finally:
        first.stop()


def test_instance_with_different_database_is_not_adopted(home, tmp_path):
    first = app.resolve_backend()
    try:
        other = app.resolve_backend(db_path=str(tmp_path / "other.db"))
        assert other.owned and other.url != first.url and not other.registered
        other.stop()
        assert first.alive()
        assert json.loads((appdirs.data_dir() / instance.REGISTRY_NAME).read_text())["instance_id"] == first.instance_id
    finally:
        first.stop()


def test_unrelated_process_on_recorded_port_is_not_trusted(home):
    class H(urllib.request.BaseHandler):
        pass
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Imposter(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"app": "cloudplayx", "instance_id": "forged",
                               "pid": os.getpid(), "db_id": ""}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(body)))
            self.end_headers(); self.wfile.write(body)
        def log_message(self, *a): pass
    srv = HTTPServer(("127.0.0.1", 0), Imposter)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        instance.write_registry({"app": "cloudplayx", "instance_id": "real",
                                 "pid": os.getpid(), "host": "127.0.0.1",
                                 "port": srv.server_address[1], "owner": "service", "db_id": ""})
        assert instance.find_running_instance() is None
        be = app.resolve_backend()          # must start its own, not adopt the imposter
        assert be.owned and be.url != f"http://127.0.0.1:{srv.server_address[1]}"
        be.stop()
    finally:
        srv.shutdown(); srv.server_close()


def test_stale_registry_with_dead_pid_is_cleaned(home):
    instance.write_registry({"app": "cloudplayx", "instance_id": "x", "pid": 2 ** 22 + 12345,
                             "host": "127.0.0.1", "port": 9, "owner": "gui"})
    assert instance.find_running_instance() is None
    assert not (appdirs.data_dir() / instance.REGISTRY_NAME).exists()


def test_non_loopback_registry_host_rejected(home):
    assert not instance.verify_instance({"pid": os.getpid(), "host": "10.0.0.5", "port": 80})
    assert not instance.verify_instance({"pid": os.getpid(), "port": 70000})
    assert not instance.verify_instance("nope")


# --------------------------------------------------------------- shutdown
def test_shutdown_endpoint_requires_token_and_same_origin(home):
    be = app.start_owned()
    try:
        url = be.url + "/api/shutdown"
        assert _get(url, method="POST", data=b"{}")[0] == 403                     # no token
        assert _get(url, {"X-CloudPlay-Shutdown": "wrong"}, "POST", b"{}")[0] == 403
        assert _get(url, {"X-CloudPlay-Shutdown": be.token,
                          "Origin": "http://evil.example"}, "POST", b"{}")[0] == 403
        assert be.alive()
        st, body = _get(url, {"X-CloudPlay-Shutdown": be.token}, "POST", b"{}")
        assert st == 200 and "shutting down" in body
        be.thread.join(5)
        assert not be.alive()
    finally:
        be.stop()


def test_shutdown_disabled_for_service_instances(home):
    from src.api import server as api_server
    srv, _ = api_server.make_server(db_path=str(home / "svc.db"), host="127.0.0.1", port=0,
                                    instance_id="svc", owner="service")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/api/shutdown"
        assert _get(url, {"X-CloudPlay-Shutdown": "anything"}, "POST", b"{}")[0] == 404
    finally:
        srv.shutdown(); srv.server_close()


def test_quit_running_stops_owned_instance(home, capsys):
    be = app.start_owned()
    port = be.server.server_address[1]
    # quit_running verifies via the registry; the instance is in this process,
    # so wait for the server thread rather than the pid.
    from unittest import mock
    with mock.patch.object(instance, "pid_alive", side_effect=[True, True, False, False, False, False]):
        rc = app.quit_running(timeout=3)
    be.thread.join(5)
    assert rc == 0 and not be.alive()
    be.stop()                                  # releases the socket
    assert _port_closed(port)
    assert app.quit_running() == 0 and "not running" in capsys.readouterr().out


# ----------------------------------------------------- browser fallback
def test_failed_browser_open_is_visible_and_cleans_up(home, monkeypatch):
    be = app.start_owned()
    port = be.server.server_address[1]
    seen = []
    monkeypatch.setattr(app, "notify_error", lambda t, m: seen.append((t, m)))
    rc = app.run_browser(be, SimpleNamespace(idle_timeout=None), opener=lambda u: False)
    assert rc == app.EXIT_BROWSER and seen and "manually" in seen[0][1]
    assert not be.alive() and _port_closed(port)
    assert not (appdirs.data_dir() / instance.REGISTRY_NAME).exists()


def test_browser_open_exception_is_handled(home, monkeypatch):
    be = app.start_owned()
    monkeypatch.setattr(app, "notify_error", lambda t, m: None)
    def boom(u): raise RuntimeError("no browser")
    assert app.run_browser(be, SimpleNamespace(idle_timeout=None), opener=boom) == app.EXIT_BROWSER
    assert not be.alive()


def test_browser_url_carries_token_only_in_fragment_and_never_logged(home, caplog):
    be = app.start_owned()
    urls = []
    ev = threading.Event(); ev.set()
    try:
        app.run_browser(be, SimpleNamespace(idle_timeout=None),
                        opener=lambda u: urls.append(u) or True, stop_event=ev)
    finally:
        be.stop()
    assert urls[0].startswith(be.url + "/#cpx=") and be.token in urls[0]
    assert "?" not in urls[0]                              # fragment never reaches the server
    assert be.token not in app.redact(f"opening {urls[0]}")


def test_idle_timeout_stops_owned_server(home, monkeypatch):
    monkeypatch.setattr(app, "POLL_SECONDS", 0.05)
    be = app.start_owned()
    port = be.server.server_address[1]
    t0 = time.monotonic()
    rc = app.run_browser(be, SimpleNamespace(idle_timeout=1), opener=lambda u: True)
    assert rc == 0 and time.monotonic() - t0 < 6
    assert not be.alive() and _port_closed(port)


def test_sigterm_stops_browser_mode_cleanly(home, monkeypatch):
    monkeypatch.setattr(app, "POLL_SECONDS", 0.05)
    be = app.start_owned()
    port = be.server.server_address[1]
    threading.Timer(0.4, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
    rc = app.run_browser(be, SimpleNamespace(idle_timeout=0), opener=lambda u: True)
    assert rc == 0 and not be.alive() and _port_closed(port)
    assert signal.getsignal(signal.SIGTERM) != signal.SIG_IGN


def test_sigint_stops_browser_mode_cleanly(home, monkeypatch):
    monkeypatch.setattr(app, "POLL_SECONDS", 0.05)
    be = app.start_owned()
    threading.Timer(0.4, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
    assert app.run_browser(be, SimpleNamespace(idle_timeout=0), opener=lambda u: True) == 0
    assert not be.alive()


def test_quit_via_api_ends_browser_loop(home, monkeypatch):
    monkeypatch.setattr(app, "POLL_SECONDS", 0.05)
    be = app.start_owned()
    threading.Timer(0.3, lambda: _get(be.url + "/api/shutdown",
                    {"X-CloudPlay-Shutdown": be.token}, "POST", b"{}")).start()
    assert app.run_browser(be, SimpleNamespace(idle_timeout=0), opener=lambda u: True) == 0
    assert not be.alive()


# ---------------------------------------------------------------- main()
def _no_toolkit():
    raise native.NativeUnavailable("python3-gi is not installed")


def test_main_check_reports_reason(home, capsys):
    assert app.main(["--check"], toolkit_loader=_no_toolkit) == 0
    out = capsys.readouterr().out
    assert "unavailable" in out and "browser fallback" in out


def test_main_no_fallback_fails_without_starting_anything(home, monkeypatch):
    monkeypatch.setattr(app, "notify_error", lambda t, m: None)
    assert app.main(["--no-fallback"], toolkit_loader=_no_toolkit) == app.EXIT_NATIVE
    assert not (appdirs.data_dir() / instance.REGISTRY_NAME).exists()


def test_main_falls_back_to_browser_and_leaves_no_orphan(home, monkeypatch):
    monkeypatch.setattr(app, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(app, "notify_error", lambda t, m: None)
    opened = []
    rc = app.main(["--idle-timeout", "1"], toolkit_loader=_no_toolkit,
                  opener=lambda u: opened.append(u) or True)
    assert rc == 0 and opened and opened[0].startswith("http://127.0.0.1:")
    port = int(opened[0].split(":")[2].split("/")[0])
    assert _port_closed(port)
    assert not (appdirs.data_dir() / instance.REGISTRY_NAME).exists()


def test_main_unhealthy_backend_is_reported_and_released(home, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "notify_error", lambda t, m: seen.append(t))
    monkeypatch.setattr(app, "wait_healthy", lambda *a, **k: (False, "timeout"))
    started = []
    real = app.start_owned
    monkeypatch.setattr(app, "start_owned", lambda *a, **k: started.append(real(*a, **k)) or started[-1])
    assert app.main(["--browser"], toolkit_loader=_no_toolkit,
                    opener=lambda u: True) == app.EXIT_HEALTH
    assert seen and not started[0].alive()


def test_main_backend_start_failure(home, monkeypatch):
    seen = []
    monkeypatch.setattr(app, "notify_error", lambda t, m: seen.append(m))
    monkeypatch.setattr(app, "start_owned", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert app.main(["--browser"], toolkit_loader=_no_toolkit) == app.EXIT_BACKEND
    assert "disk full" in seen[0]


def test_main_attaches_to_existing_instance_without_owning(home, monkeypatch):
    first = app.start_owned()
    opened = []
    try:
        rc = app.main(["--browser"], opener=lambda u: opened.append(u) or True)
        assert rc == 0 and opened[0].startswith(first.url)
        assert first.alive()                           # second launch did not stop it
    finally:
        first.stop()


def test_main_native_window_failure_falls_back_and_stops_backend(home, monkeypatch):
    monkeypatch.setattr(app, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(app, "notify_error", lambda t, m: None)
    tk, ev = _fake_toolkit(webview_raises=RuntimeError("boom"))
    opened = []
    rc = app.main(["--idle-timeout", "1"], toolkit_loader=lambda: tk,
                  opener=lambda u: opened.append(u) or True)
    assert rc == 0 and opened and "window" in ev.destroyed
    assert not (appdirs.data_dir() / instance.REGISTRY_NAME).exists()


def test_main_native_closing_window_stops_owned_server(home, monkeypatch):
    """Window closes -> app.run returns -> owned API is stopped."""
    tk, ev = _fake_toolkit()
    ports = []
    real = app.start_owned
    monkeypatch.setattr(app, "start_owned", lambda *a, **k: ports.append(real(*a, **k)) or ports[-1])
    assert app.main([], toolkit_loader=lambda: tk) == 0
    assert not ports[0].alive() and _port_closed(ports[0].server.server_address[1])


def test_wait_healthy_succeeds_and_times_out(home):
    be = app.start_owned()
    try:
        assert app.wait_healthy(be.url, timeout=3) == (True, "")
    finally:
        be.stop()
    ok, detail = app.wait_healthy("http://127.0.0.1:9", timeout=0.3, interval=0.05)
    assert ok is False and detail


# ------------------------------------------------------- logging/redaction
def test_redaction_of_tokens_and_secrets():
    app.register_secret("S3CRET-TOKEN-VALUE")
    assert "S3CRET-TOKEN-VALUE" not in app.redact("x S3CRET-TOKEN-VALUE y")
    assert "abc123" not in app.redact("http://h/#cpx=abc123")
    assert "xyz" not in app.redact('{"api_key": "xyz"}')
    assert "tok" not in app.redact("Authorization: Bearer tok")


def test_log_file_is_private_and_redacted(home):
    path = app.setup_logging()
    app.register_secret("LOGSECRET123")
    app.log.info("opening http://127.0.0.1:1/#cpx=LOGSECRET123")
    for h in app.logging.getLogger("cloudplayx").handlers:
        h.flush()
    text = path.read_text()
    assert "LOGSECRET123" not in text and "[redacted]" in text
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_atomic_write_is_private_and_leaves_no_temp(home):
    target = appdirs.data_dir() / "x.json"
    appdirs.atomic_write_text(target, "{}")
    appdirs.atomic_write_text(target, '{"a":1}')
    assert json.loads(target.read_text()) == {"a": 1}
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert not list(appdirs.data_dir().glob("x.json.*.tmp"))
