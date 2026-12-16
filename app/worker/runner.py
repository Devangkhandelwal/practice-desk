"""The background worker.

On Render's free tier there is no separate worker service, so the API
process starts this loop in a background thread (see app/main.py). The loop
only talks to Postgres, so it could run as its own process unchanged:
    python -m app.worker.runner

One job at a time per worker thread: keeps OCR memory bounded on 512 MB.
"""

import logging
import threading
import time

from app.config import APP_VERSION, settings
from app.db import connection
from app.pipeline import stages
from app.pipeline.errors import PermanentError
from app.worker.queue import ClaimedJob, advance_stage, claim_next_job, extend_lease, record_failure

log = logging.getLogger("worker")


def _load_document(conn, job: ClaimedJob):
    return conn.execute(
        """
        SELECT d.mime_type, b.data
        FROM documents d JOIN document_blobs b ON b.document_id = d.id
        WHERE d.id = %s AND d.firm_id = %s AND d.client_id = %s
        """,
        (job.document_id, job.firm_id, job.client_id),
    ).fetchone()


def _record_timing(conn, job: ClaimedJob, outcome: str, started: float) -> None:
    duration_ms = int((time.monotonic() - started) * 1000)
    conn.execute(
        """
        INSERT INTO stage_timings (job_id, firm_id, stage, outcome, duration_ms)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (job.job_id, job.firm_id, job.stage, outcome, duration_ms),
    )


class _Heartbeat:
    """Extends the job's lease every HEARTBEAT_SECONDS while it runs, so the
    lease can be short: if the process dies, the job is reclaimable after
    one lease period instead of a long fixed timeout."""

    def __init__(self, job: ClaimedJob):
        self.job = job
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name=f"heartbeat-{job.job_id[:8]}", daemon=True)

    def _run(self):
        while not self.stop.wait(settings.heartbeat_seconds):
            try:
                with connection() as conn:
                    if not extend_lease(conn, self.job, settings.job_lease_seconds):
                        log.warning("job %s: lease lost during work", self.job.job_id)
                        return
            except Exception:   # noqa: BLE001 - a missed beat is not fatal
                log.warning("job %s: heartbeat failed", self.job.job_id)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=5)


def process_job(job: ClaimedJob) -> str:
    """Run the job's current stage. Returns the outcome for logging/tests."""
    with _Heartbeat(job):
        return _process(job)


def _process(job: ClaimedJob) -> str:
    started = time.monotonic()
    try:
        if job.stage == "extraction":
            with connection() as conn:
                document = _load_document(conn, job)
            if document is None:
                raise PermanentError("Document bytes not found")
            result = stages.compute_extraction(job, bytes(document["data"]), document["mime_type"])
            save = stages.save_extraction
        else:
            with connection() as conn:
                result = stages.compute_indexing(conn, job)
            save = stages.save_indexing

        with connection() as conn:
            with conn.transaction():
                save(conn, job, result)
                if not advance_stage(conn, job):
                    # Lease lost: raising rolls back the output we just wrote.
                    raise _LostLease()
                _record_timing(conn, job, "succeeded", started)
        return "succeeded"

    except _LostLease:
        log.warning("job %s lost its lease; result discarded", job.job_id)
        return "lost_lease"

    except Exception as error:   # noqa: BLE001 - every failure must be recorded
        permanent = isinstance(error, PermanentError)
        # Error text is about the file, never contains secrets; keep it short.
        message = f"{type(error).__name__}: {error}"[:500]
        with connection() as conn:
            with conn.transaction():
                outcome = record_failure(conn, job, message, permanent, settings.retry_base_seconds)
                if outcome != "lost_lease":
                    _record_timing(conn, job, outcome, started)
        log.info("job %s stage %s attempt %s -> %s (%s)",
                 job.job_id, job.stage, job.attempts, outcome, type(error).__name__)
        return outcome


class _LostLease(Exception):
    pass


def run_once() -> str | None:
    """Claim and process one job. Returns None when the queue is empty."""
    with connection() as conn:
        job = claim_next_job(conn, settings.firm_concurrency_cap, settings.job_lease_seconds)
    if job is None:
        return None
    log.info("job %s claimed by version %s: stage=%s attempt=%s",
             job.job_id, APP_VERSION, job.stage, job.attempts)
    return process_job(job)


def run_until_empty(max_jobs: int = 1000) -> list[str]:
    """Process jobs until none are runnable now. Used by tests and scripts."""
    outcomes = []
    for _ in range(max_jobs):
        outcome = run_once()
        if outcome is None:
            break
        outcomes.append(outcome)
    return outcomes


def worker_loop(stop_event: threading.Event) -> None:
    log.info("worker started (version %s)", APP_VERSION)
    while not stop_event.is_set():
        try:
            outcome = run_once()
        except Exception:   # noqa: BLE001 - the loop must never die
            log.exception("worker loop error")
            outcome = None
        if outcome is None:
            stop_event.wait(settings.worker_poll_seconds)
    log.info("worker stopped")


def start_worker_thread() -> tuple[threading.Thread, threading.Event]:
    stop_event = threading.Event()
    thread = threading.Thread(target=worker_loop, args=(stop_event,), name="worker", daemon=True)
    thread.start()
    return thread, stop_event


if __name__ == "__main__":
    from app.db import init_pool

    logging.basicConfig(level=logging.INFO)
    init_pool()
    worker_loop(threading.Event())
