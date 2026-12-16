"""Database access: one small connection pool and a helper to borrow from it.

We use plain SQL through psycopg 3 instead of an ORM so that every tenant
filter (firm_id, client_id) is visible in the query text.
"""

from contextlib import contextmanager

from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import settings

_pool: ConnectionPool | None = None


def _configure(conn) -> None:
    register_vector(conn)


def init_pool(database_url: str | None = None) -> ConnectionPool:
    """Open the pool. Called once at startup (and by tests with a test DB)."""
    global _pool
    if _pool is not None:
        _pool.close()
    _pool = ConnectionPool(
        conninfo=database_url or settings.database_url,
        min_size=1,
        max_size=5,          # small: Neon free tier and 512 MB of RAM
        kwargs={"row_factory": dict_row, "autocommit": False},
        configure=_configure,
        open=True,
    )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def connection():
    """Borrow a connection. Commits on success, rolls back on error."""
    if _pool is None:
        raise RuntimeError("Database pool is not initialised")
    with _pool.connection() as conn:
        yield conn
