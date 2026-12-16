"""OCR path: scans, images, rotation, handwriting and review flags.

Vision (Gemini) is OFF in tests (see conftest), so these checks show what
the system does on its own and that it flags instead of guessing. The
vision path is tested separately with a fake client.
"""

import pytest

from app.pipeline.extract import extract_document
from app.pipeline.ocr import TesseractOcr
from tests.conftest import fixture_bytes

PNG, JPEG, PDF = "image/png", "image/jpeg", "application/pdf"


@pytest.fixture(scope="module")
def ocr():
    return TesseractOcr(vision=None)


def _run(ocr, path, mime):
    return extract_document(fixture_bytes(path), mime, document_id="doc-under-test", ocr=ocr)


def _flags(result, kind=None):
    return [f for f in result["extraction"]["review_flags"] if kind is None or f["type"] == kind]


def test_scanned_invoice_rows_total_and_mismatch_warning(ocr):
    result = _run(ocr, "04_OCR_And_Recovery/03_scanned_invoice.png", PNG)
    invoice = result["extraction"]["invoice"]
    assert invoice["invoice_number"]["value"] == "QP-2026-031"
    assert invoice["vendor"]["value"] == "Quartz Paper Co."
    rows = [(r["description"], r["quantity"], r["amount"]) for r in invoice["line_items"]]
    assert rows == [("Receipt rolls", 12, 2160.0), ("Packing sleeves", 5, 600.0), ("Ink kits", 2, 480.0)]
    assert invoice["total"]["value"] == 3250.0
    assert invoice["total"]["source"] == "ocr"
    # Rows add up to 3,240.00 but 3,250.00 is printed: reported, not corrected.
    [mismatch] = [w for w in result["extraction"]["warnings"] if w["type"] == "total_mismatch"]
    assert mismatch["details"]["difference"] == 10.0


def test_handwriting_and_scribble_are_flagged_not_guessed(ocr):
    result = _run(ocr, "04_OCR_And_Recovery/03_scanned_invoice.png", PNG)
    flags = _flags(result)
    assert flags, "low-confidence handwriting must produce review flags"
    for flag in flags:
        assert flag["needs_review"] is True
        assert flag["page"] == 1 and len(flag["bbox"]) == 4
        assert flag["document_id"] == "doc-under-test"


def test_rotated_jpeg_is_turned_upright(ocr):
    result = _run(ocr, "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg", JPEG)
    page = result["pages"][0]
    # A quarter turn plus a small deskew angle, e.g. 90.86 degrees.
    assert round(page["rotation"] / 90) * 90 % 360 in (90, 270)
    assert "Cedarline Timber Company" in page["transcription"]
    assert len(result["extraction"]["invoice"]["line_items"]) == 16


def test_timber_scan_discrepancy_is_reported(ocr):
    result = _run(ocr, "01_Juniper_Transit/02_timber_handwritten_scan.pdf", PDF)
    extraction = result["extraction"]
    assert [p["source"] for p in result["pages"]] == ["ocr", "ocr"]
    assert len(extraction["invoice"]["line_items"]) == 24
    [mismatch] = [w for w in extraction["warnings"] if w["type"] == "total_mismatch"]
    assert mismatch["details"]["printed"] == 273877.48
    assert mismatch["details"]["difference"] == 75.0
    assert mismatch["page"] == 2


def test_misread_gstin_is_flagged_not_corrected(ocr):
    """Tesseract misreads the scanned GSTIN. Without vision, the party's
    GSTIN must fail the format check and a review flag must point at it."""
    result = _run(ocr, "01_Juniper_Transit/02_timber_handwritten_scan.pdf", PDF)
    seller = next(p for p in result["extraction"]["parties"] if p["role"] == "seller")
    assert seller["name"]["value"] == "Cedarline Timber Company"
    gstin = seller["gstin"]
    if gstin["value"] != "05DEMOX0205T1ZX":
        assert gstin["format_valid"] is False
        assert any(f["type"] == "gstin_unverified" for f in _flags(result))


def test_mixed_pdf_reads_digital_page_and_ocrs_handwritten_page(ocr):
    result = _run(ocr, "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf", PDF)
    assert [p["source"] for p in result["pages"]] == ["text", "ocr"]
    handwritten = result["pages"][1]["transcription"]
    assert "Thermal sleeves" in handwritten or "Thermal" in handwritten
    assert any(f["page"] == 2 for f in _flags(result))


def test_registration_scan_names_the_registrant(ocr):
    result = _run(ocr, "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf", PDF)
    registrant = next(p for p in result["extraction"]["parties"] if p["role"] == "gst_registrant")
    assert registrant["name"]["value"] == "Arcbeam Rolling Works"


def test_vision_fixes_low_confidence_region_and_keeps_provenance():
    """With a (fake) vision model, a low-confidence GSTIN is re-read, the
    result is marked source=vision, and the OCR reading is kept."""

    class FakeVision:
        calls = 0

        def read_region(self, image_png: bytes, hint: str):
            FakeVision.calls += 1
            if "DEMOX" in hint or "GSTIN" in hint:
                return {"text": "GSTIN sample: 05DEMOX0205T1ZX", "legible": True}
            return {"text": None, "legible": False}

    ocr = TesseractOcr(vision=FakeVision())
    result = _run(ocr, "01_Juniper_Transit/02_timber_handwritten_scan.pdf", PDF)
    seller = next(p for p in result["extraction"]["parties"] if p["role"] == "seller")
    assert seller["gstin"]["value"] == "05DEMOX0205T1ZX"
    assert seller["gstin"]["format_valid"] is True
    assert seller["gstin"]["source"] == "vision"
    assert FakeVision.calls >= 1


def test_vision_failure_falls_back_to_review_flag():
    class BrokenVision:
        def read_region(self, image_png: bytes, hint: str):
            raise TimeoutError("vision model timed out")

    ocr = TesseractOcr(vision=BrokenVision())
    result = _run(ocr, "04_OCR_And_Recovery/03_scanned_invoice.png", PNG)
    flags = _flags(result)
    assert flags and all(f["needs_review"] for f in flags)
    assert any("vision unavailable" in (f.get("vision_error") or "") for f in flags)


def test_vision_time_budget_bounds_work_per_document():
    """Once the per-document vision budget is spent, remaining regions are
    flagged for review instead of waiting on the model."""

    class SlowVision:
        calls = 0

        def read_region(self, image_png: bytes, hint: str):
            SlowVision.calls += 1
            return {"text": None, "legible": False}

    ocr = TesseractOcr(vision=SlowVision(), vision_budget_seconds=0)
    result = _run(ocr, "04_OCR_And_Recovery/03_scanned_invoice.png", PNG)
    assert SlowVision.calls == 0
    assert all("budget" in f["vision_error"] for f in _flags(result))


def test_vision_reading_with_different_word_count_is_kept_for_review():
    class WordyVision:
        def read_region(self, image_png: bytes, hint: str):
            return {"text": "one two three four five six seven eight nine ten eleven", "legible": True}

    ocr = TesseractOcr(vision=WordyVision())
    result = _run(ocr, "04_OCR_And_Recovery/03_scanned_invoice.png", PNG)
    flags = _flags(result)
    assert flags and all(f["needs_review"] for f in flags)
    # The OCR rows were not overwritten.
    assert len(result["extraction"]["invoice"]["line_items"]) == 3
