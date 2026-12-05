"""CloudPlay X Linux CLI entry point.

Lightweight, pure standard library (argparse + subprocess; SQLite access
is delegated to src.db).

Usage
-----
    python3 -m src.cli.main init [--db PATH]
    python3 -m src.cli.main status [--db PATH]
    python3 -m src.cli.main mount REMOTE MOUNTPOINT [--flags ...]

Environment
-----------
CLOUDPLAY_DB       Path (or env var name) of the SQLite database.
                   Defaults to "cloudplay.db" next to the invocation CWD.
CLOUDPLAY_CACHE    Cache directory used for budget reporting.
                   Defaults to ~/.cloudplay/cache.
CLOUDPLAY_BUDGET_BYTES  Hard budget for the cache; default 8 GiB.
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

# Make `src` importable no matter what CWD the CLI was invoked from.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from src.core import rclone as rclone_mod  # noqa: E402
from src.core import library as lib  # noqa: E402
from src.core import sync as sync_mod  # noqa: E402
from src.core import storage_manager as storage_mgr  # noqa: E402
from src.db import database as db  # noqa: E402

DEFAULT_CACHE_DIR = Path(
    os.environ.get("CLOUDPLAY_CACHE", str(Path.home() / ".cloudplay" / "cache"))
)
_DEFAULT_BUDGET_BYTES = int(os.environ.get("CLOUDPLAY_BUDGET_BYTES", str(8 * 1024 ** 3)))


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
UNIT_SUFFIX = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


def _human_size(num_bytes: int) -> str:
    """Format *num_bytes* in the friendliest binary unit."""
    value = float(num_bytes)
    unit = 0
    while value >= 1024.0 and unit < len(_UNITS) - 1:
        value /= 1024.0
        unit += 1
    return f"{value:,.1f} {UNIT_SUFFIX[unit]}" if unit else f"{num_bytes} B"


def _free_space_bytes(path: Path) -> int:
    """Return free bytes on *path*'s filesystem (0 on any failure)."""
    try:
        st = os.statvfs(str(path))
        return st.f_frsize * st.f_bfree
    except Exception:
        return 0


# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------
def cmd_init(args: argparse.Namespace) -> None:
    """Create the SQLite schema (safe when the database already exists)."""
    db_path = Path(args.db).expanduser()
    db.init_schema(db_path)
    print(f"[init] database schema ready: {db_path}")


def cmd_status(args: argparse.Namespace) -> None:
    """Print current cache size and budget, backed by the SQLite DB."""
    db_path = Path(args.db).expanduser()

    if not db_path.exists():
        # Fresh checkout: lay down the schema so the report is meaningful.
        db.init_schema(db_path)
        print(f"[status] database did not exist; schema initialised at {db_path}")
    elif not db_path.is_file():
        print(f"[status] ERROR: not a database file: {db_path}", file=sys.stderr)
        sys.exit(1)
    else:
        # Robust to partial/corrupt databases: if the cache tables are
        # missing, initialise the schema rather than failing later.
        with db.get_connection(db_path) as conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name='cache_blocks'"
            ).fetchone()
        if row is None:
            db.init_schema(db_path)
            print(f"[status] database was missing the cache schema; "
                  f"initialised it at {db_path}")

    cache_dir = Path(os.environ.get("CLOUDPLAY_CACHE", str(DEFAULT_CACHE_DIR)))
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    budget_bytes = int(os.environ.get("CLOUDPLAY_BUDGET_BYTES", str(_DEFAULT_BUDGET_BYTES)))

    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(length), 0) AS used, COUNT(*) AS blocks "
            "FROM cache_blocks"
        ).fetchone()
    used_bytes = int(row["used"])
    block_count = int(row["blocks"])

    free_bytes = _free_space_bytes(cache_dir)
    remaining = budget_bytes - used_bytes
    budget_ok = remaining > 0

    print("CloudPlay X Linux status")
    print("-" * 40)
    print(f"Database      : {db_path}")
    print(f"Cache used    : {_human_size(used_bytes)} ({used_bytes} bytes)")
    print(f"Cache blocks  : {block_count}")
    print(f"Cache dir     : {cache_dir}")
    print(f"Budget        : {budget_bytes} bytes ({_human_size(budget_bytes)})")
    print(f"Free space    : {free_bytes} bytes ({_human_size(free_bytes)})")
    print(f"Budget status : {'OK' if budget_ok else 'OVER BUDGET'}"
          f" ({remaining} bytes remaining)")


def cmd_mount(args: argparse.Namespace) -> None:
    """Mount *remote* at *mountpoint* via rclone, in the background."""
    if not rclone_mod.is_rclone_installed():
        print("ERROR: 'rclone' is not installed or not on PATH.",
              file=sys.stderr)
        sys.exit(1)
    try:
        proc = rclone_mod.mount(args.remote, args.mountpoint,
                                flags=tuple(args.flags))
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    # Give rclone a short window to reject a bad remote/path before we
    # hand over to the long-running daemon.
    for _ in range(8):
        if proc.poll() is not None:
            print(f"ERROR: rclone exited immediately (rc={proc.returncode}).",
                  file=sys.stderr)
            sys.exit(1)
        time.sleep(0.25)
    log = rclone_mod._log_file()
    print(f"[mount] pid {proc.pid}: rclone mount {args.remote} -> {args.mountpoint}")
    print(f"[mount] stdout/stderr logged to {log} (stop with: kill {proc.pid})")


# ----------------------------------------------------------------------
# Game library subcommands
# ----------------------------------------------------------------------
def cmd_game_add(args: argparse.Namespace) -> None:
    """Add a game (name + its data location on the remote) to the library."""
    db_path = Path(db.DEFAULT_DB_PATH).expanduser()
    if not db_path.exists():
        db.init_schema(db_path)
        print(f"[game add] created new database at {db_path}")
    lib._ensure_cloud_path_column(db_path)
    game_id = lib.add_game(name=args.name, cloud_path=args.cloud_path)
    print(f"[game add] '{args.name}' -> game_id {game_id} "
          f"(cloud_path {args.cloud_path})")


def cmd_game_list(args: argparse.Namespace) -> None:
    """List all games stored in the SQLite library database."""
    db_path = Path(db.DEFAULT_DB_PATH).expanduser()
    if not db_path.exists():
        print("[game list] no database has been initialised yet")
        return
    lib._ensure_cloud_path_column(db_path)
    games = lib.list_games(db_path)
    if not games:
        print("[game list] no games recorded yet")
        return
    print(f"CloudPlay X Linux game library ({len(games)} game(s))")
    print("-" * 72)
    print(f"{'id':>4}  {'name':<28} {'cloud_path'}")
    print("-" * 72)
    for g in games:
        print(f"{g['game_id']:>4}  {g['name']:<28} {g['cloud_path']}")


def cmd_sync(args: argparse.Namespace) -> None:
    """Sync a catalogue game: fetch its real remote file list via rclone."""
    db_path = Path(db.DEFAULT_DB_PATH).expanduser()
    if not db_path.exists():
        print("[sync] no database has been initialised yet", file=sys.stderr)
        sys.exit(1)
    lib._ensure_cloud_path_column(db_path)
    game = lib.get_game(db_path, name=args.name)
    if game is None:
        print(f"[sync] game '{args.name}' not found in catalogue",
              file=sys.stderr)
        sys.exit(1)
    lib._ensure_cloud_path_column(db_path)
    sync_mod.print_game_files(game, remote_name=args.remote, verbose=True)


# ----------------------------------------------------------------------
# AI model subcommands
# ----------------------------------------------------------------------
def _ai_model_row(db_path, name):
    """Return the ai_models row for *name* as a dict, or None."""
    with db.get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT model_id, name, format, size_bytes, quantization, "
            "checksum, local_status FROM ai_models WHERE name = ?",
            (name,),
        ).fetchone()
    return dict(row) if row else None


def cmd_ai_model_add(args) -> None:
    """Register an AI model in the catalogue."""
    db_path = Path(args.db).expanduser()
    db.init_schema(db_path)
    with db.get_connection(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO ai_models (name, format, size_bytes, checksum, "
            "local_status) VALUES (?, ?, ?, ?, 'Not Cached')",
            (args.name, args.format, args.size_bytes, args.checksum),
        )
        conn.commit()
    print(f"[model add] '{args.name}' -> model_id {cur.lastrowid} "
          f"({args.format}, {args.size_bytes} bytes)")


def cmd_ai_model_list(args) -> None:
    """List all AI models registered in the catalogue."""
    db_path = Path(args.db).expanduser()
    db.init_schema(db_path)
    with db.get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT model_id, name, format, size_bytes, quantization, "
            "checksum, local_status FROM ai_models ORDER BY model_id"
        ).fetchall()
    if not rows:
        print("[model list] no AI models registered yet")
        return
    print(f"AI Model Library ({len(rows)} model(s))")
    print("-" * 100)
    print(f"{'id':>4}  {'name':<32} {'format':<12} {'size':>14}  "
          f"{'status':<12} checksum")
    print("-" * 100)
    for r in rows:
        print(f"{r['model_id']:>4}  {r['name']:<32} {r['format']:<12} "
              f"{r['size_bytes']:>14,}  {r['local_status']:<12} "
              f"{r['checksum']}")
    print("-" * 100)


def cmd_ai_model_pin(args) -> None:
    """Pin a registered model into the shared cache."""
    db_path = Path(args.db).expanduser()
    db.init_schema(db_path)
    row = _ai_model_row(db_path, args.name)
    if row is None:
        print(f"[model pin] model '{args.name}' not found in catalogue",
              file=sys.stderr)
        sys.exit(1)
    try:
        posted = storage_mgr.StorageManager(db_path).pin_to_cache(
            row["model_id"], storage_mgr.ASSET_TYPE_AI_MODEL)
    except storage_mgr.StorageError as exc:
        print(f"[model pin] refused ({exc.code}): {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"[model pin] '{args.name}' (model_id {row['model_id']}) -> "
          f"pinned in cache (block {posted}), local_status=Cached")


# ----------------------------------------------------------------------
# CLI wiring
# ----------------------------------------------------------------------
# ----------------------------------------------------------------------
# systemd user service
# ----------------------------------------------------------------------
def cmd_install_service(args: argparse.Namespace) -> None:
    """Install the canonical cloudplayx.service systemd user unit."""
    from src.core import service as svc
    try:
        svc.install(port=getattr(args, "port", 8000) or 8000,
                    start=not getattr(args, "no_start", False),
                    say=lambda m: print(f"[install-service] {m}"))
    except svc.ServiceError as exc:
        print(f"[install-service] ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


def cmd_uninstall_service(args: argparse.Namespace) -> None:
    """Stop, disable and remove the cloudplayx.service unit (data is kept)."""
    from src.core import service as svc
    try:
        svc.uninstall(say=lambda m: print(f"[uninstall-service] {m}"))
    except svc.ServiceError as exc:
        print(f"[uninstall-service] ERROR: {exc}", file=sys.stderr)
        sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cloudplay",
        description="CloudPlay X Linux: lightweight remote-cache CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="initialise the SQLite database schema")
    p_init.add_argument(
        "--db", default=str(db.DEFAULT_DB_PATH),
        help="path of the SQLite database (default: $CLOUDPLAY_DB or cloudplay.db)",
    )
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser("status", help="report cache size and budget")
    p_status.add_argument(
        "--db", default=str(db.DEFAULT_DB_PATH),
        help="path of the SQLite database (default: $CLOUDPLAY_DB or cloudplay.db)",
    )
    p_status.set_defaults(func=cmd_status)

    p_mount = sub.add_parser("mount", help="mount a remote with rclone (background)")
    p_mount.add_argument("remote", help="rclone remote name, e.g. remote:path")
    p_mount.add_argument("mountpoint", help="local directory to mount into")
    p_mount.add_argument(
        "--flags", nargs="*", default=[],
        help="extra rclone mount flags, e.g. --no-checksum",
    )
    p_mount.set_defaults(func=cmd_mount)

    # Game library subcommands
    p_game = sub.add_parser("game", help="manage the game catalogue")
    g_game = p_game.add_subparsers(dest="game_cmd", required=True)
    p_ga = g_game.add_parser("add", help="add a game to the catalogue")
    p_ga.add_argument("name", help="friendly game name")
    p_ga.add_argument("cloud_path", help="location of the game data on the remote")
    p_ga.set_defaults(func=cmd_game_add)
    p_gl = g_game.add_parser("list", help="list all games in the catalogue")
    p_gl.set_defaults(func=cmd_game_list)

    p_sync = sub.add_parser(
        "sync", help="sync a catalogue game with its remote file list"
    )
    p_sync.add_argument("name", help="game name from the catalogue")
    p_sync.add_argument(
        "--remote", default="gdrive_main",
        help="rclone remote to list (default: gdrive_main)",
    )
    p_sync.set_defaults(func=cmd_sync)

    # AI (models) subcommands
    p_model = sub.add_parser(
        "model", help="manage AI models in the shared cache"
    )
    g_model = p_model.add_subparsers(dest="model_cmd", required=True)
    p_ma = g_model.add_parser("add", help="register an AI model")
    p_ma.add_argument("name", help="model name, e.g. phi-3.gguf")
    p_ma.add_argument("format", help="format: GGUF, Safetensors, ONNX, ...")
    p_ma.add_argument("size_bytes", type=int, help="model size in bytes")
    p_ma.add_argument("checksum", help="SHA-256 of the artefact")
    p_ma.add_argument(
        "--db", default=str(db.DEFAULT_DB_PATH),
        help="SQLite database (default: $CLOUDPLAY_DB or cloudplay.db)",
    )
    p_ma.set_defaults(func=cmd_ai_model_add)

    p_ml = g_model.add_parser("list", help="list registered AI models")
    p_ml.add_argument(
        "--db", default=str(db.DEFAULT_DB_PATH),
        help="SQLite database (default: $CLOUDPLAY_DB or cloudplay.db)",
    )
    p_ml.set_defaults(func=cmd_ai_model_list)

    p_mp = g_model.add_parser("pin", help="pin a model into the shared cache")
    p_mp.add_argument("name", help="model name to pin")
    p_mp.add_argument(
        "--db", default=str(db.DEFAULT_DB_PATH),
        help="SQLite database (default: $CLOUDPLAY_DB or cloudplay.db)",
    )
    p_mp.set_defaults(func=cmd_ai_model_pin)

    p_dash = sub.add_parser(
        "dashboard", help="start the local web dashboard (localhost:8080)"
    )
    p_dash.set_defaults(func=cmd_dashboard)

    p_api = sub.add_parser(
        "serve-api", help="start the JSON REST API for the 10-page UI"
    )
    p_api.add_argument(
        "--host", default="127.0.0.1",
        help="bind address (default: 127.0.0.1)",
    )
    p_api.add_argument(
        "--port", type=int, default=8000,
        help="TCP port (default: 8000)",
    )
    p_api.add_argument(
        "--db", default=None,
        help="SQLite database path (default: $CLOUDPLAY_DB or cloudplay.db)",
    )
    p_api.add_argument(
        "--register", action="store_true",
        help="record this process so the desktop app attaches to it "
             "(used by cloudplayx.service)",
    )
    p_api.set_defaults(func=cmd_serve_api)

    # systemd user service
    p_svc = sub.add_parser(
        "install-service",
        help="install the JSON REST API as a systemd user service",
    )
    p_svc.add_argument("--port", type=int, default=8000,
                       help="loopback port for the service (default 8000)")
    p_svc.add_argument("--no-start", action="store_true",
                       help="install and enable but do not start now")
    p_svc.set_defaults(func=cmd_install_service)

    p_unsign = sub.add_parser(
        "uninstall-service",
        help="stop and disable the JSON REST API systemd user service",
    )
    p_unsign.set_defaults(func=cmd_uninstall_service)

    p_diag = sub.add_parser(
        "diagnose",
        help="diagnostic report: rclone, database, and API port status",
    )
    p_diag.set_defaults(func=cmd_diagnose)

    p_version = sub.add_parser(
        "version",
        help="print the version",
    )
    p_version.set_defaults(func=cmd_version)

    return parser


def cmd_serve_api(args: argparse.Namespace) -> None:
    """Run the JSON REST API server (default: http://127.0.0.1:8000).

    With ``--register`` the process records itself (owner "service") so the
    desktop launcher can attach to it instead of starting a second server
    on the same database.  SIGTERM/SIGINT stop it cleanly.
    """
    from pathlib import Path as _P
    from src.api import server as api_server
    from src.core import appdirs, instance

    db_path = args.db or os.environ.get("CLOUDPLAY_DB") or api_server.DEFAULT_DB
    appdirs.ensure_private_dir(_P(db_path).resolve().parent, fix_existing=False)
    cache = os.environ.get("CLOUDPLAY_CACHE")
    if cache:
        appdirs.ensure_private_dir(cache, fix_existing=False)
    iid = instance.new_instance_id()
    server, storage = api_server.make_server(
        db_path=db_path, host=args.host, port=args.port,
        instance_id=iid, owner="service" if args.register else "cli")
    appdirs.harden_db_files(storage.db_path)
    print(f"CloudPlay X Linux REST API listening at "
          f"http://{args.host}:{server.server_address[1]}/", flush=True)
    instance.run_registered(server, "service", iid,
                            db_id=instance.db_id(storage.db_path),
                            register=args.register)


def cmd_diagnose(args: argparse.Namespace) -> None:
    """Diagnostic report: rclone availability, database presence, and API port."""
    print("CloudPlay X Linux diagnostics")
    print("-" * 40)

    # 1. rclone installed?
    if rclone_mod.is_rclone_installed():
        print("[diagnose] rclone     ... installed")
    else:
        print("[diagnose] rclone     ... NOT installed")

    # 2. Database exists?
    db_path = Path(
        os.environ.get("CLOUDPLAY_DB", str(db.DEFAULT_DB_PATH))
    ).expanduser()
    if db_path.exists():
        print(f"[diagnose] database   ... {db_path} (exists)")
    else:
        print(f"[diagnose] database   ... {db_path} (missing)")

    # 3. API port 8000 active?
    try:
        with socket.create_connection(("127.0.0.1", 8000), timeout=1):
            api_ok = True
    except OSError:
        api_ok = False
    if api_ok:
        print("[diagnose] API port 8000 ... active")
    else:
        print("[diagnose] API port 8000 ... not listening")

    print("-" * 40)
    print("[diagnose] dashboard  ... Open http://127.0.0.1:8000 in your browser")


def cmd_version(args: argparse.Namespace) -> None:
    """Print the version."""
    from src.version import VERSION
    print(f"CloudPlayX Linux v{VERSION}")


def cmd_dashboard(args: argparse.Namespace) -> None:
    """Run the local web dashboard (default: http://localhost:8080)."""
    from src.ui.dashboard import main

    main()


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
