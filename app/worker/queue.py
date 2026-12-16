"""Postgres-backed job queue.

State machine (one job per document):

    queued --claim--> running --stage ok--> (next stage) queued ... --last stage ok--> succeeded
                         |
                         +--transient error, attempts left--> queued (next_run_at = now + backoff)
                         +--permanent error, or no attempts left--> failed

The document's status mirrors the job:
    job queued (never started) -> document queued
    job running / waiting for retry -> document processing
    job succeeded -> document ready
    job failed -> document failed, with failed_stage = the job's stage

Fencing: every write after a claim includes `attempts = <value at claim>`.
If our lease expired and another worker re-claimed the job, attempts has
changed, the UPDATE matches no row, and our stale result is discarded.
"""

from dataclasses import dataclass

STAGES = ["extraction", "indexing"]


@dataclass
class ClaimedJob:
    job_id: str
    document_id: str
    firm_id: str
    client_id: str
    stage: str
    attempts: int
    max_attempts: int
    simulate_transient_failure: bool


def claim_next_job(conn, firm_concurrency_cap: int, lease_seconds: int) -> ClaimedJob | None:
    """Claim one runnable job, or return None. Runs in its own transaction.

    Fairness: firms are served least-recently-served first, and a firm that
    already has `firm_concurrency_cap` running jobs is skipped, so a firm
    with 500 queued pages cannot hold every worker.
    SKIP LOCKED lets several workers claim concurrently without blocking.
    """
    with conn.transaction():
        row = conn.execute(
            """
            SELECT j.id
            FROM jobs j
            JOIN firms f ON f.id = j.firm_id
            WHERE (
                    (j.status = 'queued' AND j.next_run_at <= now())
                 OR (j.status = 'running' AND j.locked_until < now())   -- expired lease
                  )
              AND (
                    SELECT count(*) FROM jobs r
                    WHERE r.firm_id = j.firm_id
                      AND r.status = 'running'
                      AND r.locked_until >= now()
                  ) < %(cap)s
            -- Fair across firms first; then finish documents already
            -- extracted (indexing) before starting new ones.
            ORDER BY f.last_served_at NULLS FIRST,
                     CASE WHEN j.stage = 'indexing' THEN 0 ELSE 1 END,
                     j.next_run_at, j.created_at
            LIMIT 1
            FOR UPDATE OF j SKIP LOCKED
            """,
            {"cap": firm_concurrency_cap},
        ).fetchone()
        if row is None:
            return None

        job = conn.execute(
            """
            UPDATE jobs
            SET status = 'running',
                attempts = attempts + 1,
                locked_until = now() + make_interval(secs => %s),
                started_at = coalesce(started_at, now())
            WHERE id = %s
            RETURNING id, document_id, firm_id, client_id, stage, attempts, max_attempts,
                      simulate_transient_failure
            """,
            (lease_seconds, row["id"]),
        ).fetchone()
        conn.execute("UPDATE firms SET last_served_at = now() WHERE id = %s", (job["firm_id"],))
        conn.execute(
            "UPDATE documents SET status = 'processing' WHERE id = %s AND status <> 'ready'",
            (job["document_id"],),
        )

    return ClaimedJob(
        job_id=str(job["id"]),
        document_id=str(job["document_id"]),
        firm_id=str(job["firm_id"]),
        client_id=str(job["client_id"]),
        stage=job["stage"],
        attempts=job["attempts"],
        max_attempts=job["max_attempts"],
        simulate_transient_failure=job["simulate_transient_failure"],
    )


def extend_lease(conn, job: ClaimedJob, lease_seconds: int) -> bool:
    """Heartbeat: push the lease forward while the job is still ours.
    Returns False if another worker has taken the job (fencing)."""
    updated = conn.execute(
        """
        UPDATE jobs SET locked_until = now() + make_interval(secs => %s)
        WHERE id = %s AND status = 'running' AND attempts = %s
        """,
        (lease_seconds, job.job_id, job.attempts),
    )
    return updated.rowcount == 1


def advance_stage(conn, job: ClaimedJob) -> bool:
    """Mark the current stage done: queue the next stage, or finish the job.

    Must be called inside the same transaction that wrote the stage output,
    so output and state change commit together. Returns False if we lost the
    lease (the caller must then roll back).
    """
    position = STAGES.index(job.stage)
    is_last = position == len(STAGES) - 1

    if is_last:
        updated = conn.execute(
            """
            UPDATE jobs SET status = 'succeeded', locked_until = NULL, finished_at = now(),
                            last_error = NULL
            WHERE id = %s AND status = 'running' AND attempts = %s
            """,
            (job.job_id, job.attempts),
        )
    else:
        updated = conn.execute(
            """
            UPDATE jobs SET stage = %s, status = 'queued', attempts = 0, locked_until = NULL,
                            next_run_at = now(), last_error = NULL
            WHERE id = %s AND status = 'running' AND attempts = %s
            """,
            (STAGES[position + 1], job.job_id, job.attempts),
        )
    return updated.rowcount == 1


def record_failure(conn, job: ClaimedJob, error_message: str, permanent: bool,
                   retry_base_seconds: int) -> str:
    """Schedule a retry with exponential backoff, or fail the job for good.

    Returns "retry", "failed", or "lost_lease".
    """
    give_up = permanent or job.attempts >= job.max_attempts
    if give_up:
        updated = conn.execute(
            """
            UPDATE jobs SET status = 'failed', locked_until = NULL, finished_at = now(),
                            last_error = %s
            WHERE id = %s AND status = 'running' AND attempts = %s
            """,
            (error_message, job.job_id, job.attempts),
        )
        if updated.rowcount != 1:
            return "lost_lease"
        conn.execute(
            """
            UPDATE documents SET status = 'failed', failed_stage = %s, error_message = %s
            WHERE id = %s
            """,
            (job.stage, error_message, job.document_id),
        )
        return "failed"

    # Backoff: base, 2*base, 4*base, ... seconds.
    delay_seconds = retry_base_seconds * (2 ** (job.attempts - 1))
    updated = conn.execute(
        """
        UPDATE jobs SET status = 'queued', locked_until = NULL, last_error = %s,
                        next_run_at = now() + make_interval(secs => %s)
        WHERE id = %s AND status = 'running' AND attempts = %s
        """,
        (error_message, delay_seconds, job.job_id, job.attempts),
    )
    if updated.rowcount != 1:
        return "lost_lease"
    return "retry"


def retry_failed_job(conn, firm_id, client_id, document_id) -> bool:
    """Manual retry of a failed document: restart its failed stage."""
    updated = conn.execute(
        """
        UPDATE jobs SET status = 'queued', attempts = 0, next_run_at = now(), last_error = NULL,
                        finished_at = NULL
        WHERE document_id = %s AND firm_id = %s AND client_id = %s AND status = 'failed'
        """,
        (document_id, firm_id, client_id),
    )
    if updated.rowcount != 1:
        return False
    conn.execute(
        """
        UPDATE documents SET status = 'queued', failed_stage = NULL, error_message = NULL
        WHERE id = %s AND firm_id = %s AND client_id = %s
        """,
        (document_id, firm_id, client_id),
    )
    return True
