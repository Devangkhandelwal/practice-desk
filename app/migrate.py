"""Apply SQL files in migrations/ in name order, each exactly once."""

from pathlib import Path

import psycopg

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def run_migrations(database_url: str) -> list[str]:
    applied_now = []
    # A separate autocommit connection, so CREATE EXTENSION is not stuck
    # inside a pool transaction.
    with psycopg.connect(database_url, autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        # Only one process may migrate at a time.
        conn.execute("SELECT pg_advisory_lock(42001)")
        try:
            rows = conn.execute("SELECT name FROM schema_migrations").fetchall()
            already = {row[0] for row in rows}
            for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if path.name in already:
                    continue
                with conn.transaction():
                    conn.execute(path.read_text(encoding="utf-8"))
                    conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
                applied_now.append(path.name)
        finally:
            conn.execute("SELECT pg_advisory_unlock(42001)")
    return applied_now
