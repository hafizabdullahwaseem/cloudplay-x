"""Quick smoke test for the CloudPlay X Linux database schema.

Verifies that all required tables (Gaming + AI + Shared Cache) are created
without errors.
"""

import sys
import os
import tempfile

# Add the project root (src/ is a peer of tests/)
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from src.db import database as db  # noqa: E402

# Use a temp db so we do not touch any real data
tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
tmp_path = tmp.name
tmp.close()

try:
    db.init_schema(tmp_path)
    print(f"OK: schema initialised at {tmp_path}")

    with db.get_connection(tmp_path) as conn:
        tables = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = [t["name"] for t in tables]
        print(f"Tables present: {names}")

        expected = [
            # Gaming (existing)
            "access_log", "cache_blocks", "games", "prediction_events",
            # Cloud storage
            "cloud_accounts", "virtual_drives",
            # AI
            "ai_agents", "ai_models", "skills",
            # Shared cache
            "cache_blocks", "cache_policies", "cache_locations",
            # Migration bookkeeping
            "schema_migrations",
        ]
        for t in expected:
            assert t in names, f"missing table: {t}"
        print("OK: all expected tables present")

        # Quick sanity: column count on each table
        for t in expected:
            cols = conn.execute(f"PRAGMA table_info({t})").fetchall()
            print(f"  {t}: {len(cols)} columns")
            assert len(cols) > 0, f"no columns in {t}"

        # AI model required fields present
        cols = {c["name"] for c in conn.execute("PRAGMA table_info(ai_models)").fetchall()}
        for required in ("format", "size_bytes", "quantization", "checksum", "local_status"):
            assert required in cols, f"ai_models missing column {required}"
        print("OK: ai_models carries format/size/quantization/checksum/local_status")

        # local_status candidate values
        row = conn.execute(
            "SELECT local_status FROM ai_models LIMIT 1"
        ).fetchone()
        print(f"  default local_status = {row['local_status']!r}" if row else "  (no rows yet)")

    # ---------- Integration spot-checks ----------
    with db.get_connection(tmp_path) as conn:
        # game row
        conn.execute(
            "INSERT INTO games (name, executable, size_bytes, cloud_path) "
            "VALUES ('Test Game', '/bin/bash', 1024, 'gdrive_main:/Games/Test')"
        )
        conn.execute(
            "INSERT INTO ai_models (name, format, size_bytes, local_status) "
            "VALUES ('test-llm', 'GGUF', 2147483648, 'Not Cached')"
        )
        conn.execute(
            "INSERT INTO cloud_accounts (name, provider, remote_path, is_default) "
            "VALUES ('Main cloud', 'generic', 'gdrive_main:/', 1)"
        )
        conn.commit()

        assert conn.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM ai_models").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM cloud_accounts").fetchone()[0] == 1
        assert conn.execute(
            "SELECT local_status FROM ai_models WHERE name='test-llm'"
        ).fetchone()["local_status"] == "Not Cached"
        print("OK: seed rows + checks passed")

    print("\nALL TESTS PASSED")
except Exception as e:
    print(f"FAILED: {type(e).__name__}: {e}")
    import traceback
    traceback.print_exc()
    sys.exit(1)
finally:
    # Clean up temp db
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(tmp_path + suffix)
        except OSError:
            pass
