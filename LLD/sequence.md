# Upload-to-search sequence

```mermaid
sequenceDiagram
    autonumber
    actor A as Accountant (browser)
    participant API as API (FastAPI)
    participant ACL as access.authorize_client
    participant DB as Postgres
    participant W as Worker thread
    participant OCR as Tesseract / vision
    participant EMB as Embeddings (local)
    participant LLM as Answer model

    A->>API: POST /firms/{f}/clients/{c}/documents (files)
    API->>ACL: user, f, c, "upload"
    ACL->>DB: membership, client belongs to firm, assignment
    ACL-->>API: allowed (or 403 / 404)
    loop each file
        API->>API: magic bytes, size, pages, pixels, 50-PDF cap
        API->>DB: sha256 exists in (c)? -> duplicate: return existing id
        API->>DB: INSERT documents + document_blobs + jobs (one transaction)
    end
    API-->>A: 202 [{document_id, status: queued, duplicate}]

    loop poll every 4 s
        A->>API: GET …/documents
        API-->>A: statuses (queued / processing / ready / failed + stage)
    end

    W->>DB: claim (SKIP LOCKED, per-firm cap, fair order) -> running, lease
    activate W
    Note over W,DB: heartbeat extends the lease every 30 s
    W->>DB: read bytes (by id + firm + client)
    alt text-layer page
        W->>W: PyMuPDF words
    else scanned page or image
        W->>OCR: orientation, OCR, deskew
        OCR-->>W: words + confidence
        opt low-confidence region and vision budget left
            W->>OCR: cropped region (vision model)
            OCR-->>W: exact text or "illegible" (else needs_review)
        end
    end
    W->>W: layout, tables, fields, parties, totals checks
    W->>DB: replace pages + extraction, advance to indexing (one transaction, fenced)
    deactivate W

    W->>DB: claim indexing (finish-before-start ordering)
    activate W
    W->>W: chunks (clauses, rows, parties, warnings, flags)
    W->>EMB: embed chunks
    W->>DB: replace chunks + document ready + index_version + 1 (one transaction, fenced)
    deactivate W

    A->>API: POST …/chat {question, scope}
    API->>ACL: user, f, c, "chat"
    API->>DB: index_version for (f, c)
    alt cache hit (same f, c, question, scope, index_version, models)
        API->>API: reuse evidence (and answer)
    else miss
        API->>EMB: embed question
        API->>DB: hybrid search WHERE firm = f AND client = c AND status = ready
        API->>DB: follow references (sections, original invoice / credit note), party chunks
    end
    alt not enough evidence
        API-->>A: "Not found in the indexed documents."
    else
        API->>LLM: selected passages only, wrapped as data
        LLM-->>API: JSON answer + passage ids (validated) — or extractive fallback
        API->>DB: store chat messages, query timing
        API-->>A: answer, citations, conflicts, cache hit/miss
    end
    A->>API: GET …/documents/{d}/pages/{n}?highlight={chunk}
    API->>ACL: user, f, c, "view"
    API-->>A: PNG of the original page with the box highlighted
```
