# API contracts

All routes return JSON unless noted. Authentication is a session cookie
(`pd_session`, HttpOnly, SameSite=Lax) set by login or signup. Every route
under `/api/firms/{firm_id}/clients/{client_id}/…` first calls
`authorize_client(user, firm_id, client_id, action)`.

Error format (FastAPI): `{"detail": "message"}`.

| Code | Meaning here |
|---|---|
| 400 | invalid input |
| 401 | not logged in / session expired |
| 403 | member of this firm, but not allowed (unassigned accountant, client user outside own workspace, non-admin managing the firm) |
| 404 | not found **or** belongs to another firm / workspace (existence is not revealed) |
| 409 | conflict (duplicate name, already member, only failed documents can be retried, 50-PDF limit) |
| 413 / 415 | file too large / unsupported type (reported per file inside an upload response) |

## Auth

| Method & path | Body | Response |
|---|---|---|
| `POST /api/auth/signup` | `{"email", "password" (8+), "firm_name"}` | `201 {"user_id", "firm_id"}` — always creates a **new** firm owned by the user |
| `POST /api/auth/login` | `{"email", "password"}` | `200 {"user_id"}` + cookie; `401` same message for wrong email or password |
| `POST /api/auth/logout` | – | `{"ok": true}`; session row deleted |
| `GET /api/auth/me` | – | `{"user_id", "email", "firms": [{"firm_id", "firm_name", "role", "clients": [{"client_id", "name"}]}]}` — only clients this user may open |

## Firm administration (owner/admin unless noted)

| Method & path | Body | Response |
|---|---|---|
| `GET /api/firms/{f}/clients` | – | clients visible to the caller (any member) |
| `POST /api/firms/{f}/clients` | `{"name"}` | `201 {"client_id", "name"}` |
| `GET /api/firms/{f}/members` | – | `[{"user_id", "email", "role", "client_id"}]` |
| `POST /api/firms/{f}/members` | `{"email", "role": "admin"\|"accountant"\|"client_user", "client_id"?}` | `201 {"user_id", "email", "role", "temporary_password"?}` — one-time password only when a new account was created; only the owner adds admins |
| `POST /api/firms/{f}/clients/{c}/assignments` | `{"user_id"}` | `201 {"ok": true}` — accountants only |
| `DELETE /api/firms/{f}/clients/{c}/assignments/{user_id}` | – | `{"ok": true}` |

## Documents (`/api/firms/{f}/clients/{c}/documents`)

| Method & path | Action | Notes |
|---|---|---|
| `POST …/documents` (multipart: `files` x N, `simulate_transient_failure`) | upload | `202 {"results": [{"filename", "accepted": true, "document_id", "status": "queued", "duplicate": false}, {"filename", "accepted": false, "error", "http_status"}]}` — one entry per file; returns at once |
| `GET …/documents` | view | list, newest first (see document object below) |
| `GET …/documents/{d}` | view | one document object |
| `POST …/documents/{d}/retry` | retry | re-queues a **failed** document at its failed stage; `409` otherwise |
| `GET …/documents/{d}/export` | export | full extraction JSON (below) |
| `GET …/documents/{d}/pages/{n}?highlight={chunk_id}&bbox=x0,y0,x1,y1` | view | `image/png` of page `n` (1-based) with the box(es) drawn |

Document object:

```json
{
  "document_id": "uuid", "filename": "01_steel_tax_invoice.pdf", "mime_type": "application/pdf",
  "size_bytes": 49995, "sha256": "…", "page_count": 2,
  "status": "queued | processing | ready | failed",
  "failed_stage": "extraction | indexing | null", "error": "PermanentError: Could not open PDF: …",
  "created_at": "…", "ready_at": "…",
  "job": {"stage": "extraction | indexing", "status": "queued | running | succeeded | failed",
          "attempts": 1, "max_attempts": 3, "next_run_at": "…", "last_error": null}
}
```

Export (`schema_version: 1`):

```json
{
  "schema_version": 1,
  "document": { "...document object..." },
  "pages": [{"page_no": 1, "width": 595.0, "height": 842.0, "source": "text | ocr | mixed",
             "rotation": 0.83, "transcription": "…reading order…",
             "blocks": [{"kind": "table | columns | text", "bbox": [x0,y0,x1,y1], "text": "…",
                         "lines": [{"text", "bbox", "cells": [{"text", "bbox", "confidence"}]}]}]}],
  "extraction": {
    "document_type": "invoice | credit_note | debit_note | registration_certificate | agreement | register | notice | other",
    "invoice": {
      "invoice_number": SOURCED, "date": SOURCED (ISO), "currency": SOURCED, "vendor": SOURCED, "total": SOURCED,
      "line_items": [{"description", "quantity", "unit", "unit_price", "amount", "cells": {"header": "value"},
                      "document_id", "page", "bbox", "anchor", "source", "confidence"}]
    },
    "parties": [{"role": "seller | bill_to | ship_to | manufacturer | gst_registrant",
                 "name": SOURCED, "gstin": SOURCED + {"format_valid": bool} | null}],
    "references": [SOURCED + {"label": "original invoice"}],
    "tables": [{"page", "bbox", "columns": [...], "column_roles": {...},
                "rows": [{"cells": {...}, "page", "bbox", "anchor", "document_id"}]}],
    "summary_lines": [SOURCED + {"kind": "total | subtotal | page_subtotal | charge", "label"}],
    "warnings": [{"type": "total_mismatch | subtotal_mismatch | page_subtotal_mismatch | row_arithmetic_mismatch",
                  "message", "document_id", "page", "bbox", "anchor",
                  "details": {"printed", "computed", "difference"}}],
    "review_flags": [{"type": "low_confidence_text | illegible_region | gstin_unverified | vision_reading | gstin_read_by_vision | page_not_read",
                      "reason", "document_id", "page", "bbox", "ocr_text", "ocr_confidence",
                      "vision_text", "vision_error", "needs_review": true}]
  }
}
```

`SOURCED` = `{"value", "document_id", "page" (1-based), "bbox": [x0,y0,x1,y1], "anchor": "exact source text", "source": "text | ocr | vision"}`. A value that is not printed is `null`, never `0`.

## Search and chat

`POST /api/firms/{f}/clients/{c}/search` (action `view`)

```json
// request
{"query": "temperature-controlled shipment remedy deadline", "document_id": null, "limit": 8}
// response
{"query": "…", "results": [{"chunk_id", "document_id", "filename", "page", "kind", "section", "text", "bbox",
  "scores": {"final", "similarity", "coverage", "rrf", "vector_rank", "keyword_rank"},
  "citation_url": "/api/firms/…/documents/…/pages/13?highlight=<chunk_id>"}]}
```

`POST /api/firms/{f}/clients/{c}/chat` (action `chat`)

```json
// request
{"question": "What is the claim deadline for a delayed temperature-controlled shipment?",
 "session_id": null, "document_id": null, "no_cache": false}
// response
{
  "session_id": "uuid",                       // bound to user + firm + client
  "question": "…", "found": true,
  "answer": "… within 14 calendar days … [E1] … overrides … Section 01 [E1, E7]",
  "mode": "llm | extractive | evidence_gate",
  "citations": [{"id": "E1", "chunk_id", "document_id", "filename", "page", "section", "kind",
                 "passage", "bbox", "relation": null | "overridden_by" | "referenced_by" | "original_of" | "amends",
                 "citation_url"}],
  "conflicts": [{"passages": ["E1", "E7"], "explanation": "…"}],
  "evidence_considered": 7,
  "cache": {"status": "hit | miss | bypass", "key": "first 12 hex chars", "index_version": 3,
            "age_seconds": 12.5, "answer_reused": true},
  "llm_error": "only present when the model failed and the extractive answer was used"
}
```

Not found: `{"found": false, "answer": "Not found in the indexed documents.", "citations": [], "mode": "evidence_gate" | "llm"}`.

`GET /api/firms/{f}/clients/{c}/chat/sessions/{session_id}` -> `[{"role": "user" | "assistant", "content", "created_at"}]`; `404` if the session belongs to another user, firm or client.

## Operations

| Route | Response |
|---|---|
| `GET /healthz` | `{"ok": true, "version": "<git commit>"}` (no auth) |
| `GET /api/metrics` (any logged-in user) | aggregate queue, stage latency, query latency, cache metrics — see HLD section 6 |
| `GET /login`, `GET /app`, `/static/*` | the web UI |
