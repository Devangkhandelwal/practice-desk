"""The single access check for everything inside a firm or client workspace.

Every route that touches a firm or a client workspace calls one of the two
functions below before doing anything else, and then passes the returned
firm_id / client_id into its SQL. Nothing else decides access.

Rules
-----
- Not a member of the firm               -> 404 (we do not reveal the firm exists)
- Client does not belong to that firm    -> 404 (same reason; also blocks
                                             mixing one firm's id with
                                             another firm's client id)
- owner / admin                          -> every client in the firm, all actions
- accountant                             -> only clients they are assigned to (else 403)
- client_user                            -> only their own client (else 403), and
                                            only the actions in CLIENT_USER_ACTIONS
- Firm management (create clients, invite, assign) -> owner / admin only (else 403)
"""

from dataclasses import dataclass

from fastapi import HTTPException

# What a user may do inside a client workspace.
WORKSPACE_ACTIONS = {"view", "upload", "chat", "export", "retry"}
CLIENT_USER_ACTIONS = {"view", "upload", "chat"}

MANAGER_ROLES = {"owner", "admin"}


@dataclass(frozen=True)
class Access:
    user_id: str
    firm_id: str
    client_id: str | None
    role: str


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not found")


def _forbidden(reason: str) -> HTTPException:
    return HTTPException(status_code=403, detail=reason)


def _membership(conn, user_id, firm_id):
    return conn.execute(
        "SELECT role, client_id FROM memberships WHERE user_id = %s AND firm_id = %s",
        (user_id, firm_id),
    ).fetchone()


def authorize_firm(conn, user_id, firm_id, manage: bool = False) -> Access:
    """Check membership of a firm. With manage=True, require owner/admin."""
    membership = _membership(conn, user_id, firm_id)
    if membership is None:
        raise _not_found()
    role = membership["role"]
    if manage and role not in MANAGER_ROLES:
        raise _forbidden("Only a firm owner or admin can do this")
    return Access(user_id=str(user_id), firm_id=str(firm_id), client_id=None, role=role)


def authorize_client(conn, user_id, firm_id, client_id, action: str) -> Access:
    """Check that the user may perform `action` in this client workspace."""
    if action not in WORKSPACE_ACTIONS:
        raise ValueError(f"Unknown action: {action}")

    membership = _membership(conn, user_id, firm_id)
    if membership is None:
        raise _not_found()

    client = conn.execute(
        "SELECT id FROM clients WHERE id = %s AND firm_id = %s",
        (client_id, firm_id),
    ).fetchone()
    if client is None:
        raise _not_found()

    role = membership["role"]
    access = Access(user_id=str(user_id), firm_id=str(firm_id), client_id=str(client_id), role=role)

    if role in MANAGER_ROLES:
        return access

    if role == "accountant":
        assigned = conn.execute(
            "SELECT 1 FROM assignments WHERE firm_id = %s AND client_id = %s AND user_id = %s",
            (firm_id, client_id, user_id),
        ).fetchone()
        if assigned is None:
            raise _forbidden("You are not assigned to this client")
        return access

    if role == "client_user":
        if str(membership["client_id"]) != str(client_id):
            raise _forbidden("You can only access your own workspace")
        if action not in CLIENT_USER_ACTIONS:
            raise _forbidden("Client users cannot do this")
        return access

    # Unknown role: deny by default.
    raise _forbidden("No access")


def accessible_clients(conn, user_id, firm_id) -> list[dict]:
    """The client workspaces this user may open in this firm (for the UI)."""
    membership = _membership(conn, user_id, firm_id)
    if membership is None:
        return []
    role = membership["role"]
    if role in MANAGER_ROLES:
        return conn.execute(
            "SELECT id, name FROM clients WHERE firm_id = %s ORDER BY name", (firm_id,)
        ).fetchall()
    if role == "accountant":
        return conn.execute(
            """
            SELECT c.id, c.name FROM clients c
            JOIN assignments a ON a.client_id = c.id AND a.user_id = %s
            WHERE c.firm_id = %s ORDER BY c.name
            """,
            (user_id, firm_id),
        ).fetchall()
    if role == "client_user":
        return conn.execute(
            "SELECT id, name FROM clients WHERE firm_id = %s AND id = %s",
            (firm_id, membership["client_id"]),
        ).fetchall()
    return []
