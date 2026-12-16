# Data model

Schema: [`migrations/`](../migrations) (applied once each, in order, at startup).

```mermaid
erDiagram
    FIRMS ||--o{ MEMBERSHIPS : has
    USERS ||--o{ MEMBERSHIPS : has
    FIRMS ||--o{ CLIENTS : owns
    CLIENTS ||--o{ ASSIGNMENTS : "assigned to"
    USERS ||--o{ ASSIGNMENTS : "works on"
    CLIENTS ||--o| MEMBERSHIPS : "client_user is tied to"
    USERS ||--o{ SESSIONS : "logged in as"
    CLIENTS ||--o{ DOCUMENTS : contains
    DOCUMENTS ||--|| DOCUMENT_BLOBS : "bytes"
    DOCUMENTS ||--|| JOBS : "processed by"
    DOCUMENTS ||--o{ PAGES : has
    DOCUMENTS ||--o| EXTRACTIONS : has
    DOCUMENTS ||--o{ CHUNKS : "indexed as"
    CLIENTS ||--o{ CHAT_SESSIONS : "scoped to"
    USERS ||--o{ CHAT_SESSIONS : owns
    CHAT_SESSIONS ||--o{ CHAT_MESSAGES : contains

    FIRMS { uuid id PK; text name; timestamptz last_served_at }
    USERS { uuid id PK; text email UK; text password_hash }
    MEMBERSHIPS { uuid user_id PK; uuid firm_id PK; text role; uuid client_id "only for client_user" }
    CLIENTS { uuid id PK; uuid firm_id FK; text name; int index_version }
    ASSIGNMENTS { uuid firm_id; uuid client_id PK; uuid user_id PK }
    SESSIONS { text token_hash PK; uuid user_id; timestamptz expires_at }
    DOCUMENTS { uuid id PK; uuid firm_id; uuid client_id; text filename; text mime_type; text sha256; text status; text failed_stage; int page_count }
    DOCUMENT_BLOBS { uuid document_id PK; bytea data }
    JOBS { uuid id PK; uuid document_id UK; uuid firm_id; uuid client_id; text stage; text status; int attempts; int max_attempts; timestamptz next_run_at; timestamptz locked_until; text last_error; bool simulate_transient_failure }
    PAGES { uuid document_id PK; int page_no PK; real width; real height; text source; real rotation; text transcription; jsonb blocks }
    EXTRACTIONS { uuid document_id PK; jsonb data }
    CHUNKS { uuid id PK; uuid document_id; uuid firm_id; uuid client_id; int page_no; int ord; text kind; text section; text text; real_array bbox; tsvector tsv; vector_384 embedding; text dedupe_key }
    CHAT_SESSIONS { uuid id PK; uuid user_id; uuid firm_id; uuid client_id }
    CHAT_MESSAGES { uuid id PK; uuid session_id; bigserial seq; text role; jsonb content }
```

Also: `stage_timings` (job, firm, stage, outcome, duration) and
`query_timings` (firm, cache status, duration) for metrics;
`schema_migrations` for migrations.

## Notes per table

| Table | Key rules |
|---|---|
| `memberships` | primary key `(user_id, firm_id)`: one role per user per firm. `CHECK ((role = 'client_user') = (client_id IS NOT NULL))`: only client users are tied to a workspace |
| `clients` | `UNIQUE (firm_id, name)`. `index_version` is bumped in the same transaction that makes a document Ready |
| `sessions` | stores `sha256(token)`, never the cookie value |
| `documents` | **`UNIQUE (client_id, sha256)`** — the deduplication rule. The filename is not part of it, so a renamed copy is a duplicate and a different file with the same name is a new document. Status `queued → processing → ready / failed`; `failed_stage` records where it failed |
| `document_blobs` | original bytes (Render's disk is ephemeral) |
| `jobs` | one per document; `stage` + `status` + `attempts` drive the state machine (see [jobs.md](jobs.md)); `locked_until` is the lease |
| `pages` | 1-based `page_no`; `width`/`height` define the page coordinate system of every bbox on that page; `rotation` = degrees applied before OCR (quarter turn + deskew) |
| `extractions` | the structured output (see the export contract in [api.md](api.md)) |
| `chunks` | `UNIQUE (document_id, page_no, ord)`. `tsv` is a generated column (section + text). `embedding` is 384-d (bge-small). Carries `firm_id` and `client_id` so search filters without a join on the hot path |

## Indexes

- `documents (firm_id, client_id, status)` — listing and Ready filter
- `jobs (status, next_run_at)` and `jobs (firm_id, status)` — claiming and per-firm caps
- `chunks (firm_id, client_id)` — scope filter, then exact vector scan inside the workspace
- `chunks USING gin (tsv)` — full-text search
