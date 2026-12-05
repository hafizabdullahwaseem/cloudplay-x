"""Lightweight JSON REST API server for the CloudPlay X Linux 10-page UI.

Built only on the Python standard library (http.server + socketserver),
so it stays lightweight enough for the 2.8 GB RAM target.

Public assets served by this server:
    GET /api/dashboard      -> cache stats + catalogue counts
    GET /api/games          -> game library catalogue
    GET /api/models         -> AI models with local_status
    GET /api/agents         -> AI agents + skills
    POST /api/pin           -> {"asset_id": N, "asset_type": "ai_model"}
    POST /api/evict         -> {"asset_type": "ai_model"}
"""

from __future__ import annotations

import collections
import json
import mimetypes
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from src.api import cloud_routes
from pathlib import Path
from urllib.parse import urlparse

from src.api import queries
from src.core import instance as instance_mod
from src.core import library as library_mod
from src.core import storage_manager as storage_mgr
from src.core import manifest as manifest_mod
from src.db import database as db

DEFAULT_PORT = 8000
DEFAULT_HOST = "127.0.0.1"
DEFAULT_DB = "cloudplay.db"
NBUDGET = 8 * 1024 ** 3
from src.version import VERSION as APP_VERSION  # noqa: E402

# Frontend served from the same origin as the API (so no CORS is needed).
# Override with CLOUDPLAY_FRONTEND; default is <repo>/frontend.
FRONTEND_DIR = Path(os.environ.get("CLOUDPLAY_FRONTEND")
                    or Path(__file__).resolve().parents[2] / "frontend")
_STATIC_TYPES = {".html", ".css", ".js", ".svg", ".png", ".jpg", ".jpeg",
                 ".webp", ".ico", ".woff2", ".json"}
# Strict CSP: only same-origin scripts/styles/connections, no inline script.
_CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'")

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_STARTED_AT = time.time()
_LOGS = collections.deque(maxlen=300)     # redacted recent log lines
_BIND_LOOPBACK = True                     # set by make_server()
# Identity of this process for GUI/service cooperation (see core/instance.py)
_INSTANCE = {"id": "", "owner": "cli", "token": None, "db_id": ""}
_LAST_ACTIVITY = time.monotonic()         # updated by every non-probe request


def last_activity() -> float:
    """time.monotonic() of the most recent real request (probes excluded)."""
    return _LAST_ACTIVITY


def db_id(db_path) -> str:
    return instance_mod.db_id(db_path)


_MODEL_FORMATS = ("GGUF", "Safetensors", "ONNX", "PyTorch", "other")
_HEX_RE = re.compile(r"^[0-9a-fA-F]{16,128}$")


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _env_db_path() -> str:
    """Database location: CLOUDPLAY_DB env var, else 'cloudplay.db'."""
    return os.environ.get("CLOUDPLAY_DB") or DEFAULT_DB


def _db_conn(db_path: str):
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def _send_json(handler, status, payload):
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


MAX_BODY_BYTES = 1024 * 1024


def _read_body(handler) -> dict:
    """Read and parse the request body as a JSON object.  Raises on bad input."""
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError as exc:
        raise ValueError("invalid Content-Length") from exc
    if length <= 0:
        return {}
    if length > MAX_BODY_BYTES:
        raise ValueError(f"body too large (max {MAX_BODY_BYTES} bytes)")
    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON body: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("JSON body must be an object")
    return data


def _host_of(host_header: str) -> str:
    """Hostname part of a Host header ('[::1]:80' -> '::1')."""
    host_header = host_header.strip()
    if host_header.startswith("["):
        return host_header[1:].split("]", 1)[0]
    return host_header.rsplit(":", 1)[0] if ":" in host_header else host_header


def _dict_rows(rows):
    return [dict(row) for row in rows]


# ----------------------------------------------------------------------
# Helpers (cont.)
# ----------------------------------------------------------------------
def _send_html(handler, status, html):
    body = html.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


# ----------------------------------------------------------------------
# Dashboard template (dark-mode, single-file, dependency-free)
# ----------------------------------------------------------------------
CSS = """
  :root {
    --bg: #0f0f14;
    --surface: #16161e;
    --surface-2: #1c1c26;
    --text: #e6e6ee;
    --muted: #9a9aa6;
    --accent: #6c5ce7;
    --border: #2a2a36;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: "Segoe UI", system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    min-height: 100vh;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 12px 20px;
    border-bottom: 1px solid var(--border);
  }
  h1 { font-size: 1.1rem; font-weight: 600; }
  nav ul { list-style: none; display: flex; gap: 12px; flex-wrap: wrap; }
  nav a {
    color: var(--muted);
    text-decoration: none;
    padding: 6px 10px;
    border-radius: 6px;
    font-size: 0.9rem;
  }
  nav a:hover { background: var(--surface-2); color: var(--text); }
  main { max-width: 960px; margin: 0 auto; padding: 20px; padding-bottom: 60px; }
  .page { display: none; }
  .page.active { display: block; }
  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
    margin-bottom: 16px;
  }
  .stat {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 12px 14px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface-2);
  }
  .stat .label { color: var(--muted); font-size: 0.85rem; }
  .stat .value { font-weight: 600; color: var(--accent); font-size: 1.1rem; }
  footer {
    position: fixed;
    bottom: 0; left: 0; right: 0;
    padding: 12px 20px;
    text-align: center;
    font-size: 0.8rem;
    color: var(--muted);
    border-top: 1px solid var(--border);
  }
  @media (max-width: 600px) {
    nav ul { gap: 8px; }
  }
"""

JS = """
  fetch('/api/dashboard')
    .then(function (r) { if (!r.ok) throw new Error('bad response'); return r.json(); })
    .then(function (d) {
      var cache = d.cache || {};
      var storage = d.storage || {};
      document.getElementById('cache-used').textContent = formatBytes(cache.used_bytes || 0);
      document.getElementById('games-count').textContent = (storage.games) || 0;
      document.getElementById('models-count').textContent = (storage.models) || 0;
    })
    .catch(function () {
      document.getElementById('cache-used').textContent = '—';
    });

  function formatBytes(bytes) {
    if (bytes === 0) return '0 B';
    var units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
    var i = Math.floor(Math.log(bytes) / Math.log(1024));
    return (bytes / Math.pow(1024, i)).toFixed(1) + ' ' + units[i];
  }
"""

HTML = f"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>CloudPlay X Linux</title>
<style>{CSS}</style>
</head>
<body>
<header>
  <h1>CloudPlay X Linux</h1>
  <nav>
    <ul>
      <li><a href="#dashboard">Dashboard</a></li>
      <li><a href="#cloud-storage">Cloud Storage</a></li>
      <li><a href="#game-library">Game Library</a></li>
      <li><a href="#ai-workspace">AI Workspace</a></li>
      <li><a href="#model-library">Model Library</a></li>
      <li><a href="#smart-cache">Smart Cache</a></li>
      <li><a href="#intelligent-engine">Intelligent Engine</a></li>
      <li><a href="#performance-monitor">Performance Monitor</a></li>
      <li><a href="#settings">Settings</a></li>
      <li><a href="#diagnostics">Diagnostics</a></li>
    </ul>
  </nav>
</header>
<main>
  <section id="dashboard" class="page active">
    <h1>Dashboard</h1>
    <div class="card">
      <div class="stat"><span class="label">Cache Used</span><span class="value" id="cache-used">&mdash;</span></div>
      <div class="stat"><span class="label">Total Games</span><span class="value" id="games-count">&mdash;</span></div>
      <div class="stat"><span class="label">AI Models</span><span class="value" id="models-count">&mdash;</span></div>
    </div>
  </section>

  <section id="cloud-storage" class="page">
    <h1>Cloud Storage</h1>
    <p class="muted">Cloud storage overview &mdash; coming soon.</p>
  </section>
  <section id="game-library" class="page">
    <h1>Game Library</h1>
    <p class="muted">Your game catalogue &mdash; coming soon.</p>
  </section>
  <section id="ai-workspace" class="page">
    <h1>AI Workspace</h1>
    <p class="muted">AI workspace &mdash; coming soon.</p>
  </section>
  <section id="model-library" class="page">
    <h1>Model Library</h1>
    <p class="muted">Installed AI models &mdash; coming soon.</p>
  </section>
  <section id="smart-cache" class="page">
    <h1>Smart Cache</h1>
    <p class="muted">Smart cache overview &mdash; coming soon.</p>
  </section>
  <section id="intelligent-engine" class="page">
    <h1>Intelligent Engine</h1>
    <p class="muted">Intelligent engine &mdash; coming soon.</p>
  </section>
  <section id="performance-monitor" class="page">
    <h1>Performance Monitor</h1>
    <p class="muted">Performance monitor &mdash; coming soon.</p>
  </section>
  <section id="settings" class="page">
    <h1>Settings</h1>
    <p class="muted">Settings &mdash; coming soon.</p>
  </section>
  <section id="diagnostics" class="page">
    <h1>Diagnostics</h1>
    <p class="muted">Diagnostics &mdash; coming soon.</p>
  </section>
</main>
<footer>CloudPlay X Linux &mdash; lightweight local UI &copy; 2026</footer>
<script>{JS}</script>
</body>
</html>
"""
def _load_api_key() -> str | None:
    """Load the API key from CLOUDPLAY_API_KEY or ~/.hermes/.env."""
    configured = os.environ.get("CLOUDPLAY_API_KEY")
    if configured:
        return configured
    env_file = Path.home() / ".hermes" / ".env"
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        if key.strip() == "CLOUDPLAY_API_KEY":
            return value.strip()
    return None


def _authorized(handler) -> bool:
    """Return True if *handler* carries a valid Bearer token (if one is set)."""
    expected = _load_api_key()
    if not expected:
        return True  # no key configured -> access allowed (development)
    provided = handler.headers.get("Authorization", "")
    return provided == f"Bearer {expected}"


# ----------------------------------------------------------------------
# Request handler
# ----------------------------------------------------------------------
class APIHandler(BaseHTTPRequestHandler):
    server_version = "CloudPlayAPI/1.0"

    # ------------------------------------------------------------------
    def _send_json(self, status, payload):
        _send_json(self, status, payload)

    # ------------------------------------------------------------------
    def do_GET(self):
        self._dispatch(self._route_get)

    def do_POST(self):
        self._dispatch(self._route_post)

    def do_PUT(self):
        self._dispatch(self._route_cloud_write)

    def do_DELETE(self):
        self._dispatch(self._route_cloud_write)

    def _route_cloud_write(self):
        parsed = urlparse(self.path)
        if not cloud_routes.dispatch(self, self.command, parsed.path, parsed.query,
                                     _read_body, _authorized):
            self._send_json(404, {"error": "not found", "path": parsed.path})

    def do_OPTIONS(self):
        # Deliberately no CORS headers: the UI is served from this same
        # origin, so cross-origin preflights are refused.
        self._send_json(405, {"error": "method not allowed",
                              "detail": "cross-origin requests are not "
                                        "supported"})

    # ------------------------------------------------------------------
    def _dispatch(self, route):
        """Run *route*; any failure becomes a JSON error, never a dropped
        connection, and never leaks a traceback to the client."""
        global _LAST_ACTIVITY
        try:
            if self.path.split("?")[0].rstrip("/") != "/api/identity":
                _LAST_ACTIVITY = time.monotonic()
            if self._request_allowed():
                route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except sqlite3.Error as exc:
            self._fail(503, "database error", exc)
        except Exception as exc:  # noqa: BLE001 - last-resort boundary
            self._fail(500, "internal error", exc)

    def _fail(self, status, error, exc):
        line = queries.redact(f"{type(exc).__name__}: {exc}")
        _LOGS.append(f"{time.strftime('%H:%M:%S')} ERROR {self.command} "
                     f"{self.path.split('?')[0]} -> {line}")
        sys.stderr.write(queries.redact(traceback.format_exc()))
        try:
            self._send_json(status, {"error": error, "detail": line})
        except OSError:
            pass

    def _request_allowed(self) -> bool:
        """Local-only policy: block DNS-rebinding and cross-site writes."""
        host_header = self.headers.get("Host", "")
        if _BIND_LOOPBACK and _host_of(host_header) not in _LOOPBACK:
            self._send_json(403, {"error": "forbidden",
                                  "detail": "unexpected Host header"})
            return False
        origin = self.headers.get("Origin")
        if origin and self.command in ("POST", "PUT", "DELETE") \
                and urlparse(origin).netloc != host_header:
            self._send_json(403, {"error": "forbidden",
                                  "detail": "cross-origin request refused"})
            return False
        return True

    # ------------------------------------------------------------------
    def _route_get(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path.startswith("/api/cloud/") and cloud_routes.dispatch(
                self, "GET", path, parsed.query, _read_body, _authorized):
            return

        if path == "/":
            self._handle_root()
        elif path.startswith("/assets/"):
            self._serve_static(path)
        elif path == "/api/ping":
            self._send_json(200, {"ok": True})
        elif path == "/api/identity":
            self._send_json(200, {"app": "cloudplayx", "version": APP_VERSION,
                                  "instance_id": _INSTANCE["id"],
                                  "owner": _INSTANCE["owner"],
                                  "pid": os.getpid(),
                                  "db_id": _INSTANCE["db_id"]})
        elif path == "/api/dashboard":
            self._handle_dashboard()
        elif path == "/api/games":
            self._handle_games()
        elif path == "/api/models":
            self._handle_models()
        elif path == "/api/agents":
            self._handle_agents()
        elif re.fullmatch(r"/api/transfers/[a-z_]+/\d+", path):
            _, _, _, t, i = path.split("/")
            if t not in storage_mgr.VALID_ASSET_TYPES:
                self._send_json(404, {"error": "not found"})
            else:
                self._send_json(200, {"transfer": _STORAGE.transfer_status(t, int(i)),
                                      "readiness": _STORAGE.asset_readiness(t, int(i))})
        elif re.fullmatch(r"/api/agents/\d+/dependencies", path):
            self._handle_agent_dependencies(int(path.split("/")[3]))
        elif path == "/api/cloud":
            self._send_json(200, queries.cloud(_STORAGE.db_path))
        elif path == "/api/cache":
            self._send_json(200, queries.cache_overview(
                _STORAGE.db_path, _STORAGE.cache_dir))
        elif path == "/api/engine":
            self._send_json(200, queries.engine(_STORAGE.db_path))
        elif path == "/api/system":
            self._send_json(200, queries.system(_STORAGE.cache_dir))
        elif path == "/api/health":
            self._send_json(200, queries.health(
                _STORAGE.db_path, _STORAGE.cache_dir, _STARTED_AT,
                APP_VERSION))
        elif path == "/api/logs":
            self._send_json(200, {"lines": list(_LOGS)})
        else:
            self._send_json(404, {"error": "not found", "path": path})

    # ------------------------------------------------------------------
    def _route_post(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/api/shutdown":
            self._handle_shutdown()
            return

        if path.startswith("/api/cloud/") and cloud_routes.dispatch(
                self, "POST", path, parsed.query, _read_body, _authorized):
            return

        # State-changing endpoints require a Bearer token when one is set.
        if path in ("/api/pin", "/api/evict", "/api/games", "/api/models",
                    "/api/cache/verify", "/api/cache/lock", "/api/cache/touch",
                    "/api/pin/manifest"):
            if not _authorized(self):
                self._send_json(401, {"error": "unauthorized",
                                      "detail": "missing or invalid Bearer token"})
                return

        try:
            body = _read_body(self)
        except ValueError as exc:
            self._send_json(400, {"error": "Bad request", "detail": str(exc)})
            return

        if path == "/api/pin":
            self._handle_pin(body)
        elif path == "/api/evict":
            self._handle_evict(body)
        elif path == "/api/games":
            self._handle_add_game(body)
        elif path == "/api/models":
            self._handle_add_model(body)
        elif path == "/api/pin/manifest":
            self._handle_pin_manifest(body)
        elif path in ("/api/cache/verify", "/api/cache/lock", "/api/cache/touch"):
            self._handle_cache_block_op(path.rsplit("/", 1)[1], body)
        else:
            self._send_json(404, {"error": "not found", "path": path})

    # ------------------------------------------------------------------
    def _handle_dashboard(self):
        storage = _STORAGE
        used_bytes, block_count, asset_count = storage.cache_stats()
        with _db_conn(_STORAGE.db_path) as conn:
            n_games = conn.execute("SELECT COUNT(*) AS c FROM games").fetchone()["c"]
            n_models = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_models").fetchone()["c"]
            n_agents = conn.execute(
                "SELECT COUNT(*) AS c FROM ai_agents").fetchone()["c"]
            n_skills = conn.execute(
                "SELECT COUNT(*) AS c FROM skills").fetchone()["c"]

        payload = {
            "cache": {
                "used_bytes": used_bytes,
                "blocks": block_count,
                "distinct_assets": asset_count,
            },
            "storage": {
                "games": n_games,
                "models": n_models,
                "agents": n_agents,
                "skills": n_skills,
            },
            "uptime_seconds": int(time.time() - _STARTED_AT),
        }
        # Additive: existing keys above are unchanged for old clients.
        payload.update(queries.dashboard_extras(
            _STORAGE.db_path, _STORAGE.cache_dir))
        self._send_json(200, payload)

    def _handle_games(self):
        with _db_conn(_STORAGE.db_path) as conn:
            rows = conn.execute(
                "SELECT game_id, name, executable, steam_app_id, "
                "size_bytes, cloud_path, virtual_drive_id, local_status, "
                "created_at, updated_at FROM games ORDER BY game_id"
            ).fetchall()
        self._send_json(200, {"games": _dict_rows(rows)})

    def _handle_models(self):
        with _db_conn(_STORAGE.db_path) as conn:
            rows = conn.execute(
                "SELECT model_id, name, format, size_bytes, quantization, "
                "checksum, local_status, account_id, drive_id, model_path, "
                "created_at FROM ai_models ORDER BY model_id"
            ).fetchall()
        self._send_json(200, {"models": _dict_rows(rows)})

    def _handle_agents(self):
        with _db_conn(_STORAGE.db_path) as conn:
            agents = conn.execute(
                "SELECT agent_id, name, agent_type, model_id, config, "
                "manifest_path, status, local_status, created_at "
                "FROM ai_agents ORDER BY agent_id"
            ).fetchall()
            skills = conn.execute(
                "SELECT skill_id, name, agent_id, skill_directory, "
                "version, checksum, status, local_status FROM skills "
                "ORDER BY skill_id"
            ).fetchall()
        # SECURITY: the raw ``config`` column may hold API keys or tokens and
        # is never returned.  Clients only learn whether one is present.
        safe_agents = []
        for row in _dict_rows(agents):
            cfg = row.pop("config", None)
            manifest = row.pop("manifest_path", None)
            row["config_present"] = (
                cfg is not None and str(cfg).strip() not in ("", "{}", "null", "[]"))
            row["manifest_present"] = bool(manifest and str(manifest).strip())
            safe_agents.append(row)
        self._send_json(200, {"agents": safe_agents,
                              "skills": _dict_rows(skills)})

    def _handle_shutdown(self):
        """Stop an instance owned by the desktop launcher.

        Only enabled when the launcher started the server with a random
        per-launch token (never for the persistent service).  The request
        must carry it in ``X-CloudPlay-Shutdown``; combined with the Host
        and cross-origin checks, an unrelated web page cannot stop the app.
        """
        import hmac
        expected = _INSTANCE.get("token")
        if not expected:
            self._send_json(404, {"error": "not found",
                                  "detail": "shutdown is not enabled for this instance"})
            return
        given = self.headers.get("X-CloudPlay-Shutdown", "")
        if not hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
            self._send_json(403, {"error": "forbidden",
                                  "detail": "missing or invalid shutdown token"})
            return
        _LOGS.append(f"{time.strftime('%H:%M:%S')} INFO shutdown requested via API")
        self._send_json(200, {"ok": True, "status": "shutting down"})
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def _handle_agent_dependencies(self, agent_id: int):
        try:
            plan = _STORAGE.dependency_plan(agent_id)
        except storage_mgr.AssetNotFoundError as exc:
            self._send_json(404, {"error": "not found", "detail": str(exc)})
            return
        self._send_json(200, plan)

    # ------------------------------------------------------------------
    def _handle_root(self):
        index = FRONTEND_DIR / "index.html"
        if index.is_file():
            self._serve_file(index)
        else:  # no frontend build present: keep the minimal built-in page
            _send_html(self, 200, HTML)

    def _serve_static(self, url_path: str):
        """Serve a file under FRONTEND_DIR; traversal and odd types refused."""
        rel = url_path.lstrip("/")
        target = (FRONTEND_DIR / rel).resolve()
        root = FRONTEND_DIR.resolve()
        if root not in target.parents or target.suffix.lower() \
                not in _STATIC_TYPES or not target.is_file():
            self._send_json(404, {"error": "not found", "path": url_path})
            return
        self._serve_file(target)

    def _serve_file(self, target: Path):
        body = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if target.suffix.lower() in (".js", ".css", ".html", ".json", ".svg"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        if target.suffix.lower() == ".html":
            self.send_header("Content-Security-Policy", _CSP)
            self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------
    # Catalogue writes (thin, validated wrappers over existing logic)
    # ------------------------------------------------------------------
    def _handle_add_game(self, body: dict):
        name = body.get("name")
        cloud_path = body.get("cloud_path")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200 \
                or not isinstance(cloud_path, str) \
                or not 1 <= len(cloud_path.strip()) <= 500:
            self._send_json(400, {"error": "Bad request", "detail":
                                  "expected {name (1-200 chars), cloud_path "
                                  "(1-500 chars)}"})
            return
        steam = body.get("steam_app_id")
        if steam is not None and (isinstance(steam, bool)
                                  or not isinstance(steam, int) or steam < 0):
            self._send_json(400, {"error": "Bad request",
                                  "detail": "steam_app_id must be an integer"})
            return
        exe = body.get("executable")
        if exe is not None and (not isinstance(exe, str) or len(exe) > 500):
            self._send_json(400, {"error": "Bad request",
                                  "detail": "executable must be a string"})
            return
        game_id = library_mod.add_game(
            name.strip(), cloud_path.strip(), db_path=_STORAGE.db_path,
            executable=exe, steam_app_id=steam)
        self._send_json(201, {"ok": True, "game_id": game_id})

    def _handle_add_model(self, body: dict):
        name, fmt = body.get("name"), body.get("format")
        size = body.get("size_bytes", 0)
        checksum = body.get("checksum")
        quant = body.get("quantization")
        path = body.get("model_path")
        problems = []
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 200:
            problems.append("name (1-200 chars)")
        if fmt not in _MODEL_FORMATS:
            problems.append("format one of " + "/".join(_MODEL_FORMATS))
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            problems.append("size_bytes (integer >= 0)")
        if checksum is not None and not (isinstance(checksum, str)
                                         and _HEX_RE.match(checksum)):
            problems.append("checksum (16-128 hex chars)")
        for label, val in (("quantization", quant), ("model_path", path)):
            if val is not None and (not isinstance(val, str) or len(val) > 500):
                problems.append(label + " (string)")
        if problems:
            self._send_json(400, {"error": "Bad request",
                                  "detail": "invalid: " + ", ".join(problems)})
            return
        with db.get_connection(_STORAGE.db_path) as conn:
            cur = conn.execute(
                "INSERT INTO ai_models (name, format, size_bytes, "
                "quantization, checksum, model_path, local_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'Not Cached')",
                (name.strip(), fmt, size, quant, checksum, path))
            conn.commit()
            model_id = int(cur.lastrowid)
        self._send_json(201, {"ok": True, "model_id": model_id})

    def _handle_pin(self, body: dict):
        try:
            asset_id = int(body.get("asset_id"))
            asset_type = str(body.get("asset_type"))
        except (TypeError, ValueError):
            self._send_json(400, {"error": "Bad request",
                                  "detail": "expected {asset_id, asset_type}"})
            return

        try:
            block_id = _STORAGE.pin_to_cache(asset_id, asset_type)
        except storage_mgr.AssetNotFoundError as exc:
            self._send_json(404, {"error": "not found",
                                  "detail": str(exc)})
            return
        except storage_mgr.StorageError as exc:
            self._send_json(409, {"error": "cache conflict",
                                  "code": getattr(exc, "code", "storage_error"),
                                  "detail": str(exc)})
            return

        self._send_json(200, {"ok": True, "asset_type": asset_type,
                              "asset_id": asset_id, "block_id": block_id})

    def _handle_pin_manifest(self, body: dict):
        aid, atype = body.get("asset_id"), body.get("asset_type")
        if (isinstance(aid, bool) or not isinstance(aid, int) or aid < 1
                or atype not in storage_mgr.VALID_ASSET_TYPES
                or not isinstance(body.get("manifest", {}), dict)):
            self._send_json(400, {"error": "Bad request",
                                  "detail": "expected {asset_type, asset_id, manifest?}"})
            return
        try:
            res = _STORAGE.pin_manifest(atype, aid, body.get("manifest"))
        except storage_mgr.AssetNotFoundError as exc:
            self._send_json(404, {"error": "not found", "detail": str(exc)})
            return
        except manifest_mod.TransferError as exc:
            self._send_json(502, {"error": "transfer failed", "file": exc.rel,
                                  "detail": exc.reason,
                                  "state": _STORAGE.transfer_status(atype, aid)})
            return
        except storage_mgr.StorageError as exc:
            self._send_json(409, {"error": "cache conflict",
                                  "code": getattr(exc, "code", "storage_error"),
                                  "detail": str(exc)})
            return
        self._send_json(200, {"ok": True, **res,
                              "readiness": _STORAGE.asset_readiness(atype, aid)})

    def _handle_cache_block_op(self, op: str, body: dict):
        """verify (real SHA-256), lock/unlock, touch (record use) one block."""
        if op == "verify" and "asset_id" in body:      # whole-asset verification
            aid = body.get("asset_id")
            atype = body.get("asset_type")
            if (isinstance(aid, bool) or not isinstance(aid, int) or aid < 1
                    or atype not in storage_mgr.VALID_ASSET_TYPES):
                self._send_json(400, {"error": "Bad request",
                                      "detail": "expected {asset_id:int, asset_type}"})
                return
            self._send_json(200, {"ok": True, **_STORAGE.verify_integrity(aid, atype)})
            return
        raw = body.get("block_id")
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            self._send_json(400, {"error": "Bad request",
                                  "detail": "block_id must be a positive integer"})
            return
        if op == "verify":
            res = _STORAGE.verify_block(raw)
            code = 404 if res["reason"] == "no such cache block" else 200
            self._send_json(code, {"ok": code == 200, **res})
            return
        if op == "lock":
            if not isinstance(body.get("locked", True), bool):
                self._send_json(400, {"error": "Bad request",
                                      "detail": "locked must be true or false"})
                return
            done = _STORAGE.set_block_lock(raw, body.get("locked", True))
        else:
            done = _STORAGE.touch_block(raw)
        self._send_json(200 if done else 404,
                        {"ok": done, "block_id": raw, **({} if done else {"error": "not found"})})

    def _handle_evict(self, body: dict):
        """Evict one exact block (``{"block_id": n}``) or, for backward
        compatibility, the oldest safely evictable block of a type
        (``{"asset_type": t}``).  The response always says what really
        happened; ``ok`` is true only when a file was really evicted or a
        stale record cleaned."""
        if "block_id" in body:
            try:
                block_id = int(body["block_id"])
                if isinstance(body["block_id"], bool) or block_id < 1:
                    raise ValueError
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Bad request",
                                      "detail": "block_id must be a positive integer"})
                return
            result = _STORAGE.evict_block(block_id)
            status = result["status"]
            code = {"evicted": 200, "stale_record_removed": 200,
                    "not_found": 404, "protected": 409, "locked": 409,
                    "failed": 500}[status]
            payload = {"ok": code == 200,
                       "evicted": 1 if status == "evicted" else 0, **result}
            if code != 200:
                payload["detail"] = result.get("reason", "")
                payload["error"] = ("not found" if code == 404 else
                                    "eviction refused" if code == 409 else
                                    "eviction failed")
            self._send_json(code, payload)
            return

        asset_type = str(body.get("asset_type"))
        try:
            detail = _STORAGE.evict_lru_detailed(asset_type)
        except storage_mgr.StorageError as exc:
            self._send_json(409, {"error": "eviction failed",
                                  "detail": str(exc)})
            return
        evicted = 1 if detail["evicted"] else 0
        self._send_json(200, {"ok": True, "asset_type": asset_type,
                              "evicted": evicted,
                              "stale_removed": len(detail["stale_removed"]),
                              "skipped_protected": len(detail["skipped"]),
                              "detail": detail})

    # ------------------------------------------------------------------
    def log_message(self, fmt, *args):
        line = queries.redact(f"{self.address_string()} - {fmt % args}")
        _LOGS.append(f"{time.strftime('%H:%M:%S')} {line}")
        sys.stderr.write(f"[api] {line}\n")


# ----------------------------------------------------------------------
# Server factory
# ----------------------------------------------------------------------
class _CloudAwareServer(ThreadingHTTPServer):
    """Closing the server also shuts the cloud supervisor down (unmounts our
    drives when the user chose that; stops auth/transfer children)."""

    def server_close(self):
        try:
            cloud_routes.shutdown()
        finally:
            super().server_close()


def make_server(db_path=None, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
                *, instance_id: str = "", owner: str = "cli",
                shutdown_token=None):
    """Build and return a ThreadingHTTPServer + its storage manager.

    ``instance_id`` / ``owner`` identify this process to GUI clients;
    ``shutdown_token`` (launcher-owned instances only) enables
    ``POST /api/shutdown``.
    """
    global _STORAGE, _BIND_LOOPBACK, _STARTED_AT
    db_path = db_path or _env_db_path()
    # Idempotent: creates missing tables and upgrades legacy databases so
    # the API never queries a schema that does not exist.
    db.init_schema(db_path)
    _INSTANCE.update(id=instance_id, owner=owner, token=shutdown_token,
                     db_id=db_id(db_path))
    _STORAGE = storage_mgr.StorageManager(db_path)
    _BIND_LOOPBACK = host in _LOOPBACK
    _STARTED_AT = time.time()
    if not _BIND_LOOPBACK:
        sys.stderr.write(
            "[api] WARNING: bound to a non-loopback address; set "
            "CLOUDPLAY_API_KEY and firewall this port.\n")
    server = _CloudAwareServer((host, port), APIHandler)
    server.daemon_threads = True
    cloud_routes.configure(db_path, _STORAGE.cache_dir,
                           start=os.environ.get("CLOUDPLAY_CLOUD_AUTOSTART", "1") != "0")
    return server, _STORAGE


_STORAGE = None  # set by make_server()


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(
        prog="cloudplay serve-api",
        description="Start the CloudPlay X Linux JSON REST API (10-page UI backend).",
    )
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="TCP port (default: 8000)")
    parser.add_argument("--db", default=None,
                        help="SQLite database path (default: $CLOUDPLAY_DB or cloudplay.db)")
    args = parser.parse_args(argv)

    server, storage = make_server(db_path=args.db, host=args.host,
                                  port=args.port)
    print(f"CloudPlay X Linux API server listening at "
          f"http://{args.host}:{args.port}/")
    print(f"Database: {storage.db_path}")
    import signal

    def _term(*_a):                       # run the same cleanup as Ctrl+C
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nAPI server stopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
