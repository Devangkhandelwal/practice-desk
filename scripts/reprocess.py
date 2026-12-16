"""Admin tool: re-run the pipeline for documents after a pipeline upgrade.

    python -m scripts.reprocess --missing-chunks     # Ready docs with no chunks
    python -m scripts.reprocess --all                # every document

Re-queues each document's job at the extraction stage. The worker then
re-extracts and re-indexes it; outputs are replaced by key, so nothing is
duplicated. While a document is being reprocessed it is not served by search
(status is no longer Ready), so stale and new chunks are never mixed.
"""

import argparse

from app.db import connection, init_pool
from app.migrate import run_migrations
from app.config import settings


def reprocess(missing_chunks_only: bool) -> int:
    condition = ("d.status = 'ready' AND NOT EXISTS (SELECT 1 FROM chunks c WHERE c.document_id = d.id)"
                 if missing_chunks_only else "TRUE")
    with connection() as conn:
        rows = conn.execute(f"SELECT d.id, d.filename FROM documents d WHERE {condition}").fetchall()
        for row in rows:
            conn.execute(
                """
                UPDATE jobs SET stage = 'extraction', status = 'queued', attempts = 0, next_run_at = now(),
                                last_error = NULL, finished_at = NULL
                WHERE document_id = %s
                """,
                (row["id"],),
            )
            conn.execute(
                "UPDATE documents SET status = 'queued', failed_stage = NULL, error_message = NULL WHERE id = %s",
                (row["id"],),
            )
            print("re-queued", row["filename"])
    return len(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--missing-chunks", action="store_true")
    group.add_argument("--all", action="store_true")
    args = parser.parse_args()
    run_migrations(settings.database_url)
    init_pool()
    print(reprocess(missing_chunks_only=args.missing_chunks), "document(s) re-queued")
