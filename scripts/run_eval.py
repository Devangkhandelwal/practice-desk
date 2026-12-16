"""Repeatable evaluation: runs every check end to end and writes the results
into EVALUATION.md (between the AUTO-EVAL markers).

    docker compose up -d db
    python -m scripts.run_eval

Uses a scratch database (EVAL_DATABASE_URL, default: the local docker
Postgres, database "desk_eval"), which it wipes first. The language model
and vision are OFF so the run is deterministic and needs no network; the
model path is checked on the live demo (see EVALUATION.md).
"""

import os
import sys
import time
from pathlib import Path

EVAL_URL = os.environ.get("EVAL_DATABASE_URL", "postgresql://desk:desk@localhost:5433/desk_eval")
os.environ["DATABASE_URL"] = EVAL_URL
os.environ["RUN_WORKER"] = "false"
os.environ["RETRY_BASE_SECONDS"] = "0"
os.environ["LLM_ENABLED"] = "false"
os.environ["VISION_ENABLED"] = "false"
if os.name == "nt" and "TESSERACT_CMD" not in os.environ:
    os.environ["TESSERACT_CMD"] = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

import psycopg  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import connection, init_pool  # noqa: E402
from app.migrate import run_migrations  # noqa: E402
from app.search.cache import evidence_cache  # noqa: E402
from app.worker.runner import run_until_empty  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures" / "UBI_SDE_Dense_Demo_Fixtures"
PASSWORD = "eval-password-123"
RESULTS = []


def record(check, input_, expected, observed, passed, note=""):
    RESULTS.append({"check": check, "input": input_, "expected": expected, "observed": observed,
                    "passed": passed, "note": note})
    print(("PASS " if passed else "FAIL ") + check + " :: " + observed)


def fresh_database():
    admin_url = EVAL_URL.rsplit("/", 1)[0] + "/desk"
    name = EVAL_URL.rsplit("/", 1)[1]
    with psycopg.connect(admin_url, autocommit=True) as conn:
        exists = conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
        if not exists:
            conn.execute(f'CREATE DATABASE "{name}"')
    with psycopg.connect(EVAL_URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    run_migrations(EVAL_URL)
    init_pool(EVAL_URL)


def client_for(app, email):
    client = TestClient(app)
    client.__enter__()
    response = client.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client


def upload(client, base, *paths, simulate=False, names=None):
    files = []
    for index, path in enumerate(paths):
        name = names[index] if names else Path(path).name
        files.append(("files", (name, (FIXTURES / path).read_bytes())))
    response = client.post(f"{base}/documents", files=files,
                           data={"simulate_transient_failure": "true" if simulate else "false"})
    return response.json()["results"]


def export(client, base, document_id):
    return client.get(f"{base}/documents/{document_id}/export").json()


def ask(client, base, question, **extra):
    return client.post(f"{base}/chat", json={"question": question, **extra}).json()


def main():
    started = time.time()
    fresh_database()
    from scripts.seed import seed
    ids = seed(PASSWORD, with_fixtures=False)
    from app.main import app

    firm = ids["Ledgerline Associates"]
    base = {name: f"/api/firms/{firm['firm_id']}/clients/{cid}" for name, cid in firm["clients"].items()}
    lab_firm = ids["Northpeak Tax Partners"]
    lab = f"/api/firms/{lab_firm['firm_id']}/clients/{lab_firm['clients']['OCR and Recovery Lab']}"
    owner = client_for(app, "owner@ledgerline.demo")
    northpeak = client_for(app, "owner@northpeak.demo")

    # ---------------------------------------------------------- extraction
    [text_invoice] = upload(northpeak, lab, "04_OCR_And_Recovery/01_text_invoice.pdf")
    [scanned] = upload(northpeak, lab, "04_OCR_And_Recovery/03_scanned_invoice.png")
    [rotated] = upload(northpeak, lab, "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg")
    run_until_empty()

    data = export(northpeak, lab, text_invoice["document_id"])["extraction"]
    invoice = data["invoice"]
    rows = [(r["description"], r["quantity"], r["unit_price"], r["amount"]) for r in invoice["line_items"]]
    mismatches = [w for w in data["warnings"] if w["type"] == "total_mismatch"]
    record("1. Text invoice: rows and total", "04_OCR_And_Recovery/01_text_invoice.pdf",
           "3 rows (Dock labels 3 x 1,240.00 = 3,720.00; Cable trays 7 x 850.00; Safety tags 6 x 320.00); "
           "total 11,890.00; no mismatch (11,590.00 + 300.00 handling)",
           f"{len(rows)} rows {rows}; total {invoice['total']['value']} on page {invoice['total']['page']}; "
           f"invoice no {invoice['invoice_number']['value']}; mismatch warnings: {len(mismatches)}",
           len(rows) == 3 and rows[0] == ("Dock labels", 3, 1240.0, 3720.0) and invoice["total"]["value"] == 11890.0
           and not mismatches)

    data = export(northpeak, lab, scanned["document_id"])["extraction"]
    flags = data["review_flags"]
    mismatch = [w for w in data["warnings"] if w["type"] == "total_mismatch"]
    record("2. Scanned invoice: rows, printed total, handwritten note flagged",
           "04_OCR_And_Recovery/03_scanned_invoice.png",
           "3 rows summing to 3,240.00; printed total 3,250.00 reported as a mismatch (not corrected); "
           "handwritten 'Recheck freight' + scribble flagged for review, not guessed",
           f"{len(data['invoice']['line_items'])} rows; total {data['invoice']['total']['value']} (source "
           f"{data['invoice']['total']['source']}); warning: {mismatch[0]['message'] if mismatch else 'none'}; "
           f"flags: {[(f['type'], f['ocr_text'], f['needs_review']) for f in flags]}",
           len(data["invoice"]["line_items"]) == 3 and bool(mismatch) and any(f["needs_review"] for f in flags),
           "With the vision model on (live demo), the handwriting is re-read; illegible marks stay flagged.")

    page = export(northpeak, lab, rotated["document_id"])
    record("3. Rotated photo is turned upright before OCR",
           "04_OCR_And_Recovery/timber_invoice_handwritten_rotated.jpg",
           "page rotated by ~90 degrees (+ small deskew); 16 table rows read",
           f"rotation applied {page['pages'][0]['rotation']} degrees; "
           f"{len(page['extraction']['invoice']['line_items'])} rows",
           round(page["pages"][0]["rotation"] / 90) % 4 in (1, 3)
           and len(page["extraction"]["invoice"]["line_items"]) == 16)

    juniper_results = upload(owner, base["Juniper Transit"], "01_Juniper_Transit/01_steel_tax_invoice.pdf",
                             "01_Juniper_Transit/02_timber_handwritten_scan.pdf",
                             "01_Juniper_Transit/03_safety_footwear_invoice.pdf")
    run_until_empty()
    timber = export(owner, base["Juniper Transit"], juniper_results[1]["document_id"])["extraction"]
    mismatch = [w for w in timber["warnings"] if w["type"] == "total_mismatch"]
    seller = next(p for p in timber["parties"] if p["role"] == "seller")
    record("4. Timber scan: reconciliation discrepancy reported",
           "01_Juniper_Transit/02_timber_handwritten_scan.pdf (image-only, 2 pages)",
           "24 rows over 2 pages; rows = net taxable 232,036.00; 232,036.00 + IGST 41,766.48 = 273,802.48 "
           "but 273,877.48 printed -> warning, difference 75.00, page 2",
           f"{len(timber['invoice']['line_items'])} rows; "
           + (f"{mismatch[0]['message']} (page {mismatch[0]['page']})" if mismatch else "no warning"),
           bool(mismatch) and mismatch[0]["details"]["difference"] == 75.0 and mismatch[0]["page"] == 2)
    record("5. Scanned GSTIN: misread is flagged, never silently corrected",
           "01_Juniper_Transit/02_timber_handwritten_scan.pdf, supplier GSTIN",
           "OCR reading kept as printed with format_valid=false and a 'gstin_unverified' review flag "
           "(vision off); with vision on, re-read as 05DEMOX0205T1ZX with source=vision",
           f"GSTIN value '{seller['gstin']['value']}', format_valid={seller['gstin']['format_valid']}, "
           f"flags: {sorted({f['type'] for f in timber['review_flags']})}",
           (seller["gstin"]["format_valid"] is False
            and any(f["type"] == "gstin_unverified" for f in timber["review_flags"]))
           or seller["gstin"]["value"] == "05DEMOX0205T1ZX",
           "Tesseract reads the leading '05' as 'OS'. The live demo uses the vision re-read.")

    # ------------------------------------------------------------ retrieval
    cedar = base["Cedar Fulfilment"]
    upload(owner, cedar, "03_Cedar_Fulfilment/01_cold_chain_service_notice.pdf",
           "03_Cedar_Fulfilment/02_vendor_agreement_24_pages.pdf")
    run_until_empty()
    question = "What is the claim deadline for a delayed temperature-controlled shipment?"
    answer = ask(owner, cedar, question)
    first = answer["citations"][0]
    overridden = [c for c in answer["citations"] if c["relation"] == "overridden_by"]
    record("6. Buried clause found on the right page, with the clause it overrides",
           f"Cedar Fulfilment: '{question}'",
           "Top citation: agreement page 13, section 13.2, 14 calendar days; Section 01 (page 1, 30 days) "
           "shown as overridden, not hidden",
           f"top: {first['filename']} p{first['page']} '{first['section']}' -> \"{first['passage'][:110]}...\"; "
           f"overridden: {[(c['page'], c['passage'][:60]) for c in overridden]}",
           first["page"] == 13 and "14" in first["passage"] and bool(overridden) and overridden[0]["page"] == 1)

    unanswerable = "What is the penalty for cancelling the agreement early?"
    answer = ask(owner, cedar, unanswerable)
    record("7. Unanswerable question returns 'Not found'", f"Cedar Fulfilment: '{unanswerable}'",
           "\"Not found in the indexed documents.\" with no citations",
           f"found={answer['found']} answer=\"{answer['answer']}\" citations={len(answer['citations'])} "
           f"mode={answer['mode']}",
           answer["found"] is False and answer["answer"] == "Not found in the indexed documents.")

    meridian = base["Meridian Venue Works"]
    upload(owner, meridian, "02_Meridian_Venue_Works/01_steel_distributor_invoice.pdf",
           "02_Meridian_Venue_Works/02_credit_note_with_original_reference.pdf",
           "02_Meridian_Venue_Works/03_manufacturer_registration_scan.pdf")
    run_until_empty()
    steel_q = "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?"
    juniper_answer = ask(owner, base["Juniper Transit"], steel_q)
    meridian_answer = ask(owner, meridian, steel_q)

    def parties(answer_):
        return [c["passage"][:95] for c in answer_["citations"] if c["kind"] == "party"]

    j_text = " ".join(c["passage"] for c in juniper_answer["citations"])
    m_text = " ".join(c["passage"] for c in meridian_answer["citations"])
    record("8. Same steel question, different workspaces, different answers",
           f"'{steel_q}' asked in Juniper Transit and in Meridian Venue Works (separate sessions)",
           "Juniper: Northforge Steelworks is seller and manufacturer. Meridian: seller Rivetlane Metals "
           "Distribution (05DEMOX0071R1ZX), manufacturer Arcbeam Rolling Works, whose GSTIN comes only from "
           "the registration scan; no Juniper evidence in Meridian and vice versa",
           f"Juniper party evidence: {parties(juniper_answer)} | Meridian party evidence: {parties(meridian_answer)}",
           "Northforge" in j_text and "Rivetlane" not in j_text and "Rivetlane" in m_text and "Arcbeam" in m_text
           and "Northforge" not in m_text and juniper_answer["session_id"] != meridian_answer["session_id"],
           "Answers are extractive in this run; the live demo shows the model's wording.")

    credit_q = "Is there a credit note against invoice RM-071?"
    evidence = ask(owner, meridian, credit_q)
    linked = [(c["filename"], c["relation"]) for c in evidence["citations"] if c["relation"]]
    record("9. Credit note shown together with the invoice it amends", f"Meridian: '{credit_q}'",
           "credit note CN-RM-071 and original invoice RM-071 both cited, linked by the printed reference",
           f"citations: {[(c['filename'], c['page'], c['relation']) for c in evidence['citations']]}",
           any(rel in ("original_of", "amends") for _, rel in linked)
           and {"01_steel_distributor_invoice.pdf", "02_credit_note_with_original_reference.pdf"}
           <= {c["filename"] for c in evidence["citations"]})

    # ------------------------------------------------------------- recovery
    juniper = base["Juniper Transit"]
    again = upload(owner, juniper, "01_Juniper_Transit/01_steel_tax_invoice.pdf", names=["renamed-copy.pdf"])[0]
    run_until_empty()
    hits = owner.post(f"{juniper}/search", json={"query": "Mild-steel flats 40 x 5 mm lot 07", "limit": 20}).json()
    row_hits = [h for h in hits["results"] if "lot 07" in h["text"] and h["kind"] == "table_row"
                and "NST-001" in h["text"]]
    record("10. Same bytes uploaded again: no duplicate document, no duplicate hit",
           "01_steel_tax_invoice.pdf uploaded a second time as 'renamed-copy.pdf'",
           "upload answers duplicate=true with the original document id; the row appears once in search",
           f"duplicate={again['duplicate']} same id={again['document_id'] == juniper_results[0]['document_id']}; "
           f"matching search hits: {len(row_hits)}",
           again["duplicate"] and again["document_id"] == juniper_results[0]["document_id"] and len(row_hits) == 1)

    bad, good = upload(northpeak, lab, "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf",
                       "04_OCR_And_Recovery/timber_invoice_handwritten_page.png")
    run_until_empty()
    bad_status = northpeak.get(f"{lab}/documents/{bad['document_id']}").json()
    good_status = northpeak.get(f"{lab}/documents/{good['document_id']}").json()
    record("11. Corrupted PDF fails at extraction without blocking other jobs",
           "corrupted_invoice_expected_failure.pdf (59 bytes) uploaded in the same batch as a PNG",
           "corrupted file: Failed, stage=extraction, 1 attempt (permanent error, no retries); PNG: Ready",
           f"corrupted: {bad_status['status']} at {bad_status['failed_stage']} after {bad_status['job']['attempts']} "
           f"attempt(s): {bad_status['error']}; other file: {good_status['status']}",
           bad_status["status"] == "failed" and bad_status["failed_stage"] == "extraction"
           and good_status["status"] == "ready")

    [flaky] = upload(owner, juniper, "04_OCR_And_Recovery/01_text_invoice.pdf", simulate=True)
    outcomes = run_until_empty()
    flaky_status = owner.get(f"{juniper}/documents/{flaky['document_id']}").json()
    record("12. Transient failure, then a successful bounded retry",
           "text invoice uploaded with 'simulate a transient indexing failure'",
           "extraction ok; indexing attempt 1 fails (transient) and is retried with backoff; attempt 2 succeeds",
           f"worker outcomes {outcomes}; final status {flaky_status['status']} after "
           f"{flaky_status['job']['attempts']} indexing attempts",
           outcomes == ["succeeded", "retry", "succeeded"] and flaky_status["status"] == "ready")

    # ---------------------------------------------------------------- cache
    evidence_cache.clear()
    cache_q = "What is the claim deadline for a delayed temperature-controlled shipment?"
    first = ask(owner, cedar, cache_q)
    second = ask(owner, cedar, cache_q)
    upload(owner, cedar, "03_Cedar_Fulfilment/03_mixed_packet_handwritten_receiving_log.pdf")
    during = ask(owner, cedar, cache_q)
    run_until_empty()
    after = ask(owner, cedar, cache_q)
    record("13. Repeat-query reuse, then invalidation when a new document is Ready",
           f"'{cache_q}' asked 4 times in Cedar; a new document uploaded between ask 2 and 3, Ready before ask 4",
           "miss, hit, hit (new document still processing: old evidence still complete), miss (index_version +1)",
           f"{first['cache']['status']}, {second['cache']['status']}, {during['cache']['status']}, "
           f"{after['cache']['status']}; index_version {first['cache']['index_version']} -> "
           f"{after['cache']['index_version']}",
           [first["cache"]["status"], second["cache"]["status"], during["cache"]["status"],
            after["cache"]["status"]] == ["miss", "hit", "hit", "miss"])

    # --------------------------------------------------------------- access
    juniper_link = f"{juniper}/documents/{juniper_results[0]['document_id']}/pages/1"
    meera = client_for(app, "meera@ledgerline.demo")
    asha = client_for(app, "asha@ledgerline.demo")
    codes = {
        "assigned accountant (asha)": asha.get(juniper_link).status_code,
        "unassigned member, same firm (meera)": meera.get(juniper_link).status_code,
        "member of another firm (Northpeak owner)": northpeak.get(juniper_link).status_code,
        "Northpeak owner, own firm id + Juniper client id": northpeak.get(
            f"/api/firms/{lab_firm['firm_id']}/clients/{firm['clients']['Juniper Transit']}/documents").status_code,
    }
    record("14. Client link denied across firms and to unassigned members",
           "citation link to a Juniper Transit page, opened by 4 different users",
           "assigned 200; unassigned member of the same firm 403; other firm 404 (existence not revealed)",
           "; ".join(f"{who}: {code}" for who, code in codes.items()),
           list(codes.values()) == [200, 403, 404, 404])

    with connection() as conn:
        with_chunks = conn.execute("SELECT count(DISTINCT document_id) AS n FROM chunks").fetchone()["n"]
    print(f"\n{sum(r['passed'] for r in RESULTS)}/{len(RESULTS)} passed in {time.time() - started:.0f}s; "
          f"{with_chunks} documents indexed")
    write_markdown(time.time() - started)
    return 0 if all(r["passed"] for r in RESULTS) else 1


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def write_markdown(seconds: float) -> None:
    path = ROOT / "EVALUATION.md"
    lines = [
        "<!-- AUTO-EVAL:START (generated by `python -m scripts.run_eval`; do not edit by hand) -->",
        f"**Result: {sum(r['passed'] for r in RESULTS)} of {len(RESULTS)} checks passed** "
        f"(fresh database, model and vision off, {seconds:.0f} s).",
        "",
        "| # | Check | Input | Expected | Observed | Result | Note |",
        "|---|---|---|---|---|---|---|",
    ]
    for index, row in enumerate(RESULTS, start=1):
        check = row["check"].split(". ", 1)[1]
        lines.append(f"| {index} | {_cell(check)} | {_cell(row['input'])} | {_cell(row['expected'])} | "
                     f"{_cell(row['observed'])} | {'PASS' if row['passed'] else '**FAIL**'} | {_cell(row['note'])} |")
    lines.append("<!-- AUTO-EVAL:END -->")
    block = "\n".join(lines)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if "<!-- AUTO-EVAL:START" in text:
        head = text.split("<!-- AUTO-EVAL:START")[0]
        tail = text.split("<!-- AUTO-EVAL:END -->", 1)[1]
        text = head + block + tail
    else:
        text = text + "\n" + block + "\n"
    path.write_text(text, encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
