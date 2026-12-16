# Jobs: state machine, retries, deduplication

Code: [`app/worker/queue.py`](../app/worker/queue.py) (SQL),
[`app/worker/runner.py`](../app/worker/runner.py) (loop, heartbeat),
[`app/pipeline/stages.py`](../app/pipeline/stages.py) (stage work),
[`app/uploads.py`](../app/uploads.py) (dedup).

## States

One job per document, two stages: `extraction`, then `indexing`.

```mermaid
stateDiagram-v2
    [*] --> queued: upload accepted (document = queued)
    queued --> running: claim (attempts + 1, lease set; document = processing)
    running --> queued: stage ok, next stage (attempts = 0)
    running --> succeeded: indexing ok (document = ready, index_version + 1)
    running --> queued: transient error, attempts < max (next_run_at = now + backoff)
    running --> failed: permanent error, or attempts = max (document = failed, failed_stage = stage)
    running --> running: lease expired, reclaimed by another worker (attempts + 1)
    failed --> queued: manual retry (attempts = 0, same stage)
    succeeded --> [*]
```

Document status shown to users: `queued` (never started), `processing`
(started, including waiting for a retry), `ready`, `failed` + `failed_stage`.

## Claiming

```sql
SELECT j.id FROM jobs j JOIN firms f ON f.id = j.firm_id
WHERE ((j.status = 'queued' AND j.next_run_at <= now())
    OR (j.status = 'running' AND j.locked_until < now()))          -- expired lease
  AND (SELECT count(*) FROM jobs r WHERE r.firm_id = j.firm_id
         AND r.status = 'running' AND r.locked_until >= now()) < :firm_cap
ORDER BY f.last_served_at NULLS FIRST,                            -- fairness across firms
         CASE WHEN j.stage = 'indexing' THEN 0 ELSE 1 END,          -- finish before starting
         j.next_run_at, j.created_at
LIMIT 1
FOR UPDATE OF j SKIP LOCKED
```

then, in the same transaction: `status = 'running'`, `attempts + 1`,
`locked_until = now() + lease`, `firms.last_served_at = now()`, document
`processing`.

- `SKIP LOCKED`: many workers can claim at once without blocking each other.
- Per-firm cap: with two workers racing, a firm can briefly exceed the cap by
  one (the count is not locked). Acceptable for fairness; a strict cap would
  use a per-firm advisory lock.

## Leases, heartbeat and fencing

- Lease: `JOB_LEASE_SECONDS` = 120. A heartbeat thread extends it every
  `HEARTBEAT_SECONDS` = 30 while the stage runs.
- If the process dies, the heartbeat stops; after at most 120 s the job is
  claimable again.
- **Fencing:** every write after a claim has `WHERE id = … AND status =
  'running' AND attempts = <attempts at claim>`. If another worker reclaimed
  the job, `attempts` changed, the update matches no row, and the stale
  worker's transaction (outputs included) is rolled back.

## Stage work and idempotency

Each stage = `compute` (slow, no transaction) + `save` (one transaction):

| Stage | save does, in one transaction |
|---|---|
| extraction | `DELETE pages WHERE document_id`, insert pages; upsert `extractions`; set `page_count`; advance job |
| indexing | `DELETE chunks WHERE document_id`, insert chunks (unique `(document_id, page_no, ord)`); document `ready`; `clients.index_version + 1`; job `succeeded` |

Because each save replaces the document's rows by key inside the same
transaction as the state change, re-running a stage (after a crash between
compute and save, a lost lease, a manual retry, or `scripts/reprocess.py`)
never duplicates output, and search never sees half of a document: chunks
and `ready` commit together.

## Retries

| Error | Examples | Handling |
|---|---|---|
| `PermanentError` | unreadable PDF, no pages, image without OCR | fail at once, `attempts = 1`, no retry |
| `TransientError` / any other exception | model 503, timeout, simulated demo failure | retry with backoff `RETRY_BASE_SECONDS x 2^(attempt-1)` (5 s, 10 s, …) up to `max_attempts` = 3, then fail |

No infinite loops: attempts are counted per stage and bounded. A failed job
only runs again on an explicit `POST …/retry`.

Demo path: upload with `simulate_transient_failure=true` -> indexing attempt
1 raises `TransientError`, attempt 2 succeeds (evaluation check 12).

## Deduplication

At upload (`register_upload`):

1. `sha256(bytes)`.
2. If `(client_id, sha256)` exists -> return that `document_id` with
   `duplicate: true`. No new document, job, page or chunk.
3. Otherwise insert with `ON CONFLICT (client_id, sha256) DO NOTHING`
   (covers two identical uploads racing) and create the job.

- Same bytes, different filename -> duplicate.
- Same filename, different bytes -> new document.
- Same bytes in another workspace -> separate document there (workspaces never share rows).

## Restart behaviour

All state is in Postgres. After a restart: expired leases are reclaimed,
backoffs resume at `next_run_at`, nothing is lost. On Render the worker is a
thread in the web process, so it sleeps when the service sleeps and resumes
on the next request.
