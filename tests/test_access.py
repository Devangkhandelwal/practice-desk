"""Tenancy and access control.

Covers the brief's required checks: a client link is denied to an unassigned
member of the same firm (403) and to a member of another firm (404), signup
never joins an existing firm, and client users are confined to one workspace.
"""

import pytest
from fastapi import HTTPException

from app.access import authorize_client, authorize_firm
from app.db import connection
from tests.conftest import fixture_bytes, login

FIRM_A = "Ledgerline Associates"
FIRM_B = "Northpeak Tax Partners"


def _user_id(email):
    with connection() as conn:
        return conn.execute("SELECT id FROM users WHERE email = %s", (email,)).fetchone()["id"]


def _ids(seeded, firm, client):
    return seeded[firm]["firm_id"], seeded[firm]["clients"][client]


# ------------------------------------------------- the central check, directly


@pytest.mark.parametrize("email, client, action, expected", [
    ("owner@ledgerline.demo", "Juniper Transit", "view", None),         # owner: all clients
    ("asha@ledgerline.demo", "Juniper Transit", "chat", None),          # assigned
    ("asha@ledgerline.demo", "Meridian Venue Works", "view", 403),      # same firm, not assigned
    ("meera@ledgerline.demo", "Juniper Transit", "view", 403),          # unassigned member
    ("owner@northpeak.demo", "Juniper Transit", "view", 404),           # other firm
    ("juniper.client@ledgerline.demo", "Juniper Transit", "upload", None),
    ("juniper.client@ledgerline.demo", "Juniper Transit", "export", 403),  # not a client action
    ("juniper.client@ledgerline.demo", "Cedar Fulfilment", "view", 403),
])
def test_authorize_client_rules(seeded, email, client, action, expected):
    firm_id, client_id = _ids(seeded, FIRM_A, client)
    with connection() as conn:
        if expected is None:
            access = authorize_client(conn, _user_id(email), firm_id, client_id, action)
            assert access.client_id == str(client_id)
        else:
            with pytest.raises(HTTPException) as raised:
                authorize_client(conn, _user_id(email), firm_id, client_id, action)
            assert raised.value.status_code == expected


def test_mixing_firm_and_client_ids_is_not_found(seeded):
    """Firm B's owner passes their own firm id with Firm A's client id."""
    firm_b_id = seeded[FIRM_B]["firm_id"]
    _, juniper_id = _ids(seeded, FIRM_A, "Juniper Transit")
    with connection() as conn:
        with pytest.raises(HTTPException) as raised:
            authorize_client(conn, _user_id("owner@northpeak.demo"), firm_b_id, juniper_id, "view")
    assert raised.value.status_code == 404


def test_only_managers_manage_the_firm(seeded):
    firm_id = seeded[FIRM_A]["firm_id"]
    with connection() as conn:
        authorize_firm(conn, _user_id("owner@ledgerline.demo"), firm_id, manage=True)
        with pytest.raises(HTTPException) as raised:
            authorize_firm(conn, _user_id("asha@ledgerline.demo"), firm_id, manage=True)
    assert raised.value.status_code == 403


# ----------------------------------------------------- through the HTTP API


def test_client_link_denied_to_unassigned_member_and_other_firm(seeded, make_client):
    firm_id, client_id = _ids(seeded, FIRM_A, "Juniper Transit")
    link = f"/api/firms/{firm_id}/clients/{client_id}/documents"

    assigned = login(make_client(), "asha@ledgerline.demo")
    unassigned = login(make_client(), "meera@ledgerline.demo")
    other_firm = login(make_client(), "owner@northpeak.demo")
    anonymous = make_client()

    assert assigned.get(link).status_code == 200
    assert unassigned.get(link).status_code == 403
    assert other_firm.get(link).status_code == 404
    assert anonymous.get(link).status_code == 401


def test_document_ids_do_not_cross_workspaces(seeded, make_client):
    """A real document id from Juniper, requested through Meridian's URL."""
    firm_id, juniper_id = _ids(seeded, FIRM_A, "Juniper Transit")
    _, meridian_id = _ids(seeded, FIRM_A, "Meridian Venue Works")
    owner = login(make_client(), "owner@ledgerline.demo")
    upload = owner.post(
        f"/api/firms/{firm_id}/clients/{juniper_id}/documents",
        files=[("files", ("a.pdf", fixture_bytes("04_OCR_And_Recovery/01_text_invoice.pdf"),
                          "application/pdf"))],
    )
    document_id = upload.json()["results"][0]["document_id"]

    ok = owner.get(f"/api/firms/{firm_id}/clients/{juniper_id}/documents/{document_id}")
    crossed = owner.get(f"/api/firms/{firm_id}/clients/{meridian_id}/documents/{document_id}")
    assert ok.status_code == 200
    assert crossed.status_code == 404


def test_signup_creates_a_new_firm_and_never_joins_one(seeded, make_client):
    client = make_client()
    response = client.post("/api/auth/signup", json={
        "email": "solo@example.com", "password": "long-enough-pw",
        "firm_name": FIRM_A,   # same NAME as an existing firm
    })
    assert response.status_code == 201
    new_firm_id = response.json()["firm_id"]
    assert new_firm_id != seeded[FIRM_A]["firm_id"]

    me = client.get("/api/auth/me").json()
    assert [f["firm_id"] for f in me["firms"]] == [new_firm_id]
    assert me["firms"][0]["role"] == "owner"
    assert me["firms"][0]["clients"] == []

    firm_id, client_id = _ids(seeded, FIRM_A, "Juniper Transit")
    assert client.get(f"/api/firms/{firm_id}/clients/{client_id}/documents").status_code == 404


def test_owner_invites_and_assigns_an_accountant(seeded, make_client):
    firm_id, client_id = _ids(seeded, FIRM_A, "Meridian Venue Works")
    owner = login(make_client(), "owner@ledgerline.demo")

    invited = owner.post(f"/api/firms/{firm_id}/members",
                         json={"email": "new.hire@ledgerline.demo", "role": "accountant"})
    assert invited.status_code == 201
    temporary_password = invited.json()["temporary_password"]

    new_hire = make_client()
    assert new_hire.post("/api/auth/login", json={
        "email": "new.hire@ledgerline.demo", "password": temporary_password}).status_code == 200
    link = f"/api/firms/{firm_id}/clients/{client_id}/documents"
    assert new_hire.get(link).status_code == 403

    assigned = owner.post(f"/api/firms/{firm_id}/clients/{client_id}/assignments",
                          json={"user_id": invited.json()["user_id"]})
    assert assigned.status_code == 201
    assert new_hire.get(link).status_code == 200

    # An accountant cannot invite people.
    asha = login(make_client(), "asha@ledgerline.demo")
    assert asha.post(f"/api/firms/{firm_id}/members",
                     json={"email": "x@y.demo", "role": "accountant"}).status_code == 403


def test_pages_are_served_and_app_requires_a_session(make_client):
    anonymous = make_client()
    assert anonymous.get("/login").status_code == 200
    response = anonymous.get("/app", follow_redirects=False)
    assert response.status_code in (302, 307) and response.headers["location"] == "/login"
    assert anonymous.get("/static/app.js").status_code == 200
