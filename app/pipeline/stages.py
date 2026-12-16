"""The two processing stages. Each has a compute step and a save step.

compute_*: slow work (parsing, OCR, embedding). Runs outside any database
           transaction so it never holds locks for long.
save_*:    writes the result and advances the job in ONE transaction, so the
           output and the state change commit together or not at all.
           Writes are upserts/replace-by-key, so re-running a stage after a
           crash or retry never duplicates output.
"""

import json

from app.pipeline.chunking import build_chunks
from app.pipeline.embed import embed_passages
from app.pipeline.errors import TransientError
from app.pipeline.extract import extract_document
from app.pipeline.ocr import TesseractOcr
from app.pipeline.vision import build_vision
from app.worker.queue import ClaimedJob


def get_ocr():
    """Tesseract OCR, with the Gemini vision re-read when it is configured."""
    return TesseractOcr(vision=build_vision())

# ------------------------------------------------------------- extraction


def compute_extraction(job: ClaimedJob, data: bytes, mime_type: str) -> dict:
    """Full extraction: pages in reading order, tables, fields, warnings."""
    return extract_document(data, mime_type, document_id=job.document_id, ocr=get_ocr())


def save_extraction(conn, job: ClaimedJob, result: dict) -> None:
    # Replace this document's pages as a whole: a retry overwrites, never appends.
    conn.execute("DELETE FROM pages WHERE document_id = %s", (job.document_id,))
    for page in result["pages"]:
        conn.execute(
            """
            INSERT INTO pages (document_id, page_no, width, height, source, rotation,
                               transcription, blocks)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (job.document_id, page["page_no"], page["width"], page["height"], page["source"],
             page.get("rotation", 0), page["transcription"], json.dumps(page["blocks"])),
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
    """Chunk the extracted pages and embed every chunk (local model)."""
    if job.simulate_transient_failure and job.attempts == 1:
        # Demo path: the first indexing attempt fails, the retry succeeds.
        raise TransientError("Simulated transient failure during indexing (demo switch)")
    pages = conn.execute(
        """
        SELECT p.page_no, p.blocks FROM pages p JOIN documents d ON d.id = p.document_id
        WHERE p.document_id = %s AND d.firm_id = %s AND d.client_id = %s ORDER BY p.page_no
        """,
        (job.document_id, job.firm_id, job.client_id),
    ).fetchall()
    extraction = conn.execute(
        "SELECT data FROM extractions WHERE document_id = %s", (job.document_id,)
    ).fetchone()
    filename = conn.execute("SELECT filename FROM documents WHERE id = %s",
                            (job.document_id,)).fetchone()["filename"]
    chunks = build_chunks([dict(p) for p in pages], extraction["data"] if extraction else {})
    # The filename and section are embedded with the text, so a question that
    # names the document or the section can match it.
    texts = [f"{filename} | {c['section'] or ''}\n{c['text']}" for c in chunks]
    vectors = embed_passages(texts) if texts else []
    for chunk, vector in zip(chunks, vectors):
        chunk["embedding"] = vector
    return {"chunks": chunks}


def save_indexing(conn, job: ClaimedJob, result: dict) -> None:
    # Replace this document's chunks as a whole, in the same transaction that
    # marks it Ready: searches see either none of its chunks or all of them,
    # never a half-built index.
    conn.execute("DELETE FROM chunks WHERE document_id = %s", (job.document_id,))
    for chunk in result["chunks"]:
        conn.execute(
            """
            INSERT INTO chunks (document_id, firm_id, client_id, page_no, ord, kind, section, text,
                                bbox, embedding, dedupe_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (job.document_id, job.firm_id, job.client_id, chunk["page_no"], chunk["ord"], chunk["kind"],
             chunk["section"], chunk["text"], chunk["bbox"], chunk["embedding"], chunk["dedupe_key"]),
        )
    # Document becomes searchable and the workspace index version moves on.
    # Any cached search for this workspace now has an old index_version in
    # its key and will not be served.
    conn.execute(
        "UPDATE documents SET status = 'ready', ready_at = now() WHERE id = %s",
        (job.document_id,),
    )
    conn.execute(
        "UPDATE clients SET index_version = index_version + 1 WHERE id = %s AND firm_id = %s",
        (job.client_id, job.firm_id),
    )
