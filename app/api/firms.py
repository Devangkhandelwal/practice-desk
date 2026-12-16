"""Firm administration: client workspaces, members (invites), assignments."""

import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.access import accessible_clients, authorize_firm
from app.db import connection
from app.security import current_user, hash_password

router = APIRouter(prefix="/api/firms/{firm_id}", tags=["firms"])


class ClientBody(BaseModel):
    name: str


class MemberBody(BaseModel):
    email: str
    role: str                      # admin | accountant | client_user
    client_id: UUID | None = None  # required for client_user


class AssignmentBody(BaseModel):
    user_id: UUID


@router.get("/clients")
def list_clients(firm_id: UUID, user=Depends(current_user)):
    with connection() as conn:
        authorize_firm(conn, user["id"], firm_id)
        clients = accessible_clients(conn, user["id"], firm_id)
    return [{"client_id": str(c["id"]), "name": c["name"]} for c in clients]


@router.post("/clients", status_code=201)
def create_client(firm_id: UUID, body: ClientBody, user=Depends(current_user)):
    name = body.name.strip()
    if not name:
        raise HTTPException(400, "Client name is required")
    with connection() as conn:
        authorize_firm(conn, user["id"], firm_id, manage=True)
        row = conn.execute(
            """
            INSERT INTO clients (firm_id, name) VALUES (%s, %s)
            ON CONFLICT (firm_id, name) DO NOTHING RETURNING id
            """,
            (firm_id, name),
        ).fetchone()
        if row is None:
            raise HTTPException(409, "A client with this name already exists in your firm")
    return {"client_id": str(row["id"]), "name": name}


@router.get("/members")
def list_members(firm_id: UUID, user=Depends(current_user)):
    with connection() as conn:
        authorize_firm(conn, user["id"], firm_id, manage=True)
        rows = conn.execute(
            """
            SELECT u.id, u.email, m.role, m.client_id
            FROM memberships m JOIN users u ON u.id = m.user_id
            WHERE m.firm_id = %s ORDER BY u.email
            """,
            (firm_id,),
        ).fetchall()
    return [{"user_id": str(r["id"]), "email": r["email"], "role": r["role"],
             "client_id": str(r["client_id"]) if r["client_id"] else None} for r in rows]


@router.post("/members", status_code=201)
def add_member(firm_id: UUID, body: MemberBody, user=Depends(current_user)):
    """Invite a person into this firm.

    No email is sent in this prototype: if the person has no account yet, one
    is created with a one-time password that is returned ONCE in this response
    for the admin to pass on. Existing accounts are just added to the firm.
    """
    email = body.email.strip().lower()
    if body.role not in ("admin", "accountant", "client_user"):
        raise HTTPException(400, "Role must be admin, accountant or client_user")
    if body.role == "client_user" and body.client_id is None:
        raise HTTPException(400, "A client user must be tied to one client workspace")
    if body.role != "client_user" and body.client_id is not None:
        raise HTTPException(400, "Only client users are tied to a workspace")

    with connection() as conn:
        access = authorize_firm(conn, user["id"], firm_id, manage=True)
        if body.role == "admin" and access.role != "owner":
            raise HTTPException(403, "Only the owner can add admins")
        if body.client_id is not None:
            client = conn.execute(
                "SELECT 1 FROM clients WHERE id = %s AND firm_id = %s", (body.client_id, firm_id)
            ).fetchone()
            if client is None:
                raise HTTPException(404, "Not found")

        temporary_password = None
        existing = conn.execute("SELECT id FROM users WHERE email = %s", (email,)).fetchone()
        if existing is None:
            temporary_password = secrets.token_urlsafe(12)
            existing = conn.execute(
                "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id",
                (email, hash_password(temporary_password)),
            ).fetchone()
        inserted = conn.execute(
            """
            INSERT INTO memberships (user_id, firm_id, role, client_id) VALUES (%s, %s, %s, %s)
            ON CONFLICT (user_id, firm_id) DO NOTHING RETURNING user_id
            """,
            (existing["id"], firm_id, body.role, body.client_id),
        ).fetchone()
        if inserted is None:
            raise HTTPException(409, "This person is already a member of your firm")

    result = {"user_id": str(existing["id"]), "email": email, "role": body.role}
    if temporary_password:
        result["temporary_password"] = temporary_password
    return result


@router.post("/clients/{client_id}/assignments", status_code=201)
def assign_accountant(firm_id: UUID, client_id: UUID, body: AssignmentBody,
                      user=Depends(current_user)):
    with connection() as conn:
        authorize_firm(conn, user["id"], firm_id, manage=True)
        client = conn.execute(
            "SELECT 1 FROM clients WHERE id = %s AND firm_id = %s", (client_id, firm_id)
        ).fetchone()
        member = conn.execute(
            "SELECT role FROM memberships WHERE user_id = %s AND firm_id = %s",
            (body.user_id, firm_id),
        ).fetchone()
        # A user from another firm looks exactly like a missing user.
        if client is None or member is None:
            raise HTTPException(404, "Not found")
        if member["role"] != "accountant":
            raise HTTPException(400, "Only accountants are assigned; owners and admins see all clients")
        conn.execute(
            """
            INSERT INTO assignments (firm_id, client_id, user_id) VALUES (%s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (firm_id, client_id, body.user_id),
        )
    return {"ok": True}


@router.delete("/clients/{client_id}/assignments/{user_id}")
def unassign_accountant(firm_id: UUID, client_id: UUID, user_id: UUID, user=Depends(current_user)):
    with connection() as conn:
        authorize_firm(conn, user["id"], firm_id, manage=True)
        conn.execute(
            "DELETE FROM assignments WHERE firm_id = %s AND client_id = %s AND user_id = %s",
            (firm_id, client_id, user_id),
        )
    return {"ok": True}
