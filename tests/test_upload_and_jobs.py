"""Upload validation, deduplication, job state machine and recovery."""

from app.db import connection
from app.worker.queue import claim_next_job
from app.worker.runner import run_until_empty
from tests.conftest import fixture_bytes, login

FIRM_A = "Ledgerline Associates"
FIRM_B = "Northpeak Tax Partners"
TEXT_INVOICE = "04_OCR_And_Recovery/01_text_invoice.pdf"
CORRUPTED = "04_OCR_And_Recovery/corrupted_invoice_expected_failure.pdf"
SCANNED_PNG = "04_OCR_And_Recovery/03_scanned_invoice.png"


def _upload(client, firm_id, client_id, *files, simulate=False):
    payload = [("files", (name, data, "application/octet-stream")) for name, data in files]
    response = client.post(
        f"/api/firms/{firm_id}/clients/{client_id}/documents",
        files=payload,
        data={"simulate_transient_failure": "true" if simulate else "false"},
    )
    assert response.status_code == 202, response.text
    return response.json()["results"]


def _status(client, firm_id, client_id, document_id):
    return client.get(f"/api/firms/{firm_id}/clients/{client_id}/documents/{document_id}").json()


def _workspace(seeded, firm=FIRM_A, client="Juniper Transit"):
    return seeded[firm]["firm_id"], seeded[firm]["clients"][client]


def test_upload_returns_id_at_once_then_goes_queued_to_ready(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")

    [result] = _upload(owner, firm_id, client_id, ("invoice.pdf", fixture_bytes(TEXT_INVOICE)))
    assert result["accepted"] and result["status"] == "queued" and not result["duplicate"]
    document_id = result["document_id"]
    assert _status(owner, firm_id, client_id, document_id)["status"] == "queued"

    run_until_empty()
    status = _status(owner, firm_id, client_id, document_id)
    assert status["status"] == "ready"
    assert status["page_count"] == 1
    assert status["job"]["status"] == "succeeded"


def test_same_bytes_are_deduplicated_but_same_name_different_bytes_is_new(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    invoice = fixture_bytes(TEXT_INVOICE)

    [first] = _upload(owner, firm_id, client_id, ("invoice.pdf", invoice))
    [again] = _upload(owner, firm_id, client_id, ("renamed-copy.pdf", invoice))
    [different] = _upload(owner, firm_id, client_id, ("invoice.pdf", fixture_bytes(SCANNED_PNG)))

    assert again["duplicate"] is True
    assert again["document_id"] == first["document_id"]
    assert different["duplicate"] is False
    assert different["document_id"] != first["document_id"]
    assert len(owner.get(f"/api/firms/{firm_id}/clients/{client_id}/documents").json()) == 2

    # The same bytes in ANOTHER workspace are a separate document there.
    _, meridian_id = _workspace(seeded, client="Meridian Venue Works")
    [elsewhere] = _upload(owner, firm_id, meridian_id, ("invoice.pdf", invoice))
    assert elsewhere["duplicate"] is False


def test_unsupported_and_empty_files_are_rejected_clearly(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    results = _upload(owner, firm_id, client_id,
                      ("notes.txt", b"hello, plain text"),
                      ("empty.pdf", b""),
                      ("fake.pdf", b"MZ\x90\x00 an exe renamed to pdf"),
                      ("good.pdf", fixture_bytes(TEXT_INVOICE)))
    assert [r["accepted"] for r in results] == [False, False, False, True]
    assert "Unsupported file type" in results[0]["error"]
    assert results[0]["http_status"] == 415


def test_corrupted_pdf_fails_at_extraction_without_blocking_others(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    bad, good = _upload(owner, firm_id, client_id,
                        ("broken.pdf", fixture_bytes(CORRUPTED)),
                        ("invoice.pdf", fixture_bytes(TEXT_INVOICE)))
    assert bad["accepted"]   # looks like a PDF; the parser decides later

    run_until_empty()
    bad_status = _status(owner, firm_id, client_id, bad["document_id"])
    good_status = _status(owner, firm_id, client_id, good["document_id"])
    assert bad_status["status"] == "failed"
    assert bad_status["failed_stage"] == "extraction"
    assert bad_status["job"]["attempts"] == 1          # permanent: no pointless retries
    assert "Could not open PDF" in bad_status["error"]
    assert good_status["status"] == "ready"


def test_transient_failure_is_retried_then_succeeds(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    [result] = _upload(owner, firm_id, client_id, ("invoice.pdf", fixture_bytes(TEXT_INVOICE)),
                       simulate=True)

    outcomes = run_until_empty()
    # extraction ok, indexing attempt 1 fails (simulated), attempt 2 succeeds
    assert outcomes == ["succeeded", "retry", "succeeded"]
    status = _status(owner, firm_id, client_id, result["document_id"])
    assert status["status"] == "ready"
    assert status["job"]["attempts"] == 2

    with connection() as conn:
        timings = conn.execute(
            "SELECT stage, outcome FROM stage_timings ORDER BY id"
        ).fetchall()
    assert [(t["stage"], t["outcome"]) for t in timings] == [
        ("extraction", "succeeded"), ("indexing", "retry"), ("indexing", "succeeded")]


def test_retries_are_bounded(seeded, make_client, monkeypatch):
    """A step that always fails transiently stops after max_attempts."""
    from app.pipeline import stages
    from app.pipeline.errors import TransientError

    def always_fails(conn, job):
        raise TransientError("model endpoint returned 503")

    monkeypatch.setattr(stages, "compute_indexing", always_fails)
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    [result] = _upload(owner, firm_id, client_id, ("invoice.pdf", fixture_bytes(TEXT_INVOICE)))

    outcomes = run_until_empty()
    assert outcomes == ["succeeded", "retry", "retry", "failed"]
    status = _status(owner, firm_id, client_id, result["document_id"])
    assert status["status"] == "failed"
    assert status["failed_stage"] == "indexing"

    # A manual retry re-queues it; this time the step works.
    monkeypatch.undo()
    assert owner.post(f"/api/firms/{firm_id}/clients/{client_id}/documents/"
                      f"{result['document_id']}/retry").status_code == 200
    run_until_empty()
    assert _status(owner, firm_id, client_id, result["document_id"])["status"] == "ready"


def test_rerunning_a_stage_does_not_duplicate_output(seeded, make_client):
    """Simulate a crash after output was written but before the job moved on:
    the stage runs again and the page rows are replaced, not appended."""
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    [result] = _upload(owner, firm_id, client_id, ("invoice.pdf", fixture_bytes(TEXT_INVOICE)))
    run_until_empty()

    with connection() as conn:
        conn.execute(
            "UPDATE jobs SET stage = 'extraction', status = 'queued', attempts = 0 "
            "WHERE document_id = %s", (result["document_id"],))
    run_until_empty()
    with connection() as conn:
        pages = conn.execute("SELECT count(*) AS n FROM pages WHERE document_id = %s",
                             (result["document_id"],)).fetchone()["n"]
    assert pages == 1


def test_expired_lease_is_reclaimed_after_a_crash(seeded, make_client):
    """A worker claims a job and dies. After the lease expires another worker
    picks it up, and the dead worker's late write is ignored (fencing)."""
    from app.worker.queue import advance_stage

    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    _upload(owner, firm_id, client_id, ("invoice.pdf", fixture_bytes(TEXT_INVOICE)))

    with connection() as conn:
        crashed = claim_next_job(conn, firm_concurrency_cap=1, lease_seconds=600)
        assert claim_next_job(conn, 1, 600) is None          # lease still held
        conn.execute("UPDATE jobs SET locked_until = now() - interval '1 second'")
        reclaimed = claim_next_job(conn, 1, 600)
    assert reclaimed.job_id == crashed.job_id
    assert reclaimed.attempts == crashed.attempts + 1

    with connection() as conn:
        assert advance_stage(conn, crashed) is False          # stale worker is fenced off


def test_per_firm_cap_lets_another_firm_go_first(seeded, make_client):
    """Firm A has a running job and more queued. Firm B's job is claimed next,
    instead of waiting behind Firm A's backlog."""
    firm_a, juniper = _workspace(seeded)
    firm_b, lab = _workspace(seeded, firm=FIRM_B, client="OCR and Recovery Lab")
    owner_a = login(make_client(), "owner@ledgerline.demo")
    owner_b = login(make_client(), "owner@northpeak.demo")

    _upload(owner_a, firm_a, juniper, ("a1.pdf", fixture_bytes(TEXT_INVOICE)),
            ("a2.png", fixture_bytes(SCANNED_PNG)))
    _upload(owner_b, firm_b, lab, ("b1.pdf", fixture_bytes(TEXT_INVOICE)))

    with connection() as conn:
        first = claim_next_job(conn, firm_concurrency_cap=1, lease_seconds=600)
        second = claim_next_job(conn, firm_concurrency_cap=1, lease_seconds=600)
        third = claim_next_job(conn, firm_concurrency_cap=1, lease_seconds=600)
    assert {first.firm_id, second.firm_id} == {firm_a, firm_b}
    assert third is None   # Firm A is at its cap, Firm B has nothing else queued


def test_json_export_has_transcription_fields_rows_and_sources(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    [result] = _upload(owner, firm_id, client_id, ("invoice.pdf", fixture_bytes(TEXT_INVOICE)))
    run_until_empty()

    export = owner.get(f"/api/firms/{firm_id}/clients/{client_id}/documents/"
                       f"{result['document_id']}/export")
    assert export.status_code == 200
    body = export.json()
    assert body["pages"][0]["page_no"] == 1
    assert "Dock labels | 3 | 1,240.00 | 3,720.00" in body["pages"][0]["transcription"]
    invoice = body["extraction"]["invoice"]
    assert invoice["total"]["value"] == 11890.0
    assert invoice["total"]["document_id"] == result["document_id"]
    assert len(invoice["line_items"]) == 3 and len(invoice["line_items"][0]["bbox"]) == 4

    # Export is workspace-scoped like everything else.
    _, meridian_id = _workspace(seeded, client="Meridian Venue Works")
    assert owner.get(f"/api/firms/{firm_id}/clients/{meridian_id}/documents/"
                     f"{result['document_id']}/export").status_code == 404


def test_finishing_documents_comes_before_starting_new_ones(seeded, make_client):
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    _upload(owner, firm_id, client_id, ("a.pdf", fixture_bytes(TEXT_INVOICE)),
            ("b.png", fixture_bytes(SCANNED_PNG)))
    from app.worker.runner import run_once
    assert run_once() == "succeeded"                 # extraction of a.pdf
    with connection() as conn:
        next_job = claim_next_job(conn, firm_concurrency_cap=1, lease_seconds=60)
    assert next_job.stage == "indexing"              # finish a.pdf before starting b.png


def test_heartbeat_extends_the_lease_only_for_the_owner(seeded, make_client):
    from app.worker.queue import extend_lease
    firm_id, client_id = _workspace(seeded)
    owner = login(make_client(), "owner@ledgerline.demo")
    _upload(owner, firm_id, client_id, ("a.pdf", fixture_bytes(TEXT_INVOICE)))
    with connection() as conn:
        job = claim_next_job(conn, firm_concurrency_cap=1, lease_seconds=1)
        assert extend_lease(conn, job, 300) is True
        lease_left = conn.execute("SELECT locked_until - now() > interval '200 seconds' AS ok FROM jobs").fetchone()
        assert lease_left["ok"]
        conn.execute("UPDATE jobs SET attempts = attempts + 1")     # someone else re-claimed it
        assert extend_lease(conn, job, 300) is False
