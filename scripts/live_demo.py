"""Run the brief's "What to demonstrate" points 1-5 against a deployed instance.

    DEMO_PASSWORD=... python -m scripts.live_demo https://practice-desk-xxxx.onrender.com

Uses the seeded demo accounts. Uploads go to the demo workspaces (re-running
is safe: identical files are deduplicated). Prints a report; the model and
vision are whatever the deployment has configured (on, for the live demo).
"""

import json
import os
import sys
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures" / "UBI_SDE_Dense_Demo_Fixtures"
LOG = []


def say(text=""):
    print(text, flush=True)
    LOG.append(text)


class User:
    def __init__(self, base, email):
        self.email = email
        self.http = httpx.Client(base_url=base, timeout=180)
        response = self.http.post("/api/auth/login", json={"email": email, "password": os.environ["DEMO_PASSWORD"]})
        response.raise_for_status()
        self.me = self.http.get("/api/auth/me").json()

    def workspace(self, firm_name, client_name):
        for firm in self.me["firms"]:
            if firm["firm_name"] == firm_name:
                for client in firm["clients"]:
                    if client["name"] == client_name:
                        return f"/api/firms/{firm['firm_id']}/clients/{client['client_id']}"
        return None

    def upload(self, ws, *paths, simulate=False):
        files = [("files", (Path(p).name, (FIXTURES / p).read_bytes())) for p in paths]
        response = self.http.post(f"{ws}/documents", files=files,
                                  data={"simulate_transient_failure": "true" if simulate else "false"})
        return response.json()["results"]

    def wait(self, ws, document_id, timeout=900, show=True):
        seen = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            status = self.http.get(f"{ws}/documents/{document_id}").json()
            label = status["status"] + (f"/{status['job']['stage']}#{status['job']['attempts']}"
                                        if status["status"] == "processing" else "")
            if not seen or seen[-1] != label:
                seen.append(label)
            if status["status"] in ("ready", "failed"):
                break
            time.sleep(4)
        if show:
            say(f"    status transitions: {' -> '.join(seen)}")
        return status

    def ask(self, ws, question, **extra):
        started = time.time()
        answer = self.http.post(f"{ws}/chat", json={"question": question, **extra}).json()
        answer["_seconds"] = round(time.time() - started, 1)
        return answer


def show_answer(answer, max_citations=6):
    say(f"    [{answer.get('mode')}, found={answer.get('found')}, cache={answer.get('cache', {}).get('status')}"
        f"{' +answer reused' if answer.get('cache', {}).get('answer_reused') else ''}, {answer['_seconds']} s]")
    for line in answer["answer"].splitlines():
        say(f"    > {line}")
    for conflict in answer.get("conflicts", []):
        say(f"    conflict {conflict['passages']}: {conflict['explanation'][:200]}")
    for citation in answer.get("citations", [])[:max_citations]:
        say(f"    [{citation['id']}] {citation['filename']} p{citation['page']}"
            f"{' (' + citation['relation'] + ')' if citation['relation'] else ''} | {(citation['section'] or '')[:60]}"
            f" | \"{citation['passage'][:140]}\"")


def main(base):
    keep_awake = threading.Event()

    def ping():
        while not keep_awake.wait(60):
            try:
                httpx.get(base + "/healthz", timeout=60)
            except httpx.HTTPError:
                pass
    threading.Thread(target=ping, daemon=True).start()

    say(f"Live demo against {base} — version {httpx.get(base + '/healthz', timeout=120).json()['version']}")
    owner = User(base, "owner@ledgerline.demo")
    asha = User(base, "asha@ledgerline.demo")       # assigned: Juniper, Cedar
    ravi = User(base, "ravi@ledgerline.demo")       # assigned: Meridian
    meera = User(base, "meera@ledgerline.demo")     # same firm, unassigned
    northpeak = User(base, "owner@northpeak.demo")  # other firm
    juniper = asha.workspace("Ledgerline Associates", "Juniper Transit")
    cedar = asha.workspace("Ledgerline Associates", "Cedar Fulfilment")
    meridian = ravi.workspace("Ledgerline Associates", "Meridian Venue Works")
    lab = northpeak.workspace("Northpeak Tax Partners", "OCR and Recovery Lab")

    # ---------------------------------------------------------------- 1
    say("\n=== 1. Text invoice + scanned invoice: rows, total, handwritten note ===")
    say("  Uploading the text invoice and the scanned PNG to Juniper Transit (new there):")
    text_doc, scan_doc = asha.upload(juniper, "04_OCR_And_Recovery/01_text_invoice.pdf",
                                     "04_OCR_And_Recovery/03_scanned_invoice.png")
    say(f"    accepted at once: {text_doc['filename']} -> {text_doc['document_id'][:8]} ({text_doc['status']}, "
        f"duplicate={text_doc['duplicate']}); {scan_doc['filename']} -> {scan_doc['document_id'][:8]} "
        f"({scan_doc['status']}, duplicate={scan_doc['duplicate']})")

    # ---------------------------------------------------------------- 3 (while 1 is processing)
    say("\n=== 3. Querying an indexed document while the new uploads are processing ===")
    during = asha.ask(juniper, "What GSTIN is listed for the timber supplier?")
    scan_url = f"{juniper}/documents/{scan_doc['document_id']}"
    scan_state = asha.http.get(scan_url).json()["status"]
    say(f"  Asked in Juniper while {scan_doc['filename']} is {scan_state}:")
    show_answer(during)

    say("\n  Waiting for the uploads:")
    asha.wait(juniper, text_doc["document_id"])
    scan_status = asha.wait(juniper, scan_doc["document_id"])
    for document in (text_doc, scan_doc):
        data = asha.http.get(f"{juniper}/documents/{document['document_id']}/export").json()
        invoice = data["extraction"]["invoice"]
        say(f"  {document['filename']} ({data['pages'][0]['source']}):")
        for item in invoice["line_items"]:
            say(f"    row p{item['page']} {item['description']!r} qty={item['quantity']} unit_price={item['unit_price']} "
                f"amount={item['amount']} source={item['source']} bbox={item['bbox']}")
        total = invoice["total"]
        say(f"    printed total {total['value']} (page {total['page']}, \"{total['anchor']}\")")
        for warning in data["extraction"]["warnings"]:
            say(f"    WARNING {warning['type']}: {warning['message']}")
        for flag in data["extraction"]["review_flags"]:
            say(f"    FLAG {flag['type']} needs_review={flag['needs_review']} OCR=\"{flag['ocr_text']}\" "
                f"vision=\"{flag['vision_text']}\" {flag['vision_error'] or ''}")

    say("\n  New document searchable after processing:")
    show_answer(asha.ask(juniper, "What is the printed total on the Quartz Paper Co. invoice and does it match the rows?"))

    say("\n  Duplicate upload (same bytes, again):")
    [again] = asha.upload(juniper, "04_OCR_And_Recovery/03_scanned_invoice.png")
    say(f"    duplicate={again['duplicate']} same id={again['document_id'] == scan_doc['document_id']}")
    hits = asha.http.post(f"{juniper}/search", json={"query": "Receipt rolls 12 180.00", "limit": 20}).json()["results"]
    rows = [h for h in hits if "Receipt rolls" in h["text"] and h["kind"] == "table_row"]
    say(f"    search hits for the 'Receipt rolls' row: {len(rows)} (from {set(h['filename'] for h in rows)})")

    say("\n  Bad file in the same batch as a good file (Cedar):")
    bad, good = asha.upload(cedar, "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf",
                            "04_OCR_And_Recovery/01_text_invoice.pdf")
    bad_status = asha.wait(cedar, bad["document_id"])
    good_status = asha.wait(cedar, good["document_id"])
    say(f"    corrupted: {bad_status['status']} at {bad_status['failed_stage']} after {bad_status['job']['attempts']} "
        f"attempt(s): {bad_status['error']}")
    say(f"    other file: {good_status['status']}")

    say("\n  Transient failure then retry (simulated, Meridian):")
    [flaky] = ravi.upload(meridian, "04_OCR_And_Recovery/01_text_invoice.pdf", simulate=True)
    flaky_status = ravi.wait(meridian, flaky["document_id"])
    say(f"    final: {flaky_status['status']} after {flaky_status['job']['attempts']} indexing attempts "
        f"(duplicate={flaky['duplicate']})")

    # ---------------------------------------------------------------- 2
    say("\n=== 2. Long agreement: buried clause, and a question left unanswered ===")
    deadline_q = "What is the claim deadline for a delayed temperature-controlled shipment? Does the service notice state a different deadline, or does the agreement supply it?"
    first = asha.ask(cedar, deadline_q)
    show_answer(first)
    say("  Same question again (reuse):")
    show_answer(asha.ask(cedar, deadline_q), max_citations=0)
    say("  Unanswerable:")
    show_answer(asha.ask(cedar, "What is the penalty for cancelling the agreement early?"))

    # ---------------------------------------------------------------- 5
    say("\n=== 5. Two firms, steel question in two workspaces, denials, cross-firm processing ===")
    say("  Northpeak (other firm) starts an upload; Ledgerline queries meanwhile:")
    [np_upload] = northpeak.upload(lab, "01_Juniper_Transit/02_timber_handwritten_scan.pdf")
    steel_q = "Who supplied our steel, who manufactured it, and what GSTIN belongs to the manufacturer?"
    juniper_answer = asha.ask(juniper, steel_q)
    np_state = northpeak.http.get(f"{lab}/documents/{np_upload['document_id']}").json()["status"]
    meridian_answer = ravi.ask(meridian, steel_q)
    say(f"  (Northpeak upload status while Ledgerline asked: {np_state})")
    say("  Juniper Transit, asked by asha (own session):")
    show_answer(juniper_answer)
    say("  Meridian Venue Works, asked by ravi (own session):")
    show_answer(meridian_answer)
    say("  Juniper: who supplied steel, timber and safety shoes?")
    show_answer(asha.ask(juniper, "Who supplied our steel stock, timber and safety shoes? What GSTIN is listed for the timber supplier?"))

    say("\n  Client link denial:")
    docs = asha.http.get(f"{juniper}/documents").json()
    link = f"{juniper}/documents/{docs[-1]['document_id']}/pages/1"
    for user, who in ((asha, "assigned accountant"), (meera, "unassigned member of the same firm"),
                      (northpeak, "member of another firm")):
        say(f"    {who} ({user.email}): HTTP {user.http.get(link).status_code}")
    say(f"    meera's chat in Juniper: HTTP {meera.http.post(f'{juniper}/chat', json={'question': 'x'}).status_code}")
    say(f"    asha's session reused in Meridian: HTTP "
        f"{asha.http.post(f'{meridian}/chat', json={'question': 'x', 'session_id': juniper_answer['session_id']}).status_code}")

    say("\n  Northpeak upload finishes:")
    northpeak.wait(lab, np_upload["document_id"], timeout=1200)

    say("\n=== Metrics ===")
    say(json.dumps(owner.http.get("/api/metrics").json(), indent=1))
    keep_awake.set()
    out = ROOT / "live_demo_transcript.txt"
    out.write_text("\n".join(LOG), encoding="utf-8")
    say(f"\nTranscript written to {out.name}")


if __name__ == "__main__":
    main(sys.argv[1].rstrip("/"))
