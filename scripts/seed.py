"""Seed the demo: two independent firms, clients, members and assignments.

Usage:
    python -m scripts.seed                 # accounts only
    python -m scripts.seed --with-fixtures # also upload the demo fixtures

Passwords: taken from the DEMO_PASSWORD environment variable. If it is not
set, a random one is generated and printed once. Demo credentials are never
written to the repository.

Fixture files are uploaded through the same register_upload() function the
API uses, and are processed by the normal worker. Nothing here writes
extraction output directly.
"""

import argparse
import os
import secrets
from pathlib import Path

from app.config import settings
from app.db import connection, init_pool
from app.migrate import run_migrations
from app.security import hash_password
from app.uploads import UploadRejected, register_upload

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "UBI_SDE_Dense_Demo_Fixtures"

# Firm A has three clients and three accountants:
#   asha   -> assigned to Juniper Transit and Cedar Fulfilment
#   ravi   -> assigned to Meridian Venue Works
#   meera  -> member of the firm, assigned to nothing (the "unassigned member")
# Firm B is completely independent.
FIRMS = [
    {
        "name": "Ledgerline Associates",
        "clients": ["Juniper Transit", "Meridian Venue Works", "Cedar Fulfilment"],
        "members": [
            {"email": "owner@ledgerline.demo", "role": "owner"},
            {"email": "asha@ledgerline.demo", "role": "accountant",
             "assigned": ["Juniper Transit", "Cedar Fulfilment"]},
            {"email": "ravi@ledgerline.demo", "role": "accountant",
             "assigned": ["Meridian Venue Works"]},
            {"email": "meera@ledgerline.demo", "role": "accountant", "assigned": []},
            {"email": "juniper.client@ledgerline.demo", "role": "client_user",
             "client": "Juniper Transit"},
        ],
        "fixture_folders": {
            "Juniper Transit": "01_Juniper_Transit",
            "Meridian Venue Works": "02_Meridian_Venue_Works",
            "Cedar Fulfilment": "03_Cedar_Fulfilment",
        },
    },
    {
        "name": "Northpeak Tax Partners",
        "clients": ["OCR and Recovery Lab"],
        "members": [
            {"email": "owner@northpeak.demo", "role": "owner"},
        ],
        "fixture_folders": {"OCR and Recovery Lab": "04_OCR_And_Recovery"},
    },
]


def _get_or_create_user(conn, email: str, password_hash: str):
    row = conn.execute("SELECT id FROM users WHERE email = %s", (email,)).fetchone()
    if row:
        return row["id"]
    return conn.execute(
        "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id",
        (email, password_hash),
    ).fetchone()["id"]


def seed(password: str, with_fixtures: bool) -> dict:
    """Idempotent: running it twice does not duplicate anything."""
    password_hash = hash_password(password)
    summary = {}
    with connection() as conn:
        for firm_spec in FIRMS:
            firm = conn.execute("SELECT id FROM firms WHERE name = %s", (firm_spec["name"],)).fetchone()
            if firm is None:
                firm = conn.execute(
                    "INSERT INTO firms (name) VALUES (%s) RETURNING id", (firm_spec["name"],)
                ).fetchone()
            firm_id = firm["id"]

            client_ids = {}
            for client_name in firm_spec["clients"]:
                conn.execute(
                    "INSERT INTO clients (firm_id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (firm_id, client_name),
                )
                client_ids[client_name] = conn.execute(
                    "SELECT id FROM clients WHERE firm_id = %s AND name = %s", (firm_id, client_name)
                ).fetchone()["id"]

            owner_id = None
            for member in firm_spec["members"]:
                user_id = _get_or_create_user(conn, member["email"], password_hash)
                if member["role"] == "owner":
                    owner_id = user_id
                client_id = client_ids[member["client"]] if member["role"] == "client_user" else None
                conn.execute(
                    """
                    INSERT INTO memberships (user_id, firm_id, role, client_id)
                    VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING
                    """,
                    (user_id, firm_id, member["role"], client_id),
                )
                for client_name in member.get("assigned", []):
                    conn.execute(
                        """
                        INSERT INTO assignments (firm_id, client_id, user_id)
                        VALUES (%s, %s, %s) ON CONFLICT DO NOTHING
                        """,
                        (firm_id, client_ids[client_name], user_id),
                    )

            if with_fixtures:
                for client_name, folder in firm_spec["fixture_folders"].items():
                    for path in sorted((FIXTURES / folder).iterdir()):
                        try:
                            outcome = register_upload(conn, firm_id, client_ids[client_name],
                                                      owner_id, path.name, path.read_bytes())
                            print(f"  {client_name}: {path.name} -> {outcome.status}"
                                  f"{' (duplicate)' if outcome.duplicate else ''}")
                        except UploadRejected as rejection:
                            print(f"  {client_name}: {path.name} REJECTED: {rejection.message}")

            summary[firm_spec["name"]] = {"firm_id": str(firm_id),
                                          "clients": {k: str(v) for k, v in client_ids.items()}}
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-fixtures", action="store_true")
    args = parser.parse_args()

    password = os.environ.get("DEMO_PASSWORD")
    generated = password is None
    if generated:
        password = secrets.token_urlsafe(10)

    run_migrations(settings.database_url)
    init_pool()
    summary = seed(password, args.with_fixtures)
    for firm_name, info in summary.items():
        print(f"{firm_name}: {', '.join(info['clients'])}")
    if generated:
        print(f"Generated demo password (shown once, not stored): {password}")


if __name__ == "__main__":
    main()
