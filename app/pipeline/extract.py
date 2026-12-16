"""Extraction entry point: bytes in, pages + structured data out.

Per page we choose how to get words:
  - PDF page with a usable text layer -> PyMuPDF words (exact, fast)
  - PDF page without one (a scan) or an image -> OCR (app/pipeline/ocr.py)
Then every page goes through the same layout (app/pipeline/layout.py) and
the same structured extraction (app/pipeline/fields.py).
"""

import pymupdf

from app.pipeline import layout
from app.pipeline.errors import PermanentError
from app.pipeline.fields import extract_structure
from app.pipeline.layout import Word

# A page with fewer real characters than this is treated as a scan.
MIN_TEXT_LAYER_CHARS = 25

# PDF fonts sometimes have glyphs with no Unicode mapping (here: curly
# quotes). PyMuPDF returns U+FFFD for them; we map that to a plain apostrophe
# so search and display are not polluted. Recorded in IMPLEMENTATION_NOTES.
REPLACEMENTS = {"�": "'"}


def normalise(text: str) -> str:
    for old, new in REPLACEMENTS.items():
        text = text.replace(old, new)
    return text


def text_layer_words(page: pymupdf.Page) -> list[Word]:
    words = []
    for x0, y0, x1, y1, text, *_ in page.get_text("words"):
        text = normalise(text).strip()
        if text:
            words.append(Word(text=text, bbox=[x0, y0, x1, y1]))
    return words


def _page_record(page_no: int, width: float, height: float, source: str, words: list[Word],
                 rotation: int = 0) -> dict:
    lines = layout.group_lines(words) if words else []
    blocks = layout.build_blocks(lines)
    return {
        "page_no": page_no,
        "width": width,
        "height": height,
        "source": source,
        "rotation": rotation,
        "transcription": layout.transcription(blocks),
        "blocks": blocks,
        "review_flags": [],
    }


def serialise_blocks(blocks: list[layout.Block]) -> list[dict]:
    """Blocks as JSON for the pages table (used by the UI and by chunking)."""
    output = []
    for block in blocks:
        output.append({
            "kind": block.kind,
            "bbox": layout.round_box(block.bbox),
            "text": block.reading_text(),
            "lines": [
                {
                    "text": line.text,
                    "bbox": layout.round_box(line.bbox),
                    "cells": [{"text": cell.text, "bbox": layout.round_box(cell.bbox),
                               "confidence": cell.confidence} for cell in line.cells],
                }
                for line in block.lines
            ],
        })
    return output


def extract_document(data: bytes, mime_type: str, document_id: str, ocr=None) -> dict:
    """Return {"pages": [...], "extraction": {...}}.

    `ocr` is an object with ocr_pdf_page(page) and ocr_image(data) methods
    (see app/pipeline/ocr.py). Without it, scanned pages are flagged for
    review instead of being read.
    """
    pages = []
    if mime_type == "application/pdf":
        try:
            document = pymupdf.open(stream=data, filetype="pdf")
        except Exception as error:
            raise PermanentError(f"Could not open PDF: {error}") from error
        with document:
            if document.page_count == 0:
                raise PermanentError("PDF has no pages")
            for index, page in enumerate(document):
                page_no = index + 1
                words = text_layer_words(page)
                text_chars = sum(len(w.text) for w in words)
                if text_chars >= MIN_TEXT_LAYER_CHARS:
                    pages.append(_page_record(page_no, page.rect.width, page.rect.height, "text", words))
                elif ocr is not None:
                    pages.append(ocr.ocr_pdf_page(page, page_no))
                else:
                    record = _page_record(page_no, page.rect.width, page.rect.height, "ocr", [])
                    record["review_flags"].append(_unread_page_flag(document_id, page_no, page.rect))
                    pages.append(record)
    else:
        if ocr is None:
            raise PermanentError("Images need OCR, which is not configured")
        pages.append(ocr.ocr_image(data))

    structure = extract_structure(pages, document_id)
    review_flags = []
    for page in pages:
        for flag in page["review_flags"]:
            flag.setdefault("document_id", document_id)
            review_flags.append(flag)
    structure["review_flags"] = review_flags

    for page in pages:
        page["blocks"] = serialise_blocks(page["blocks"])
    return {"pages": pages, "extraction": structure}


def _unread_page_flag(document_id: str, page_no: int, rect) -> dict:
    return {
        "type": "page_not_read",
        "reason": "Page has no text layer and OCR is not available",
        "document_id": document_id,
        "page": page_no,
        "bbox": [0, 0, round(rect.width, 1), round(rect.height, 1)],
        "text": None,
        "needs_review": True,
    }
