"""Reuse of assembled evidence: hit on repeat, miss after a new document
becomes Ready, never across workspaces or scopes; TTL and size limits."""

from app.search.cache import TtlLruCache, cache_key, evidence_cache
from app.worker.runner import run_until_empty
from tests.conftest import fixture_bytes, login

FIRM = "Ledgerline Associates"
INVOICE = "04_OCR_And_Recovery/01_text_invoice.pdf"
QUESTION = "How many cable trays were invoiced?"


def _setup(seeded, make_client, client="Juniper Transit"):
    evidence_cache.clear()
    owner = login(make_client(), "owner@ledgerline.demo")
    firm_id, client_id = seeded[FIRM]["firm_id"], seeded[FIRM]["clients"][client]
    owner.post(f"/api/firms/{firm_id}/clients/{client_id}/documents",
               files=[("files", ("invoice.pdf", fixture_bytes(INVOICE)))])
    run_until_empty()
    return owner, firm_id, client_id


def _ask(owner, firm_id, client_id, question=QUESTION, **extra):
    response = owner.post(f"/api/firms/{firm_id}/clients/{client_id}/chat", json={"question": question, **extra})
    assert response.status_code == 200, response.text
    return response.json()


def test_repeat_question_is_a_hit_then_a_new_ready_document_makes_it_a_miss(seeded, make_client):
    owner, firm_id, client_id = _setup(seeded, make_client)
    first = _ask(owner, firm_id, client_id)
    again = _ask(owner, firm_id, client_id, question="  how many CABLE trays were invoiced ")
    assert first["cache"]["status"] == "miss"
    assert again["cache"]["status"] == "hit"
    assert again["cache"]["key"] == first["cache"]["key"]
    assert again["citations"] == first["citations"]

    # A new document becomes Ready -> index_version changes -> fresh evidence.
    owner.post(f"/api/firms/{firm_id}/clients/{client_id}/documents",
               files=[("files", ("footwear.pdf", fixture_bytes("01_Juniper_Transit/03_safety_footwear_invoice.pdf")))])
    stale_window = _ask(owner, firm_id, client_id)          # still processing: old evidence is still valid
    assert stale_window["cache"]["status"] == "hit"
    run_until_empty()
    after = _ask(owner, firm_id, client_id)
    assert after["cache"]["status"] == "miss"
    assert after["cache"]["index_version"] == first["cache"]["index_version"] + 1


def test_reuse_never_crosses_workspaces_or_scopes(seeded, make_client):
    owner, firm_id, juniper = _setup(seeded, make_client)
    _ask(owner, firm_id, juniper)
    meridian = seeded[FIRM]["clients"]["Meridian Venue Works"]
    other_workspace = _ask(owner, firm_id, meridian)
    assert other_workspace["cache"]["status"] == "miss"
    assert other_workspace["found"] is False         # nothing indexed there

    documents = owner.get(f"/api/firms/{firm_id}/clients/{juniper}/documents").json()
    one_document = _ask(owner, firm_id, juniper, document_id=documents[0]["document_id"])
    assert one_document["cache"]["status"] == "miss"  # different scope, different key
    bypass = _ask(owner, firm_id, juniper, no_cache=True)
    assert bypass["cache"]["status"] == "bypass"


def test_key_includes_every_part():
    base = cache_key("f", "c", "Q?", None, 3)
    assert cache_key("f", "c", "q", None, 3) == base               # normalised question
    assert cache_key("f2", "c", "Q?", None, 3) != base
    assert cache_key("f", "c2", "Q?", None, 3) != base
    assert cache_key("f", "c", "Q?", "doc-1", 3) != base
    assert cache_key("f", "c", "Q?", None, 4) != base


def test_ttl_and_size_limits():
    now = [1000.0]
    cache = TtlLruCache(max_entries=2, ttl_seconds=60, clock=lambda: now[0])
    cache.put("a", 1)
    cache.put("b", 2)
    assert cache.get("a")[0] == 1          # a is now most recently used
    cache.put("c", 3)                      # evicts b (least recently used)
    assert cache.get("b") is None
    now[0] += 61
    assert cache.get("a") is None          # expired


def test_metrics_report_queue_stage_and_query_signals(seeded, make_client):
    owner, firm_id, client_id = _setup(seeded, make_client)
    _ask(owner, firm_id, client_id)
    _ask(owner, firm_id, client_id)
    body = owner.get("/api/metrics").json()
    assert body["queue"]["depth"] == 0
    stages = {(s["stage"], s["outcome"]) for s in body["stage_latency_ms_24h"]}
    assert ("extraction", "succeeded") in stages and ("indexing", "succeeded") in stages
    assert body["cache"]["hit_ratio_24h"] == 0.5
    assert login(make_client(), "meera@ledgerline.demo").get("/api/metrics").status_code == 200
    assert make_client().get("/api/metrics").status_code == 401
