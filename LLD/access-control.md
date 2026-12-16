# Access checks

One module decides access: [`app/access.py`](../app/access.py).

```
authorize_firm(conn, user_id, firm_id, manage=False)        -> Access | HTTPException
authorize_client(conn, user_id, firm_id, client_id, action) -> Access | HTTPException
accessible_clients(conn, user_id, firm_id)                  -> list for the UI
```

## Rules for `authorize_client`

Evaluated in this order:

| # | Condition | Result |
|---|---|---|
| 1 | user has no membership in `firm_id` | **404** (do not reveal the firm) |
| 2 | `client_id` does not belong to `firm_id` | **404** (also blocks "my firm id + someone else's client id") |
| 3 | role is `owner` or `admin` | allowed, every action |
| 4 | role is `accountant` and an `assignments` row exists for (firm, client, user) | allowed |
| 4b | role is `accountant` without assignment | **403** |
| 5 | role is `client_user` and `memberships.client_id == client_id` and action in {view, upload, chat} | allowed |
| 5b | client user, other workspace or other action (export, retry) | **403** |
| 6 | anything else | **403** (deny by default) |

Actions: `view`, `upload`, `chat`, `export`, `retry`.

Firm management (`authorize_firm(..., manage=True)`): owner or admin, else 403;
only the owner may add admins.

## Where it is enforced

Every route under `/api/firms/{firm_id}/…` calls one of the two functions
**before** any other query, then passes `firm_id` and `client_id` into every
SQL statement:

| Data | Route(s) | Extra server-side filter |
|---|---|---|
| files, status | `documents` list/get/upload/retry | `WHERE firm_id = %s AND client_id = %s` |
| extracted data | `export` | joins `documents` with both ids |
| citation links | `pages/{n}` | document **and** chunk must match firm, client, document and page |
| search | `search` | chunks and documents filtered by both ids and `status = 'ready'` |
| chat history | `chat`, `chat/sessions/{id}` | session must match user, firm and client |
| cache | chat | key includes firm and client ids |

The worker does not take user input; it reads documents by `(id, firm_id, client_id)` from the job row.

## Signup and invitations

- `POST /api/auth/signup` always creates a **new** firm and an `owner`
  membership. There is no way to join an existing firm by signing up, even
  with the same firm name.
- Joining happens only through `POST /api/firms/{f}/members` by an owner or
  admin of that firm.

## Tests

- `tests/test_access.py`: rules table above (parametrised), cross-firm id
  mixing, signup with an existing firm's name, invite + assign, pages served.
- `tests/test_answer.py::test_citation_links_are_denied_outside_the_workspace`
- `tests/test_answer.py::test_chat_session_cannot_be_reused_in_another_client`
- `tests/test_search.py::test_results_only_come_from_ready_documents_in_this_workspace`
- Evaluation check 14 (`scripts/run_eval.py`).
