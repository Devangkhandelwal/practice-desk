"""Validate an uploaded file and register it as a document + job.

Cheap checks happen here, synchronously, so the user gets a clear rejection
at once: file type (by magic bytes, not by extension), size, workspace PDF
limit, and page / pixel limits when the file can be parsed.

A file that looks like a PDF/PNG/JPEG but cannot be parsed is accepted and
then fails in the background at the "extraction" stage. That way a broken
file is reported per document and never blocks the rest of the batch.
"""

import hashlib
import io
from dataclasses import dataclass

import pymupdf
from PIL import Image

from app.config import settings

PDF = "application/pdf"
PNG = "image/png"
JPEG = "image/jpeg"


class UploadRejected(Exception):
    """The file is refused before it is stored. `status` is the HTTP code."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class UploadResult:
    filename: str
    document_id: str
    status: str
    duplicate: bool


def sniff_mime_type(data: bytes) -> str | None:
    """Identify the file by its first bytes. Extensions are not trusted."""
    if data.startswith(b"%PDF-"):
        return PDF
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return PNG
    if data.startswith(b"\xff\xd8\xff"):
        return JPEG
    return None


def check_limits(mime_type: str, data: bytes) -> int | None:
    """Return the page count when it can be read cheaply, else None.

    Raises UploadRejected when the file is readable and over a limit.
    """
    if mime_type == PDF:
        try:
            with pymupdf.open(stream=data, filetype="pdf") as doc:
                page_count = doc.page_count
        except Exception:
            return None   # unreadable: accept, fail later at extraction
        if page_count > settings.max_pdf_pages:
            raise UploadRejected(
                f"PDF has {page_count} pages; the limit is {settings.max_pdf_pages}", status=413
            )
        return page_count

    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size   # reads the header only
    except Exception:
        return None
    if width * height > settings.max_image_pixels:
        raise UploadRejected(
            f"Image is {width}x{height} pixels; the limit is {settings.max_image_pixels:,} pixels",
            status=413,
        )
    return 1


def register_upload(conn, firm_id, client_id, user_id, filename: str, data: bytes,
                    simulate_transient_failure: bool = False) -> UploadResult:
    """Store one file and queue its job, or return the existing duplicate."""
    if len(data) == 0:
        raise UploadRejected("File is empty")
    if len(data) > settings.max_file_bytes:
        raise UploadRejected(
            f"File is {len(data):,} bytes; the limit is {settings.max_file_bytes:,} bytes", status=413
        )

    mime_type = sniff_mime_type(data)
    if mime_type is None:
        raise UploadRejected("Unsupported file type: only PDF, PNG and JPEG are accepted", status=415)

    sha256 = hashlib.sha256(data).hexdigest()

    # Deduplicate first: re-uploading the same bytes is not a new PDF and
    # must not count against the limit.
    existing = conn.execute(
        "SELECT id, status FROM documents WHERE firm_id = %s AND client_id = %s AND sha256 = %s",
        (firm_id, client_id, sha256),
    ).fetchone()
    if existing is not None:
        return UploadResult(filename, str(existing["id"]), existing["status"], duplicate=True)

    if mime_type == PDF:
        pdf_count = conn.execute(
            """
            SELECT count(*) AS n FROM documents
            WHERE firm_id = %s AND client_id = %s AND mime_type = %s AND status <> 'failed'
            """,
            (firm_id, client_id, PDF),
        ).fetchone()["n"]
        if pdf_count >= settings.max_pdfs_per_workspace:
            raise UploadRejected(
                f"This workspace already has {settings.max_pdfs_per_workspace} PDFs (the limit)",
                status=409,
            )

    page_count = check_limits(mime_type, data)

    # ON CONFLICT covers a race where the same bytes arrive twice at once.
    row = conn.execute(
        """
        INSERT INTO documents (firm_id, client_id, filename, mime_type, size_bytes, sha256,
                               page_count, uploaded_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (client_id, sha256) DO NOTHING
        RETURNING id
        """,
        (firm_id, client_id, filename, mime_type, len(data), sha256, page_count, user_id),
    ).fetchone()
    if row is None:
        existing = conn.execute(
            "SELECT id, status FROM documents WHERE client_id = %s AND sha256 = %s",
            (client_id, sha256),
        ).fetchone()
        return UploadResult(filename, str(existing["id"]), existing["status"], duplicate=True)

    document_id = row["id"]
    conn.execute(
        "INSERT INTO document_blobs (document_id, data) VALUES (%s, %s)",
        (document_id, data),
    )
    conn.execute(
        """
        INSERT INTO jobs (document_id, firm_id, client_id, simulate_transient_failure)
        VALUES (%s, %s, %s, %s)
        """,
        (document_id, firm_id, client_id, simulate_transient_failure),
    )
    return UploadResult(filename, str(document_id), "queued", duplicate=False)
