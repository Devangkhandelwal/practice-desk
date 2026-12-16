"""The two processing stages. Each has a compute step and a save step.

compute_*: slow work (parsing, OCR, embedding). Runs outside any database
           transaction so it never holds locks for long.
save_*:    writes the result and advances the job in ONE transaction, so the
           output and the state change commit together or not at all.
           Writes are upserts/replace-by-key, so re-running a stage after a
           crash or retry never duplicates output.
"""

import io
import json

import pymupdf
from PIL import Image

from app.pipeline.errors import PermanentError, TransientError
from app.worker.queue import ClaimedJob

# ------------------------------------------------------------- extraction


def compute_extraction(job: ClaimedJob, data: bytes, mime_type: str) -> dict:
    """Placeholder for slice 2: proves the file opens and reads the text layer.

    Slice 3 replaces this with the full extractor (reading order, tables,
    invoice fields, OCR).
    """
    pages = []
    if mime_type == "application/pdf":
        try:
            doc = pymupdf.open(stream=data, filetype="pdf")
        except Exception as error:
            raise PermanentError(f"Could not open PDF: {error}") from error
        with doc:
            if doc.page_count == 0:
                raise PermanentError("PDF has no pages")
            for index, page in enumerate(doc):
                pages.append({
                    "page_no": index + 1,
                    "width": page.rect.width,
                    "height": page.rect.height,
                    "source": "text",
                    "transcription": page.get_text("text", sort=True),
                })
    else:
        try:
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                width, height = image.size
        except Exception as error:
            raise PermanentError(f"Could not read image: {error}") from error
        pages.append({"page_no": 1, "width": width, "height": height, "source": "ocr",
                      "transcription": ""})
    return {"pages": pages, "extraction": {"fields": {}, "tables": [], "warnings": [],
                                           "review_flags": []}}


def save_extraction(conn, job: ClaimedJob, result: dict) -> None:
    # Replace this document's pages as a whole: a retry overwrites, never appends.
    conn.execute("DELETE FROM pages WHERE document_id = %s", (job.document_id,))
    for page in result["pages"]:
        conn.execute(
            """
            INSERT INTO pages (document_id, page_no, width, height, source, transcription)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (job.document_id, page["page_no"], page["width"], page["height"], page["source"],
             page["transcription"]),
        )
    conn.execute(
        """
        INSERT INTO extractions (document_id, data) VALUES (%s, %s)
        ON CONFLICT (document_id) DO UPDATE SET data = EXCLUDED.data, created_at = now()
        """,
        (job.document_id, json.dumps(result["extraction"])),
    )
    conn.execute(
        "UPDATE documents SET page_count = %s WHERE id = %s",
        (len(result["pages"]), job.document_id),
    )


# --------------------------------------------------------------- indexing


def compute_indexing(conn, job: ClaimedJob) -> dict:
    """Placeholder for slice 2. Slice 5 adds chunking and embeddings."""
    if job.simulate_transient_failure and job.attempts == 1:
        # Demo path: the first indexing attempt fails, the retry succeeds.
        raise TransientError("Simulated transient failure during indexing (demo switch)")
    return {"chunks": []}


def save_indexing(conn, job: ClaimedJob, result: dict) -> None:
    # Document becomes searchable and the workspace index version moves on,
    # in the same transaction. Any cached search for this workspace now has
    # an old index_version in its key and will not be served.
    conn.execute(
        "UPDATE documents SET status = 'ready', ready_at = now() WHERE id = %s",
        (job.document_id,),
    )
    conn.execute(
        "UPDATE clients SET index_version = index_version + 1 WHERE id = %s AND firm_id = %s",
        (job.client_id, job.firm_id),
    )
