"""Upload, list, status, retry and JSON export of documents in a workspace.

Every route starts with authorize_client(...) and every SQL statement
filters by BOTH firm_id and client_id.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile

from app.access import authorize_client
from app.config import settings
from app.db import connection
from app.pages_render import render_page
from app.security import current_user
from app.uploads import UploadRejected, register_upload
from app.worker.queue import retry_failed_job

router = APIRouter(prefix="/api/firms/{firm_id}/clients/{client_id}/documents", tags=["documents"])

DOCUMENT_COLUMNS = """
    d.id, d.filename, d.mime_type, d.size_bytes, d.sha256, d.page_count, d.status,
    d.failed_stage, d.error_message, d.created_at, d.ready_at,
    j.stage AS job_stage, j.status AS job_status, j.attempts AS job_attempts,
    j.max_attempts AS job_max_attempts, j.next_run_at AS job_next_run_at,
    j.last_error AS job_last_error
"""


def _document_json(row) -> dict:
    return {
        "document_id": str(row["id"]),
        "filename": row["filename"],
        "mime_type": row["mime_type"],
        "size_bytes": row["size_bytes"],
        "sha256": row["sha256"],
        "page_count": row["page_count"],
        "status": row["status"],
        "failed_stage": row["failed_stage"],
        "error": row["error_message"],
        "created_at": row["created_at"].isoformat(),
        "ready_at": row["ready_at"].isoformat() if row["ready_at"] else None,
        "job": {
            "stage": row["job_stage"],
            "status": row["job_status"],
            "attempts": row["job_attempts"],
            "max_attempts": row["job_max_attempts"],
            "next_run_at": row["job_next_run_at"].isoformat() if row["job_next_run_at"] else None,
            "last_error": row["job_last_error"],
        },
    }


@router.post("", status_code=202)
def upload_documents(
    firm_id: UUID,
    client_id: UUID,
    files: list[UploadFile] = File(...),
    simulate_transient_failure: bool = Form(False),
    user=Depends(current_user),
):
    """Accept a batch. Returns at once with one result per file.

    202 Accepted: processing happens in the background. Each accepted file
    gets a stable document_id to poll. Rejected files are listed with a
    reason; one bad file does not reject the rest of the batch.

    A plain `def` (not async): FastAPI runs it in a thread pool, so the
    blocking database calls do not stall other requests.
    """
    if len(files) > settings.max_files_per_batch:
        raise HTTPException(413, f"At most {settings.max_files_per_batch} files per upload")

    results = []
    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "upload")

    for upload in files:
        # Read at most limit+1 bytes, so an oversized file is detected
        # without loading all of it into memory.
        data = upload.file.read(settings.max_file_bytes + 1)
        filename = upload.filename or "upload"
        try:
            with connection() as conn:
                outcome = register_upload(conn, firm_id, client_id, user["id"], filename, data,
                                          simulate_transient_failure)
            results.append({
                "filename": filename,
                "accepted": True,
                "document_id": outcome.document_id,
                "status": outcome.status,
                "duplicate": outcome.duplicate,
            })
        except UploadRejected as rejection:
            results.append({"filename": filename, "accepted": False, "error": rejection.message,
                            "http_status": rejection.status})
    return {"results": results}


@router.get("")
def list_documents(firm_id: UUID, client_id: UUID, user=Depends(current_user)):
    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "view")
        rows = conn.execute(
            f"""
            SELECT {DOCUMENT_COLUMNS}
            FROM documents d JOIN jobs j ON j.document_id = d.id
            WHERE d.firm_id = %s AND d.client_id = %s
            ORDER BY d.created_at DESC
            """,
            (firm_id, client_id),
        ).fetchall()
    return [_document_json(row) for row in rows]


def _get_document(conn, firm_id, client_id, document_id):
    row = conn.execute(
        f"""
        SELECT {DOCUMENT_COLUMNS}
        FROM documents d JOIN jobs j ON j.document_id = d.id
        WHERE d.id = %s AND d.firm_id = %s AND d.client_id = %s
        """,
        (document_id, firm_id, client_id),
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Not found")
    return row


@router.get("/{document_id}")
def get_document(firm_id: UUID, client_id: UUID, document_id: UUID, user=Depends(current_user)):
    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "view")
        row = _get_document(conn, firm_id, client_id, document_id)
    return _document_json(row)


@router.post("/{document_id}/retry")
def retry_document(firm_id: UUID, client_id: UUID, document_id: UUID, user=Depends(current_user)):
    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "retry")
        _get_document(conn, firm_id, client_id, document_id)
        if not retry_failed_job(conn, firm_id, client_id, document_id):
            raise HTTPException(409, "Only failed documents can be retried")
    return {"ok": True, "status": "queued"}


@router.get("/{document_id}/export")
def export_document(firm_id: UUID, client_id: UUID, document_id: UUID, user=Depends(current_user)):
    """The full extraction as JSON: pages (transcription), fields, tables,
    warnings and review flags, each with document_id, 1-based page and bbox."""
    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "export")
        document = _get_document(conn, firm_id, client_id, document_id)
        pages = conn.execute(
            """
            SELECT p.page_no, p.width, p.height, p.source, p.rotation, p.transcription, p.blocks
            FROM pages p JOIN documents d ON d.id = p.document_id
            WHERE p.document_id = %s AND d.firm_id = %s AND d.client_id = %s
            ORDER BY p.page_no
            """,
            (document_id, firm_id, client_id),
        ).fetchall()
        extraction = conn.execute(
            """
            SELECT e.data FROM extractions e JOIN documents d ON d.id = e.document_id
            WHERE e.document_id = %s AND d.firm_id = %s AND d.client_id = %s
            """,
            (document_id, firm_id, client_id),
        ).fetchone()
    return {
        "schema_version": 1,
        "document": _document_json(document),
        "pages": [dict(page) for page in pages],
        "extraction": extraction["data"] if extraction else None,
    }


@router.get("/{document_id}/pages/{page_no}")
def page_image(firm_id: UUID, client_id: UUID, document_id: UUID, page_no: int,
               highlight: UUID | None = None, bbox: str | None = None, user=Depends(current_user)):
    """The original page as PNG. `highlight` = a chunk id from a search hit or
    citation; `bbox` = "x0,y0,x1,y1" in page coordinates (fields, rows, flags).
    Both are looked up / applied only inside this firm + client + document."""
    boxes = []
    with connection() as conn:
        authorize_client(conn, user["id"], firm_id, client_id, "view")
        document = conn.execute(
            """
            SELECT d.mime_type, b.data, p.width, p.height, p.rotation
            FROM documents d
            JOIN document_blobs b ON b.document_id = d.id
            JOIN pages p ON p.document_id = d.id AND p.page_no = %s
            WHERE d.id = %s AND d.firm_id = %s AND d.client_id = %s
            """,
            (page_no, document_id, firm_id, client_id),
        ).fetchone()
        if document is None:
            raise HTTPException(404, "Not found")
        if highlight is not None:
            chunk = conn.execute(
                """
                SELECT bbox FROM chunks
                WHERE id = %s AND document_id = %s AND firm_id = %s AND client_id = %s AND page_no = %s
                """,
                (highlight, document_id, firm_id, client_id, page_no),
            ).fetchone()
            if chunk is None:
                raise HTTPException(404, "Not found")
            if chunk["bbox"]:
                boxes.append(list(chunk["bbox"]))
    if bbox:
        try:
            values = [float(v) for v in bbox.split(",")]
        except ValueError:
            raise HTTPException(400, "bbox must be x0,y0,x1,y1") from None
        if len(values) != 4:
            raise HTTPException(400, "bbox must be x0,y0,x1,y1")
        boxes.append(values)

    png = render_page(bytes(document["data"]), document["mime_type"], page_no, document["width"],
                      document["height"], document["rotation"], settings.preview_dpi, boxes)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "private, max-age=300"})
