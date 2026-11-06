"""The six test invoices through the real API: upload -> LiteParse -> extraction (mock model) ->
Send to Cori -> review queue. Case 6 is an image-only scan and needs Tesseract (marker ``ocr``;
deselect with ``-m "not ocr"`` on a machine without eng.traineddata)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from cori.mockdata.invoices import generate

pytestmark = pytest.mark.integration
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}


@pytest.fixture(scope="module")
def run(tmp_path_factory, parser):
    """Upload the six invoices once for this module and send them to Cori; yields (client, results by case).
    Tests that change state (re-run, feedback) only add to it, so they can share the run."""
    from cori.api import main
    from cori.db import store
    from cori.mockdata.reference import seed
    from cori.parsing import parser as parser_module

    tmp_path = tmp_path_factory.mktemp("e2e")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CORI_DB_URL", f"sqlite:///{(tmp_path / 'cori.db').as_posix()}")
        mp.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
        mp.setenv("LLM_PROVIDER", "mock")
        mp.setattr(parser_module, "_parser", parser)  # in-process LiteParse instead of worker pools
        mp.setattr(main, "close_parser", lambda: None)
        store.dispose()
        seed()
        yield from _upload_and_review(main.app, tmp_path)
        store.dispose()


def _upload_and_review(app, tmp_path):
    rows = generate(tmp_path / "pdfs")
    with TestClient(app) as client:
        files = [("files", (r["file"], (tmp_path / "pdfs" / r["file"]).read_bytes(), "application/pdf")) for r in rows]
        up = client.post("/documents", data={"firm_id": "1"}, files=files)
        assert up.status_code == 201, up.text
        docs = up.json()["documents"]
        assert [d["status"] for d in docs] == ["EXTRACTED"] * 6, docs
        res = client.post("/cori/run", json={"document_ids": [d["document_id"] for d in docs]})
        assert res.status_code == 200, res.text
        results = res.json()["results"]
        assert not [r for r in results if "error" in r], results
        reviews = {}
        for row, doc, result in zip(rows, docs, results):
            review = client.get(f"/reviews/{result['review_id']}").json()
            reviews[row["case"]] = {"row": row, "doc": doc, "review": review, "pdf": tmp_path / "pdfs" / row["file"]}
        yield client, reviews


def top_severity(review):
    flags = review["flags"]
    return min((f["severity"] for f in flags), key=SEVERITY_RANK.get) if flags else None


@pytest.mark.parametrize("case", [1, 2, 3, 4, 5])
def test_text_layer_invoices_get_the_expected_decision(run, case):
    _, reviews = run
    r = reviews[case]
    row, review = r["row"], r["review"]
    assert review["decision"] == row["expected_decision"], review["reasons"]
    assert top_severity(review) == row["expected_severity"], review["flags"]
    assert [s["matter_number"] for s in review["splits"]] == row["expected_matters"]
    assert r["doc"]["ocr_used"] is False


def test_expected_flags_and_masking(run):
    _, reviews = run
    codes = {case: {f["code"] for f in r["review"]["flags"]} for case, r in reviews.items()}
    assert codes[1] == set()
    assert codes[2] == {"IBAN_NOT_ON_FILE", "SWIFT_CHANGED", "BANK_CHANGE_NOTICE"}
    assert codes[3] == {"DUPLICATE_INVOICE_NUMBER"}
    assert codes[4] == {"AMOUNT_SPIKE"}
    assert codes[5] == {"NEW_VENDOR"}
    iban_msg = next(f["message"] for f in reviews[2]["review"]["flags"] if f["code"] == "IBAN_NOT_ON_FILE")
    assert "GB71…3456" in iban_msg and "HRWT99007712" not in iban_msg


def test_splits_carry_fx_and_attorneys(run):
    _, reviews = run
    spike = reviews[4]["review"]  # EUR invoice split by line matter refs
    assert [(s["matter_number"], s["share"], s["amount"], s["fx_required"]) for s in spike["splits"]] == [
        ("1002-0002", "0.7647", "15830.00", True), ("1002-0001", "0.2353", "4870.00", False)]
    assert [a["name"] for a in spike["approvers"]] == ["Priya Lindqvist", "Daniel Reyes-Hart"]
    unknown = reviews[5]["review"]  # no vendor, but Your Ref names the matter
    assert [(s["matter_number"], s["share"], s["currency"], s["matter_currency"]) for s in unknown["splits"]] == [
        ("1003-0001", "1.0000", "SEK", "USD")]
    clean = reviews[1]["review"]
    assert clean["confidence"] == pytest.approx(17 / 18, abs=1e-4)  # historical split share


@pytest.mark.ocr
def test_scanned_invoice_runs_ocr(run):
    client, reviews = run
    r = reviews[6]
    doc = client.get(f"/documents/{r['doc']['document_id']}").json()
    assert doc["ocr_used"] is True
    assert doc["pages"][0]["needs_ocr"] is True and "scanned" in doc["pages"][0]["reasons"]
    assert doc["extracted"]["invoice_number"]["value"] == "AV-INV-0202"
    assert doc["extracted"]["total"]["value"] == r["row"]["total"]
    review = r["review"]
    # agreed rule: AUTO_APPROVE unless an OCR'd field is under 85%; then AP_REVIEW with only low-confidence reasons
    low = [f for f in doc["extracted"].values() if isinstance(f, dict) and f.get("value") is not None
           and f.get("confidence", 1) < 0.85]
    if low:
        assert review["decision"] == "AP_REVIEW"
        assert {x["code"] for x in review["reasons"]} == {"LOW_FIELD_CONFIDENCE"}
    else:
        assert review["decision"] == "AUTO_APPROVE"
    page = client.get(f"/documents/{r['doc']['document_id']}/pages/1")
    assert page.status_code == 200 and page.headers["content-type"] == "image/png"


def test_duplicate_upload_rerun_feedback_and_audit(run):
    client, reviews = run
    first = reviews[1]
    again = client.post("/documents", data={"firm_id": "1"},
                        files=[("files", ("renamed.pdf", first["pdf"].read_bytes(), "application/pdf"))])
    (dup,) = again.json()["documents"]
    assert dup["status"] == "DUPLICATE" and dup["document_id"] == first["doc"]["document_id"]

    not_pdf = client.post("/documents", data={"firm_id": "1"}, files=[("files", ("x.txt", b"hello", "text/plain"))])
    assert not_pdf.json()["documents"][0]["status"] == "REJECTED"

    doc_id = first["doc"]["document_id"]
    rerun = client.post("/cori/run", json={"document_ids": [doc_id]}).json()["results"][0]
    assert rerun["decision"] == "AUTO_APPROVE" and rerun["review_id"] != first["review"]["id"]
    queue = client.get("/reviews").json()["reviews"]
    assert len(queue) == 6  # latest review per document
    assert {r["decision"] for r in client.get("/reviews?decision=AUTO_APPROVE").json()["reviews"]} == {"AUTO_APPROVE"}

    fb = client.post(f"/reviews/{rerun['review_id']}/feedback",
                     json={"corrections": [{"field": "your_ref", "cori_value": "x", "ap_value": "y"}]})
    assert fb.status_code == 201
    assert client.get(f"/reviews/{rerun['review_id']}").json()["feedback"][0]["ap_value"] == "y"

    agents = {r["agent"] for r in client.get(f"/documents/{doc_id}/runs").json()["runs"]}
    assert {"parser", "extraction", "load_document", "resolve_vendor", "verify", "anomaly", "split", "decide",
            "save"} <= agents

    assert client.post("/cori/run", json={"document_ids": [9999]}).status_code == 404
    assert client.post("/documents", data={"firm_id": "42"},
                       files=[("files", ("a.pdf", b"%PDF-1.4", "application/pdf"))]).status_code == 404


def test_failed_document_can_be_retried(mock_db, tmp_path, parser, monkeypatch):
    from cori import service
    from cori.mockdata.invoices import mock_invoices, render_pdf

    inv = mock_invoices()[0]
    pdf = render_pdf(inv)
    monkeypatch.setenv("LLM_PROVIDER", "azure")  # not supported for extraction -> FAILED
    (failed,) = service.ingest([(inv.file, pdf)], 1, parser=parser)
    assert failed["status"] == "FAILED" and "not supported" in failed["error"]
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    retried = service.retry(failed["document_id"], parser=parser)
    assert retried["status"] == "EXTRACTED" and retried["document_id"] == failed["document_id"]
