"""Extraction from PDFs with a text layer.

Expected values come from reading the fixture PDFs by eye. They live only
here (and in EVALUATION.md), never in application code.
"""

from app.pipeline.extract import extract_document
from tests.conftest import fixture_bytes

PDF = "application/pdf"


def _extract(path):
    return extract_document(fixture_bytes(path), PDF, document_id="doc-under-test")


def _value(field):
    return None if field is None else field["value"]


def test_text_invoice_rows_total_and_no_warning():
    result = _extract("04_OCR_And_Recovery/01_text_invoice.pdf")
    invoice = result["extraction"]["invoice"]

    assert _value(invoice["invoice_number"]) == "JT-2026-014"
    assert _value(invoice["date"]) == "2026-12-02"
    assert _value(invoice["currency"]) == "INR"
    assert _value(invoice["vendor"]) == "Northbay Supplies"
    assert _value(invoice["total"]) == 11890.00

    rows = invoice["line_items"]
    assert [(r["description"], r["quantity"], r["unit_price"], r["amount"]) for r in rows] == [
        ("Dock labels", 3, 1240.00, 3720.00),
        ("Cable trays", 7, 850.00, 5950.00),
        ("Safety tags", 6, 320.00, 1920.00),
    ]
    # Subtotal + handling = amount due, so nothing to warn about.
    assert [w for w in result["extraction"]["warnings"] if w["type"] == "total_mismatch"] == []


def test_every_field_and_row_points_back_to_the_source():
    result = _extract("04_OCR_And_Recovery/01_text_invoice.pdf")
    invoice = result["extraction"]["invoice"]
    for name in ("invoice_number", "date", "currency", "vendor", "total"):
        field = invoice[name]
        assert field["document_id"] == "doc-under-test"
        assert field["page"] == 1
        assert len(field["bbox"]) == 4
        assert field["anchor"]          # the exact source text
    for row in invoice["line_items"]:
        assert row["document_id"] == "doc-under-test"
        assert row["page"] == 1 and len(row["bbox"]) == 4
        assert row["anchor"]


def test_two_page_tax_invoice_keeps_parties_separate():
    result = _extract("01_Juniper_Transit/01_steel_tax_invoice.pdf")
    invoice = result["extraction"]["invoice"]
    parties = {p["role"]: p for p in result["extraction"]["parties"]}

    assert _value(parties["seller"]["name"]) == "Northforge Steelworks"
    assert _value(parties["seller"]["gstin"]) == "05DEMOX0441J1ZX"
    assert parties["seller"]["gstin"]["format_valid"] is True
    assert _value(parties["bill_to"]["name"]) == "Juniper Transit"
    # The buyer's printed "GSTIN" is not a valid GSTIN: reported as printed,
    # flagged as not matching the format, never corrected.
    assert parties["bill_to"]["gstin"]["format_valid"] is False
    assert _value(parties["manufacturer"]["name"]) == "Northforge Steelworks"
    assert _value(invoice["invoice_number"]) == "NST-441"

    rows = invoice["line_items"]
    assert len(rows) == 30
    assert {row["page"] for row in rows} == {1, 2}
    assert rows[0]["description"] == "Mild-steel flats 40 x 5 mm / lot 07"
    assert rows[0]["quantity"] == 45 and rows[0]["unit"] == "KG"
    assert sum(row["amount"] for row in rows) == 95260.00
    assert _value(invoice["total"]) == 112406.80


def test_distributor_invoice_separates_seller_and_manufacturer():
    result = _extract("02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf")
    parties = {p["role"]: p for p in result["extraction"]["parties"]}
    assert _value(parties["seller"]["name"]) == "Rivetlane Metals Distribution"
    assert _value(parties["seller"]["gstin"]) == "05DEMOX0071R1ZX"
    assert _value(parties["manufacturer"]["name"]) == "Arcbeam Rolling Works"
    # The invoice does not print the manufacturer's GSTIN: it stays unknown.
    assert parties["manufacturer"]["gstin"] is None


def test_credit_note_keeps_negative_rows_and_original_reference():
    result = _extract("02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf")
    extraction = result["extraction"]
    assert extraction["document_type"] == "credit_note"
    assert all(row["amount"] < 0 for row in extraction["invoice"]["line_items"])
    references = [_value(r) for r in extraction["references"]]
    assert "RM-071" in references


def test_missing_values_are_null_not_zero():
    """The agreement is not an invoice: invoice fields are null, not 0."""
    result = _extract("03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf")
    invoice = result["extraction"]["invoice"]
    assert invoice["total"] is None
    assert invoice["line_items"] == []
    assert len(result["pages"]) == 24


def test_reading_order_and_long_document():
    result = _extract("03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf")
    page_13 = result["pages"][12]
    assert page_13["page_no"] == 13
    text = page_13["transcription"]
    assert text.index("13.1 Applicability") < text.index("13.2 Operative requirement") \
        < text.index("13.3 Evidence and escalation")
    assert "within 14\ncalendar days" in text or "within 14 calendar days" in text
    assert "�" not in text      # broken quote glyphs are normalised


def test_table_keeps_header_to_row_relationship():
    result = _extract("02_Meridian_Venue_Works/04_GST_sectionwise_invoice_register.pdf")
    tables = result["extraction"]["tables"]
    rows = [row for table in tables for row in table["rows"]]
    first = rows[0]["cells"]
    assert first["Counterparty"] == "Mallowleaf Events"
    assert first["Gross INR"] == "1,366.44"
    assert len(rows) == 173
