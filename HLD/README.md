# Practice Desk — High-Level Design

Practice Desk is a multi-tenant service for accounting practices. Firms upload
client paperwork (PDF, PNG, JPEG). A background pipeline extracts it, indexes
it, and accountants ask questions that are answered only from that client's
evidence, with page-level citations.

This document covers the deployed prototype and how it would grow to
thousands of accountants. Low-level contracts are in [`../LLD`](../LLD).

---

## 1. System diagram

```mermaid
flowchart LR
    subgraph Browser["Browser (one session = one user)"]
        UI["Static UI<br/>(firm + client selector)"]
    end

    subgraph Service["Practice Desk service (one Docker image on Render)"]
        API["FastAPI API<br/>authorize(user, firm, client, action)<br/>on EVERY request"]
        Cache["Evidence / answer cache<br/>key: firm + client + question + scope<br/>+ index_version + model versions"]
        subgraph Worker["Background worker (thread today; own service at scale)"]
            Claim["Claim job<br/>FOR UPDATE SKIP LOCKED<br/>per-firm cap, lease + heartbeat"]
            Extract["Extraction<br/>PyMuPDF text layer / Tesseract OCR<br/>(+ optional vision re-read)"]
            Index["Indexing<br/>clause / row chunks<br/>local embeddings (bge-small)"]
        end
        Answer["Answering<br/>hybrid search -> follow references<br/>-> evidence gate -> answer"]
    end

    subgraph PG["PostgreSQL (Neon) — every row carries firm_id (+ client_id)"]
        direction TB
        subgraph FirmA["Firm A rows"]
            CA1["Client workspace A1<br/>documents, blobs, pages,<br/>extractions, chunks, chats"]
            CA2["Client workspace A2"]
        end
        subgraph FirmB["Firm B rows"]
            CB1["Client workspace B1"]
        end
        Jobs["jobs (queue)"]
    end

    Gemini["Gemini API (optional)<br/>vision re-read of low-confidence crops,<br/>answer wording from selected passages"]

    UI -- "HTTPS + session cookie" --> API
    API -- "upload: bytes + job (202, document_id)" --> PG
    API --> Answer
    Answer --> Cache
    Answer -- "SQL scoped to firm_id AND client_id AND status = ready" --> PG
    Answer -. "only the selected passages" .-> Gemini
    Claim --> Jobs
    Claim --> Extract --> Index --> PG
    Extract -. "cropped low-confidence regions only" .-> Gemini
```

**Boundaries.** A firm is a tenant. A client workspace lives inside one firm.
Every table that holds tenant data carries `firm_id`, and workspace data also
carries `client_id`. Every API route first calls the single access check
(`app/access.py`) and then filters its SQL by both ids. Search, cache keys,
chat sessions, exports and citation links are all bound to the pair. A user of
another firm gets `404` (we do not reveal that the workspace exists); an
unassigned member of the same firm gets `403`.

---

## 2. Request flows

| Flow | Path | Latency today (live, Render free) |
|---|---|---|
| Upload | validate (type by magic bytes, size, page and pixel limits, 50-PDF cap) -> SHA-256 dedup in the workspace -> store bytes + job in one transaction -> `202` with `document_id` | < 1 s |
| Processing | worker claims job -> **extraction** (text layer or OCR) -> **indexing** (chunks + embeddings) -> document `Ready` and `index_version + 1` in one transaction | text PDF p50 4 s; scans up to ~5.5 min (p95 330 s) on 0.1 CPU |
| Question | access check -> cache lookup -> hybrid search (full-text + vector) -> follow cross-references -> evidence gate -> Gemini (or extractive) -> citations | 2–3.5 s uncached; cached repeats skip search and the model |
| Evidence | citation URL -> page rendered from stored bytes with the same rotation/deskew as OCR -> box highlighted | ~1 s |

---

## 3. Assumptions for production scale

| Quantity | Assumption | Reasoning |
|---|---|---|
| Firms | 1,000 | small and mid-size practices |
| Accountants (active) | 3,000 (avg 3 per firm) | "thousands of accountants" |
| Client workspaces | 40,000 (~13 per accountant) | |
| Document inflow, normal day | 15,000 docs/day, ~3 pages each = 45,000 pages | ~5 docs per accountant per day |
| Document inflow, filing week peak | 4x: 60,000 docs/day = 180,000 pages/day | GST filing deadlines cluster |
| Share of pages needing OCR | 30% | scans and phone photos |
| Peak OCR load | 180,000 x 0.3 = 54,000 OCR pages/day; 20% in the peak hour = ~11,000 pages/hour = ~3 pages/second | |
| Questions | 3,000 users x 40/day = 120,000/day; peak hour 20% = 24,000/h = ~7 QPS, bursts to ~20 QPS | |
| Retention | 7 years (tax record keeping) | storage grows, compute does not |

---

## 4. Capacity plan

Measured unit costs (local, 1 vCPU unless noted):

| Work | Cost | Source |
|---|---|---|
| Text-layer page (PyMuPDF + layout + fields) | ~10 ms | 24-page agreement extracted in 0.2 s |
| OCR page at 200 DPI (Tesseract, one pass) | ~2 s per vCPU | spike: 1.6–3.3 s per page |
| Vision re-read of one region (Gemini flash-lite) | ~3 s, sometimes 503 | spike; bounded by a 60 s/document budget |
| Embeddings (bge-small, ONNX, 1 thread) | ~45 chunks/s | 288 chunks in 6.5 s |
| Query embedding + hybrid SQL | ~50–150 ms | |
| Answer model call | 2–5 s, dominant | live |

Derived sizing at the filing-week peak:

| Component | Load | Sizing |
|---|---|---|
| OCR workers | 3 pages/s x 2 s = 6 vCPU busy; x2 headroom | **12 vCPU** pool, autoscaled on queue depth and oldest-job age |
| Text extraction + indexing workers | 180k pages/day x ~10 chunks = 1.8M chunks/day ≈ 21 chunks/s | **2–4 vCPU** |
| API | ~20 QPS of light SQL; model calls are I/O-bound (async) | 2–3 small instances behind a load balancer |
| Answer model | ~7 QPS peak minus cache hits (~30% expected on repeats) | paid tier or a self-hosted model; per-firm rate limit |
| Postgres | chunks: 1.8M/day; ~1.5 KB text + 1.5 KB vector each = ~5 GB/day at peak, ~1 TB/year | one primary + read replica for search; partition `chunks` by firm hash |
| Object storage | 60k docs/day x ~300 KB = 18 GB/day peak | S3 / R2 |

The free prototype runs everything on **0.1 CPU and 512 MB** with one worker
thread; that is why a scanned page takes minutes there. The design does not
change with size — only the number of worker processes does.

---

## 5. What scales separately

```mermaid
flowchart LR
    LB["Load balancer"] --> API1["API x N<br/>(stateless)"]
    API1 --> PGW[("Postgres primary")]
    API1 --> PGR[("Read replica<br/>search")]
    API1 --> Redis[("Redis<br/>cache + rate limits")]
    API1 --> Obj[("Object storage<br/>original files")]
    PGW --> Q["jobs table"]
    Q --> OCR["OCR workers<br/>(CPU-heavy, autoscale on backlog)"]
    Q --> IDX["Index workers<br/>(embeddings)"]
    OCR --> Vision["Vision model<br/>(per-firm budget)"]
    API1 --> LLM["Answer model<br/>(per-firm rate limit)"]
```

1. **API** — stateless; scale on request rate. The only per-process state
   today is the evidence cache, which moves to Redis with the same key.
2. **OCR workers** — the expensive part. Separate deployment, scaled on queue
   depth and the age of the oldest waiting job. The queue already supports
   many concurrent workers (`SKIP LOCKED`, leases, fencing).
3. **Index workers** — embeddings are cheap per chunk but bursty; split from
   OCR so a wave of scans does not delay indexing of text PDFs.
4. **Postgres** — writes stay on the primary; search reads go to a replica.
   At 1 TB+ the `chunks` table is partitioned by firm hash so every query
   (always filtered by firm) touches one partition. Original files move from
   `bytea` to object storage (Neon free storage is why they are in Postgres
   today).
5. **Model access** — through one gateway with per-firm rate limits and
   budgets, so one firm's burst cannot exhaust a shared quota.

---

## 6. Detecting a growing backlog or slower queries

`GET /api/metrics` exposes the signals (aggregate only, no tenant names):

| Signal | Meaning | Alert when |
|---|---|---|
| `queue.depth` | jobs queued + running | grows for 15 min while workers are at capacity -> scale OCR workers |
| `queue.oldest_waiting_job_seconds` | time-to-Ready risk | > 10 min (SLO: 95% of documents Ready within 10 min) |
| `queue.waiting_for_retry` | jobs in backoff | spike = a dependency failing (OCR engine, vision, DB) |
| `queue.firms_with_waiting_work` | fairness | one firm's share of waiting work > 50% while others wait |
| `stage_latency_ms_24h` p50/p95 per stage | per-page cost drift | p95 up 2x week over week |
| `query_latency_ms_24h` p50/p95 by cache status | slow queries | uncached p95 > 5 s |
| `cache.hit_ratio_24h` | reuse | drop after a deploy = key change or eviction pressure |
| answer `mode` counts (llm / extractive / evidence_gate) | model health | extractive share > 10% = model down or slow |

Every job claim logs the worker's version (`/healthz` also reports it), which
is how a stale worker was spotted during a live deploy (see section 10).

---

## 7. Bounding OCR so one firm cannot starve others

Already implemented:

- **Per-firm concurrency cap** (`FIRM_CONCURRENCY_CAP`): the claim query skips
  any firm that already has that many running jobs.
- **Least-recently-served ordering**: among eligible jobs, the firm that has
  waited longest is served first (`firms.last_served_at`), so a firm with 500
  queued scans gets one slot in turn, not all of them.
- **Finish before starting**: within a firm, indexing (finishing a document)
  goes before new extractions, so documents become searchable sooner.
- **Per-document limits**: 60 pages, 20 MB, 40 megapixels per image, 50 PDFs
  per workspace, 20 files per upload.
- **Vision budget**: at most 4 regions per page and 60 s of vision time per
  document; beyond that, regions are flagged for review instead of waiting.

At scale, add **per-firm page quotas per hour** (token bucket) and weighted
fair queuing by plan, plus a separate small-document lane so a 1-page invoice
is not stuck behind a 60-page scan.

---

## 8. When OCR or a model is slow or down

| Dependency | Failure | Behaviour |
|---|---|---|
| Tesseract | crash / timeout | transient error -> retry with backoff (3 attempts) -> `Failed` at `extraction`; other jobs continue |
| Worker process | killed (deploy, OOM, restart) | lease (2 min) stops being renewed by the heartbeat; another worker reclaims the job; the dead worker's late writes are rejected by fencing (`attempts` must match) |
| Vision model | slow, 429, 5xx, timeout | 15 s timeout, 2 retries; then the region keeps its OCR text and is flagged `needs_review`. The document still becomes Ready. Never a guess. |
| Answer model | slow, down, invalid output | 20 s timeout, 1 retry; then an **extractive answer** with the same citations. Answers without valid citations are rejected. |
| Embedding model | local, no network | n/a |
| Postgres | down | API returns errors; jobs wait; nothing is lost because all state is in Postgres |
| Corrupt or unsupported file | parse error | rejected at upload (type/size) or `Failed` at `extraction` with the reason; no retries for permanent errors |

---

## 9. Storage, indexing and cost trade-offs

| Decision | Chosen for the prototype | Trade-off / at scale |
|---|---|---|
| Original files | `bytea` in Postgres | Survives Render's ephemeral disk with no extra service; at scale, object storage (cheaper, CDN-able) with the key in Postgres |
| Queue | Postgres `jobs` table | One system to run and back up; transactional with outputs. At very high throughput, a broker (SQS) with the table kept as the source of truth |
| Vector search | pgvector, exact scan **inside one workspace** | A workspace has at most a few thousand chunks, so exact search is fast and has perfect recall with the tenant filter applied first. A global HNSW index would need post-filtering and can miss results for small tenants; use per-partition indexes if a workspace grows large |
| Keyword search | Postgres full-text (`tsvector`) | No separate search engine; good enough for clause-level chunks |
| Reranking | similarity + query-word coverage + RRF | A cross-encoder would rank better but costs ~90 MB RAM; affordable on bigger workers |
| Embeddings | local bge-small (384 dims) | Free, private, no rate limits; weaker than large API models |
| OCR | Tesseract + optional vision on low-confidence crops only | Cheap; vision only where Tesseract is unsure (cost and privacy: crops, not documents) |
| Answer model | Gemini flash-lite over 6–15 short passages | ~1.5k tokens per question; cached repeats cost nothing |
| Cache | in-process TTL + LRU | Lost on restart (safe: derived data). Redis at scale |

Rough monthly cost at the assumed scale (order of magnitude): workers
12–16 vCPU (~$400), API + Redis (~$150), Postgres 1–2 TB with replica
(~$800), object storage (~$50), answer model at ~3M questions/month with
~30% cache hits (~$300–$1,500 depending on model). OCR on CPUs, not a GPU,
keeps the largest line predictable.

---

## 10. Lessons from the live deployment

- **Old and new instances overlap during a deploy.** Render keeps the old
  instance serving until the new one is healthy; because the worker runs
  inside the web process, the old worker claimed a job during that window and
  processed it with old code. Mitigation in place: version in `/healthz` and
  in every claim log line, fencing on every write, idempotent outputs (a
  reprocess fixes the result). At scale: separate worker deployment that
  drains (stops claiming, finishes, exits) before the new version starts,
  and a `pipeline_version` on each job.
- **Slow CPU changes the shape of the queue.** With 0.1 CPU, a 2-page scan took
  ~9 minutes and, with naive ordering, every document was extracted before any
  became searchable. Fixed by finishing-before-starting ordering and by doing
  orientation checks on a half-size image (one full OCR pass per straight page).
- **Fixed long leases waste time after a crash.** A 10-minute lease meant a job
  interrupted by a redeploy sat idle for 10 minutes. Replaced by a 2-minute
  lease renewed every 30 s by a heartbeat.

---

## 11. What survives a restart

Everything that matters is in Postgres: users, firms, memberships, documents
and their bytes, jobs (with attempts, leases and next run time), pages,
extractions, chunks and embeddings, chat history and metrics. After a
restart, the worker reclaims any job whose lease expired and continues; jobs
in backoff resume at their `next_run_at`. Only the in-process cache is lost,
which is safe. On Render's free tier the service sleeps after 15 minutes
without traffic; queued work resumes when the next request wakes it.
