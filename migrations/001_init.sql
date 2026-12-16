-- Practice Desk schema. Applied once at startup by app/migrate.py.
-- Every tenant-owned row carries firm_id (and client_id where it belongs to a
-- workspace) so that every query can filter on both, on the server.

CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pgcrypto;  -- gen_random_uuid()

-- ---------------------------------------------------------------- tenancy

CREATE TABLE firms (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name            text NOT NULL,
    -- When this firm last had a job claimed. The worker serves the firm that
    -- has waited longest first, so one busy firm cannot starve the others.
    last_served_at  timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email           text NOT NULL UNIQUE,
    password_hash   text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE clients (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id         uuid NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    name            text NOT NULL,
    -- Bumped every time a document in this workspace becomes Ready.
    -- Part of every search-cache key, so cached evidence goes stale at once.
    index_version   integer NOT NULL DEFAULT 0,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (firm_id, name)
);
CREATE INDEX clients_firm_idx ON clients (firm_id);

CREATE TABLE memberships (
    user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    firm_id     uuid NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    role        text NOT NULL CHECK (role IN ('owner', 'admin', 'accountant', 'client_user')),
    -- Only client users are tied to one workspace; everyone else is NULL here.
    client_id   uuid REFERENCES clients(id) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, firm_id),
    CHECK ((role = 'client_user') = (client_id IS NOT NULL))
);

-- Which accountants may work on which client workspace.
CREATE TABLE assignments (
    firm_id     uuid NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    client_id   uuid NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (client_id, user_id)
);

-- Server-side sessions: the cookie holds only a random token, so a session
-- can be revoked by deleting its row.
CREATE TABLE sessions (
    token_hash  text PRIMARY KEY,           -- sha256 of the cookie token
    user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at  timestamptz NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- -------------------------------------------------------------- documents

CREATE TABLE documents (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    firm_id         uuid NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    client_id       uuid NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    filename        text NOT NULL,
    mime_type       text NOT NULL CHECK (mime_type IN ('application/pdf', 'image/png', 'image/jpeg')),
    size_bytes      integer NOT NULL,
    sha256          text NOT NULL,
    page_count      integer,
    status          text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'processing', 'ready', 'failed')),
    failed_stage    text CHECK (failed_stage IN ('extraction', 'indexing')),
    error_message   text,
    uploaded_by     uuid REFERENCES users(id) ON DELETE SET NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    ready_at        timestamptz,
    -- Deduplication: the same bytes in the same workspace are one document.
    -- The filename is deliberately not part of this key.
    UNIQUE (client_id, sha256)
);
CREATE INDEX documents_scope_idx ON documents (firm_id, client_id, status);

-- File bytes live in Postgres, not on local disk: the Render free instance
-- has an ephemeral filesystem, so anything on disk is lost on restart.
CREATE TABLE document_blobs (
    document_id uuid PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    data        bytea NOT NULL
);

-- ------------------------------------------------------------------- jobs

-- One processing job per document. It moves through two stages,
-- extraction then indexing; attempts are counted per stage.
CREATE TABLE jobs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id     uuid NOT NULL UNIQUE REFERENCES documents(id) ON DELETE CASCADE,
    firm_id         uuid NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    client_id       uuid NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    stage           text NOT NULL DEFAULT 'extraction' CHECK (stage IN ('extraction', 'indexing')),
    status          text NOT NULL DEFAULT 'queued'
                    CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
    attempts        integer NOT NULL DEFAULT 0,
    max_attempts    integer NOT NULL DEFAULT 3,
    next_run_at     timestamptz NOT NULL DEFAULT now(),
    -- Lease: a running job whose lease expired (worker crashed or the
    -- instance restarted) can be claimed again.
    locked_until    timestamptz,
    last_error      text,
    -- Demo switch: make the first indexing attempt fail with a transient error.
    simulate_transient_failure boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz
);
CREATE INDEX jobs_claim_idx ON jobs (status, next_run_at);
CREATE INDEX jobs_firm_running_idx ON jobs (firm_id, status);

-- ------------------------------------------------------------- extraction

CREATE TABLE pages (
    document_id     uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no         integer NOT NULL CHECK (page_no >= 1),   -- 1-based
    width           real NOT NULL,                            -- PDF points
    height          real NOT NULL,
    source          text NOT NULL CHECK (source IN ('text', 'ocr', 'mixed')),
    rotation        integer NOT NULL DEFAULT 0,               -- degrees applied before OCR
    transcription   text NOT NULL,                            -- reading order
    blocks          jsonb NOT NULL DEFAULT '[]',              -- [{text, bbox, kind, confidence}]
    PRIMARY KEY (document_id, page_no)
);

-- Structured output: invoice fields, tables, warnings, review flags.
-- Every item inside carries page + bbox (or a text anchor).
CREATE TABLE extractions (
    document_id     uuid PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    data            jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now()
);

-- --------------------------------------------------------------- indexing

CREATE TABLE chunks (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id     uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    firm_id         uuid NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    client_id       uuid NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    page_no         integer NOT NULL,
    ord             integer NOT NULL,          -- position within the page
    section         text,                      -- parent heading, if any
    text            text NOT NULL,
    bbox            real[],                    -- [x0, y0, x1, y1] in PDF points
    tsv             tsvector GENERATED ALWAYS AS
                    (to_tsvector('english', coalesce(section, '') || ' ' || text)) STORED,
    embedding       vector(384),
    -- Idempotent retries: re-running indexing upserts the same keys.
    UNIQUE (document_id, page_no, ord)
);
CREATE INDEX chunks_scope_idx ON chunks (firm_id, client_id);
CREATE INDEX chunks_tsv_idx ON chunks USING gin (tsv);

-- ------------------------------------------------------------------- chat

CREATE TABLE chat_sessions (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    firm_id     uuid NOT NULL REFERENCES firms(id) ON DELETE CASCADE,
    client_id   uuid NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE chat_messages (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id  uuid NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role        text NOT NULL CHECK (role IN ('user', 'assistant')),
    content     jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------- metrics

CREATE TABLE stage_timings (
    id          bigserial PRIMARY KEY,
    job_id      uuid NOT NULL,
    firm_id     uuid NOT NULL,
    stage       text NOT NULL,
    outcome     text NOT NULL,       -- succeeded | retry | failed
    duration_ms integer NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE query_timings (
    id          bigserial PRIMARY KEY,
    firm_id     uuid NOT NULL,
    cache       text NOT NULL,       -- hit | miss
    duration_ms integer NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
