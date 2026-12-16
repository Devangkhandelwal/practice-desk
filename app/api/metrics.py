"""Operational metrics (the signals named in the HLD).

Aggregate numbers only: no firm, client or document names, so any logged-in
user may read them without learning anything about other tenants.

- queue depth by status, and the age of the oldest waiting job (backlog)
- jobs waiting on a retry, and firms with waiting work (fairness)
- per-stage processing latency p50 / p95 over the last 24 hours
- query latency p50 / p95 and cache hit ratio over the last 24 hours
"""

from fastapi import APIRouter, Depends

from app.config import APP_VERSION
from app.db import connection
from app.search.cache import evidence_cache
from app.security import current_user

router = APIRouter(tags=["metrics"])


@router.get("/api/metrics")
def metrics(user=Depends(current_user)):
    with connection() as conn:
        by_status = {r["status"]: r["n"] for r in conn.execute(
            "SELECT status, count(*) AS n FROM jobs GROUP BY status").fetchall()}
        oldest = conn.execute(
            """
            SELECT extract(epoch FROM now() - min(created_at)) AS age
            FROM jobs WHERE status IN ('queued', 'running')
            """
        ).fetchone()["age"]
        retry_waiting = conn.execute(
            "SELECT count(*) AS n FROM jobs WHERE status = 'queued' AND attempts > 0"
        ).fetchone()["n"]
        firms_waiting = conn.execute(
            "SELECT count(DISTINCT firm_id) AS n FROM jobs WHERE status IN ('queued', 'running')"
        ).fetchone()["n"]
        stages = conn.execute(
            """
            SELECT stage, outcome, count(*) AS n,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95
            FROM stage_timings WHERE created_at > now() - interval '24 hours'
            GROUP BY stage, outcome ORDER BY stage, outcome
            """
        ).fetchall()
        queries = conn.execute(
            """
            SELECT cache, count(*) AS n,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50,
                   percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) AS p95
            FROM query_timings WHERE created_at > now() - interval '24 hours'
            GROUP BY cache ORDER BY cache
            """
        ).fetchall()
    total_queries = sum(q["n"] for q in queries)
    hits = sum(q["n"] for q in queries if q["cache"] == "hit")
    return {
        "version": APP_VERSION,
        "queue": {
            "by_status": by_status,
            "depth": by_status.get("queued", 0) + by_status.get("running", 0),
            "oldest_waiting_job_seconds": round(oldest, 1) if oldest is not None else None,
            "waiting_for_retry": retry_waiting,
            "firms_with_waiting_work": firms_waiting,
        },
        "stage_latency_ms_24h": [
            {"stage": r["stage"], "outcome": r["outcome"], "count": r["n"],
             "p50": round(r["p50"]), "p95": round(r["p95"])} for r in stages],
        "query_latency_ms_24h": [
            {"cache": r["cache"], "count": r["n"], "p50": round(r["p50"]), "p95": round(r["p95"])}
            for r in queries],
        "cache": {
            "hit_ratio_24h": round(hits / total_queries, 3) if total_queries else None,
            "entries_in_this_process": len(evidence_cache),
        },
    }
