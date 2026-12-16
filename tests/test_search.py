"""Indexing and hybrid search: clause-level chunks, workspace scoping,
Ready-only results, deduplication, and the buried-clause retrieval test."""

import pytest

from app.db import connection
from app.pipeline.chunking import build_chunks
from app.pipeline.extract import extract_document
from app.search.retrieve import search
from app.worker.runner import run_until_empty
from tests.conftest import fixture_bytes, login

FIRM_A = "Ledgerline Associates"
AGREEMENT = "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf"
NOTICE = "03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf"
TEXT_INVOICE = "04_OCR_And_Recovery/01_text_invoice.pdf"


def _upload(client, firm_id, client_id, path, name=None):
    response = client.post(f"/api/firms/{firm_id}/clients/{client_id}/documents",
                           files=[("files", (name or path.split("/")[-1], fixture_bytes(path)))])
    assert response.status_code == 202, response.text
    return response.json()["results"][0]


def _workspace(seeded, client="Cedar Fulfilment"):
    return seeded[FIRM_A]["firm_id"], seeded[FIRM_A]["clients"][client]


def test_chunks_are_clauses_with_their_section_heading():
    result = extract_document(fixture_bytes(AGREEMENT), "application/pdf", "doc")
    chunks = build_chunks(result["pages"], result["extraction"])
    clause = next(c for c in chunks if c["text"].startswith("The parties agree that for a delayed temperature"))
    assert clause["page_no"] == 13
    assert "13.2 Operative requirement" in clause["section"]
    assert "Schedule C" in clause["section"]
    assert len(clause["text"]) < 600          # a clause, not a page
    assert len(clause["bbox"]) == 4


def test_table_rows_become_chunks_with_header_names():
    result = extract_document(fixture_bytes(TEXT_INVOICE), "application/pdf", "doc")
    chunks = build_chunks(result["pages"], result["extraction"])
    row = next(c for c in chunks if "Dock labels" in c["text"] and c["kind"] == "table_row")
    assert "Qty: 3" in row["text"] and "Amount: 3,720.00" in row["text"]


def test_buried_clause_beats_the_generic_deadline(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    _upload(owner, firm_id, client_id, AGREEMENT)
    _upload(owner, firm_id, client_id, NOTICE)
    run_until_empty()

    with connection() as conn:
        results = search(conn, firm_id, client_id,
                         "What is the claim deadline for a delayed temperature-controlled shipment?",
                         limit=12)
    top = results[0]
    assert top["page"] == 13
    assert "14" in top["text"] and "calendar days" in top["text"]
    assert "13.2" in top["section"]
    # The generic 30-day clause (Section 01) is also retrieved, so the
    # conflict can be shown. (The answer step also follows the explicit
    # "overrides ... Section 01" cross-reference; see test_answer.py.)
    assert any(r["page"] == 1 and "30 calendar days" in r["text"] for r in results)


def test_results_only_come_from_ready_documents_in_this_workspace(seeded, make_client):
    firm_id, cedar = _workspace(seeded)
    _, juniper = _workspace(seeded, "Juniper Transit")
    owner = login(make_client(), "owner@ledgerline.demo")
    _upload(owner, firm_id, cedar, AGREEMENT)
    run_until_empty()
    _upload(owner, firm_id, juniper, TEXT_INVOICE)     # queued, not processed yet

    with connection() as conn:
        assert search(conn, firm_id, juniper, "Dock labels") == []      # not Ready yet
        cedar_hits = search(conn, firm_id, cedar, "Dock labels cable trays")
        assert all("Dock labels" not in r["text"] for r in cedar_hits)  # other workspace
    run_until_empty()
    with connection() as conn:
        assert search(conn, firm_id, juniper, "Dock labels")[0]["page"] == 1


def test_duplicate_upload_gives_no_duplicate_hit(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    first = _upload(owner, firm_id, client_id, TEXT_INVOICE)
    second = _upload(owner, firm_id, client_id, TEXT_INVOICE, name="copy-of-invoice.pdf")
    assert second["duplicate"] is True
    run_until_empty()
    with connection() as conn:
        hits = search(conn, firm_id, client_id, "Dock labels")
    dock_rows = [h for h in hits if "Dock labels" in h["text"] and h["kind"] == "table_row"]
    assert len(dock_rows) == 1
    assert dock_rows[0]["document_id"] == first["document_id"]


def test_single_document_scope(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    agreement = _upload(owner, firm_id, client_id, AGREEMENT)
    notice = _upload(owner, firm_id, client_id, NOTICE)
    run_until_empty()
    with connection() as conn:
        hits = search(conn, firm_id, client_id, "remedy filing deadline", document_id=notice["document_id"])
    assert hits and {h["document_id"] for h in hits} == {notice["document_id"]}
    assert agreement["document_id"] not in {h["document_id"] for h in hits}


def test_boilerplate_repeats_are_collapsed(seeded, make_client):
    """The agreement repeats near-identical paragraphs in 24 sections; the
    results must not be 8 copies of the same sentence."""
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    _upload(owner, firm_id, client_id, AGREEMENT)
    run_until_empty()
    with connection() as conn:
        hits = search(conn, firm_id, client_id, "who keeps a copy of the submitted records at handoff")
    texts = [h["dedupe_key"] for h in hits]
    assert len(texts) == len(set(texts))


def test_search_api_is_scoped_and_returns_citations(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    _upload(owner, firm_id, client_id, AGREEMENT)
    run_until_empty()
    response = owner.post(f"/api/firms/{firm_id}/clients/{client_id}/search",
                          json={"query": "temperature-controlled shipment remedy request deadline"})
    assert response.status_code == 200
    hit = response.json()["results"][0]
    assert hit["page"] == 13 and hit["filename"].endswith(".pdf")
    assert hit["citation_url"].endswith(f"/pages/13?highlight={hit['chunk_id']}")

    meera = login(make_client(), "meera@ledgerline.demo")
    assert meera.post(f"/api/firms/{firm_id}/clients/{client_id}/search",
                      json={"query": "deadline"}).status_code == 403
