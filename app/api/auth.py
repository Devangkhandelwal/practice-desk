"""Signup, login, logout, and "who am I"."""

import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from app.access import accessible_clients
from app.config import settings
from app.db import connection
from app.security import (SESSION_COOKIE, create_session, current_user, delete_session,
                          hash_password, verify_password)

router = APIRouter(prefix="/api/auth", tags=["auth"])

EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class SignupBody(BaseModel):
    email: str
    password: str
    firm_name: str


class LoginBody(BaseModel):
    email: str
    password: str


def _set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, token,
        max_age=settings.session_days * 86400,
        httponly=True,              # not readable from JavaScript
        samesite="lax",             # not sent on cross-site POSTs (CSRF)
        secure=settings.cookie_secure,
    )


@router.post("/signup", status_code=201)
def signup(body: SignupBody, response: Response):
    """Create a user AND a brand-new firm owned by that user.

    Signup never joins an existing firm: joining happens only when a firm's
    owner/admin adds the member (see /api/firms/{firm_id}/members).
    """
    email = body.email.strip().lower()
    firm_name = body.firm_name.strip()
    if not EMAIL_PATTERN.match(email):
        raise HTTPException(400, "Enter a valid email address")
    if len(body.password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters")
    if not firm_name:
        raise HTTPException(400, "Firm name is required")

    with connection() as conn:
        taken = conn.execute("SELECT 1 FROM users WHERE email = %s", (email,)).fetchone()
        if taken:
            raise HTTPException(409, "An account with this email already exists")
        user = conn.execute(
            "INSERT INTO users (email, password_hash) VALUES (%s, %s) RETURNING id",
            (email, hash_password(body.password)),
        ).fetchone()
        firm = conn.execute(
            "INSERT INTO firms (name) VALUES (%s) RETURNING id", (firm_name,)
        ).fetchone()
        conn.execute(
            "INSERT INTO memberships (user_id, firm_id, role) VALUES (%s, %s, 'owner')",
            (user["id"], firm["id"]),
        )
        token = create_session(conn, user["id"])
    _set_cookie(response, token)
    return {"user_id": str(user["id"]), "firm_id": str(firm["id"])}


@router.post("/login")
def login(body: LoginBody, response: Response):
    email = body.email.strip().lower()
    with connection() as conn:
        user = conn.execute(
            "SELECT id, password_hash FROM users WHERE email = %s", (email,)
        ).fetchone()
        # Same message whether the email or the password is wrong.
        if user is None or not verify_password(body.password, user["password_hash"]):
            raise HTTPException(401, "Wrong email or password")
        token = create_session(conn, user["id"])
    _set_cookie(response, token)
    return {"user_id": str(user["id"])}


@router.post("/logout")
def logout(request: Request, response: Response):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        with connection() as conn:
            delete_session(conn, token)
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@router.get("/me")
def me(user=Depends(current_user)):
    """The user, their firms, and the clients they can open in each firm."""
    with connection() as conn:
        memberships = conn.execute(
            """
            SELECT m.firm_id, f.name AS firm_name, m.role, m.client_id
            FROM memberships m JOIN firms f ON f.id = m.firm_id
            WHERE m.user_id = %s ORDER BY f.name
            """,
            (user["id"],),
        ).fetchall()
        firms = []
        for membership in memberships:
            clients = accessible_clients(conn, user["id"], membership["firm_id"])
            firms.append({
                "firm_id": str(membership["firm_id"]),
                "firm_name": membership["firm_name"],
                "role": membership["role"],
                "clients": [{"client_id": str(c["id"]), "name": c["name"]} for c in clients],
            })
    return {"user_id": str(user["id"]), "email": user["email"], "firms": firms}
