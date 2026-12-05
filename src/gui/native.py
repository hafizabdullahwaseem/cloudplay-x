"""GTK3 + WebKit2 window with staged failure recovery.

Every stage that can fail raises :class:`NativeUnavailable` with a
human-readable reason (missing python3-gi, missing WebKit typelib, no
display, WebView/window creation failure).  Partially created widgets are
destroyed before the exception leaves, so the caller can fall back to the
browser and stop the API server it owns.

The toolkit is injected (``tk``) so the failure paths are unit-testable
without a display.  The real window is NOT exercised by the test-suite.
"""
import html
import logging
import signal
from types import SimpleNamespace

from src.gui import geometry
from src.gui.origin import EXTERNAL, LOCAL, classify

log = logging.getLogger("cloudplayx.gui")

APP_ID = "org.cloudplayx.App"
RETRY_URI = "cloudplayx-internal:retry"      # handled before classification

_PAGE_CSS = ("body{font-family:sans-serif;background:#0b1220;color:#dbe4f3;"
             "display:flex;align-items:center;justify-content:center;"
             "height:100vh;margin:0}.b{max-width:34em;padding:2em;text-align:center}"
             "a.btn{display:inline-block;margin-top:1em;padding:.6em 1.4em;"
             "background:#2563eb;color:#fff;border-radius:6px;text-decoration:none}"
             "small{opacity:.7}")


def loading_page() -> str:
    return (f"<!doctype html><meta charset=utf-8><style>{_PAGE_CSS}</style>"
            "<div class=b><h2>CLOUDPLAY X</h2><p>Starting local services…</p></div>")


def error_page(message: str, detail: str = "") -> str:
    """Error state with a controlled retry (message is HTML-escaped)."""
    return (f"<!doctype html><meta charset=utf-8><style>{_PAGE_CSS}</style>"
            f"<div class=b><h2>CLOUDPLAY X could not start</h2>"
            f"<p>{html.escape(message)}</p>"
            f"<p><small>{html.escape(detail)}</small></p>"
            f"<a class=btn href=\"{RETRY_URI}\">Retry</a></div>")


class NativeUnavailable(Exception):
    """Native window cannot be used; ``reason`` is shown to the user."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def load_toolkit(importer=None):
    """Import GTK3/WebKit2 and return a namespace; raise NativeUnavailable."""
    try:
        if importer is not None:
            gi = importer()
        else:
            import gi
    except ImportError:
        raise NativeUnavailable(
            "python3-gi is not installed (sudo apt install python3-gi)")
    try:
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
    except ValueError:
        raise NativeUnavailable("GTK 3 typelib is not installed "
                                "(sudo apt install gir1.2-gtk-3.0)")
    for ver in ("4.1", "4.0"):
        try:
            gi.require_version("WebKit2", ver)
            break
        except ValueError:
            continue
    else:
        raise NativeUnavailable("WebKit2 typelib is not installed "
                                "(sudo apt install gir1.2-webkit2-4.1)")
    try:
        from gi.repository import Gdk, Gio, GLib, Gtk, WebKit2
    except (ImportError, ValueError) as exc:
        raise NativeUnavailable(f"GTK/WebKit could not be loaded ({exc})")
    try:
        ok = Gtk.init_check()
        ok = ok[0] if isinstance(ok, tuple) else bool(ok)
    except Exception as exc:                     # noqa: BLE001
        raise NativeUnavailable(f"display initialisation failed ({exc})")
    if not ok:
        raise NativeUnavailable("no graphical display is available "
                                "(DISPLAY/WAYLAND_DISPLAY not usable)")
    return SimpleNamespace(Gtk=Gtk, Gdk=Gdk, Gio=Gio, GLib=GLib, WebKit2=WebKit2)


def screen_size(tk):
    """Primary monitor size in logical pixels, or None."""
    try:
        display = tk.Gdk.Display.get_default()
        mon = display.get_primary_monitor() or display.get_monitor(0)
        g = mon.get_geometry()
        return g.width, g.height
    except Exception:                            # noqa: BLE001
        return None


class NativeApp:
    """Single-instance GTK application showing the local UI."""

    def __init__(self, tk, log=log):
        self.tk, self.log = tk, log
        self.app = None
        self.win = None
        self.view = None
        self.url = None
        self.origin = None
        self.error = None            # set by callbacks, raised after run()
        self.health_check = None     # callable(url) -> (ok, detail), run off-thread
        self.open_external = None    # callable(uri)

    # ---- single instance ------------------------------------------------
    def register(self) -> bool:
        """Create/register the Gtk.Application.  Returns True when another
        instance already owns the app (it has been asked to raise its window
        and *this* process should exit without starting anything)."""
        try:
            self.app = self.tk.Gtk.Application.new(APP_ID, 0)
            self.app.register(None)
        except Exception as exc:                 # noqa: BLE001
            # No session bus etc.: run unregistered (multi-launch is then
            # handled by the registry/instance check in the launcher).
            self.log.warning("single-instance registration unavailable: %s", exc)
            try:
                self.app = self.tk.Gtk.Application.new(APP_ID, 0)
            except Exception as exc2:            # noqa: BLE001
                raise NativeUnavailable(f"GTK application could not be created ({exc2})")
            return False
        if self.app.get_is_remote():
            try:
                self.app.activate()
            except Exception:                    # noqa: BLE001
                pass
            return True
        return False

    # ---- run ------------------------------------------------------------
    def run(self, url, origin, health_check, open_external) -> None:
        """Show the window for *url*; block until it closes."""
        self.url, self.origin = url, origin
        self.health_check, self.open_external = health_check, open_external
        self.app.connect("activate", self._on_activate)
        self._install_signals()
        self.app.run(None)
        if self.error is not None:
            err, self.error = self.error, None
            raise err

    def _install_signals(self):
        glib = self.tk.GLib
        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                glib.unix_signal_add(glib.PRIORITY_DEFAULT, int(sig), self._on_signal)
        except Exception as exc:                 # noqa: BLE001
            self.log.warning("GLib signal integration unavailable: %s", exc)

    def _on_signal(self, *_a):
        self.log.info("termination signal received; closing window")
        self.quit()
        return False

    def quit(self):
        try:
            self._save_geometry()
            self.app.quit()
        except Exception:                        # noqa: BLE001
            pass

    # ---- window construction (staged, with cleanup) ------------------------
    def _on_activate(self, _app):
        if self.win is not None:                 # second launch: just raise it
            try:
                self.win.present()
            except Exception:                    # noqa: BLE001
                pass
            return
        try:
            self._build()
        except NativeUnavailable as exc:
            self._abort(exc)
        except Exception as exc:                 # noqa: BLE001
            self._abort(NativeUnavailable(f"window creation failed ({exc})"))

    def _abort(self, exc):
        self.error = exc
        self._destroy_partial()
        try:
            self.app.quit()
        except Exception:                        # noqa: BLE001
            pass

    def _destroy_partial(self):
        for w in (self.view, self.win):
            try:
                if w is not None:
                    w.destroy()
            except Exception:                    # noqa: BLE001
                pass
        self.view = self.win = None

    def _build(self):
        tk = self.tk
        try:
            self.win = tk.Gtk.ApplicationWindow(application=self.app)
        except Exception as exc:                 # noqa: BLE001
            raise NativeUnavailable(f"window could not be created ({exc})")
        try:
            self.view = tk.WebKit2.WebView()
        except Exception as exc:                 # noqa: BLE001
            raise NativeUnavailable(f"WebKit view could not be created ({exc})")

        geo = geometry.compute_geometry(
            *(screen_size(tk) or (0, 0)), saved=geometry.load_saved())
        self.win.set_title("CLOUDPLAY X")
        self.win.set_icon_name("cloudplayx")
        self.win.set_size_request(geo["min_width"], geo["min_height"])
        self.win.set_default_size(geo["width"], geo["height"])
        if geo["maximized"]:
            self.win.maximize()
        self.view.connect("decide-policy", self._on_policy)
        self.view.connect("load-failed", self._on_load_failed)
        self.win.connect("key-press-event", self._on_key)
        self.win.connect("delete-event", self._on_delete)
        self.win.add(self.view)
        self.view.load_html(loading_page(), None)       # visible immediately
        self.win.show_all()
        self.view.grab_focus()                          # keyboard navigation
        self._start_health_check()

    # ---- startup: health check off the UI thread ------------------------
    def _start_health_check(self):
        import threading
        glib = self.tk.GLib

        def work():
            ok, detail = self.health_check(self.url)
            glib.idle_add(self._after_health, ok, detail)

        threading.Thread(target=work, name="cloudplay-health", daemon=True).start()

    def _after_health(self, ok, detail):
        if self.view is None:
            return False
        if ok:
            self.view.load_uri(self.url)
        else:
            self.view.load_html(error_page(
                "The local service did not become ready.", detail), None)
        return False                                    # run once

    # ---- policy / events --------------------------------------------------
    def _on_policy(self, _view, decision, dtype):
        wk = self.tk.WebKit2
        types = (wk.PolicyDecisionType.NAVIGATION_ACTION,
                 wk.PolicyDecisionType.NEW_WINDOW_ACTION)
        if dtype not in types:
            return False
        uri = decision.get_navigation_action().get_request().get_uri()
        if uri == RETRY_URI:
            decision.ignore()
            self.view.load_html(loading_page(), None)
            self._start_health_check()
            return True
        if uri.startswith("about:") or uri == "":
            return False                                # our own load_html pages
        verdict = classify(uri, self.origin)
        if verdict == LOCAL and dtype == wk.PolicyDecisionType.NAVIGATION_ACTION:
            return False                                # allow
        decision.ignore()
        if verdict == EXTERNAL and self.open_external:
            self.open_external(uri)
        else:
            self.log.warning("blocked navigation to unsupported URI scheme/origin")
        return True

    def _on_load_failed(self, view, _event, uri, error):
        view.load_html(error_page("The page could not be loaded.",
                                  getattr(error, "message", "")), None)
        return True

    def _on_key(self, _w, event):
        Gdk = self.tk.Gdk
        ctrl = bool(event.state & Gdk.ModifierType.CONTROL_MASK)
        key = event.keyval
        if ctrl and key in (Gdk.KEY_q, Gdk.KEY_Q):
            self.quit(); return True
        if (ctrl and key in (Gdk.KEY_r, Gdk.KEY_R)) or key == Gdk.KEY_F5:
            self.view.reload(); return True
        return False

    def _on_delete(self, *_a):
        self._save_geometry()
        return False                                    # let GTK close the window

    def _save_geometry(self):
        try:
            if self.win is None:
                return
            maximized = bool(self.win.is_maximized())
            if not maximized:
                w, h = self.win.get_size()
                geometry.save(w, h, False)
            else:
                prev = geometry.load_saved() or {}
                geometry.save(prev.get("width", geometry.TARGET_W),
                              prev.get("height", geometry.TARGET_H), True)
        except Exception:                               # noqa: BLE001
            pass
