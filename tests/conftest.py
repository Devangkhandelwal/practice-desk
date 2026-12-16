"""Test setup.

Tests run against a real Postgres with pgvector (docker compose up -d db),
never against the deployed Neon database. The schema is rebuilt once per
test session and every table is emptied before each test.

The worker thread is NOT started in tests: tests call run_until_empty() to
process jobs deterministically, one step at a time.
"""

import os

# Must be set before any app module is imported (settings are read once).
# The default below is a DISPOSABLE, LOCAL-ONLY test database: the pgvector
# container from docker-compose.yml on localhost:5433. "desk:desk" is not a
# real credential and does not open anything outside your machine. The tests
# drop and recreate its schema, so never point TEST_DATABASE_URL at Neon.
os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://desk:desk@localhost:5433/desk"
)
os.environ["RUN_WORKER"] = "false"
os.environ["RETRY_BASE_SECONDS"] = "0"
os.environ["LLM_ENABLED"] = "false"
os.environ["VISION_ENABLED"] = "false"
if os.name == "nt" and "TESSERACT_CMD" not in os.environ:
    os.environ["TESSERACT_CMD"] = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

from pathlib import Path  # noqa: E402

import psycopg  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import connection, init_pool  # noqa: E402
from app.migrate import run_migrations  # noqa: E402

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "UBI_SDE_Dense_Demo_Fixtures"
PASSWORD = "test-password-123"


@pytest.fixture(scope="session", autouse=True)
def database():
    url = os.environ["DATABASE_URL"]
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    run_migrations(url)
    init_pool(url)
    yield


@pytest.fixture(autouse=True)
def clean_tables():
    # A TestClient's shutdown closes the pool (app lifespan); reopen it.
    from app import db
    if db._pool is None:
        init_pool(os.environ["DATABASE_URL"])
    with connection() as conn:
        tables = conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
            "AND tablename <> 'schema_migrations'"
        ).fetchall()
        names = ", ".join(row["tablename"] for row in tables)
        conn.execute(f"TRUNCATE {names} CASCADE")
    yield


@pytest.fixture
def app():
    # Import inside the fixture so the env vars above are already in place.
    from app.main import app as fastapi_app
    return fastapi_app


@pytest.fixture
def make_client(app):
    """Each call returns a separate TestClient = a separate browser session."""
    clients = []

    def _make():
        client = TestClient(app)
        client.__enter__()   # runs the lifespan (migrations are no-ops by now)
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def seeded():
    """The demo seed (accounts only). Returns ids by name."""
    from scripts.seed import seed
    return seed(PASSWORD, with_fixtures=False)


def login(client, email):
    response = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client


def fixture_bytes(relative: str) -> bytes:
    return (FIXTURES / relative).read_bytes()
