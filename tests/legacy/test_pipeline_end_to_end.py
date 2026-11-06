"""Invoices sent with InvoicePipeline output, end to end through the HTTP API
(SQLite, mock LLM, no network). Uses its own database so the upload-path
tests in test_end_to_end.py are unaffected."""
from __future__ import annotations

import os

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def pipeline_api(tmp_path_factory):
    """API client on a fresh seeded DB, plus {file: payload} for the 14 samples."""
    tmp = tmp_path_factory.mktemp("cori_pipeline")
    keys = ("DB_BACKEND", "SQLITE_PATH", "UPLOAD_DIR", "LLM_PROVIDER")
    saved = {k: os.environ.get(k) for k in keys}
    os.environ.update(DB_BACKEND="sqlite", SQLITE_PATH=str(tmp / "cori_pipeline.db"), UPLOAD_DIR=str(tmp / "uploads"),
                      LLM_PROVIDER="mock")
    from fastapi.testclient import TestClient
    from cori.legacy.api.main import app
    from cori.legacy.demo import setup
    from cori.legacy.samples.pipeline_payloads import payloads
    try:
        setup(register=False)
        with TestClient(app) as c:
            yield c, payloads()
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _post(client, file_name: str, payload: dict | str):
    from cori.legacy.demo import SAMPLES_DIR
    from cori.legacy.pipeline.schemas import dumps_exact
    body = payload if isinstance(payload, str) else dumps_exact(payload)
    with open(SAMPLES_DIR / file_name, "rb") as fh:
        return client.post("/invoices/from-pipeline", files={"file": (file_name, fh, "application/pdf")},
                           data={"payload": body})


@pytest.fixture(scope="module")
def processed(pipeline_api):
    client, by_file = pipeline_api
    ids = {}
    for f, payload in by_file.items():
        r = _post(client, f, payload)
        assert r.status_code == 201, r.text
        assert r.json()["status"] == "PENDING" and r.json()["doc_id"] == payload["doc_id"]
        ids[f] = r.json()["invoice_id"]
    r = client.post("/batches", json={"invoice_ids": list(ids.values()), "submitted_by": "pytest"})
    assert r.status_code == 202  # TestClient runs the background task before returning
    views = {f: client.get(f"/invoices/{i}/decision").json() for f, i in ids.items()}
    return r.json()["batch_id"], views


def test_every_sample_reaches_expected_outcome(processed):
    from cori.legacy.demo import compare_outcomes, load_expected
    rows = compare_outcomes(load_expected("pipeline"), processed[1])
    mismatches = [(r["file"], r["expected"], r["actual"], r["actual_reasons"]) for r in rows if not r["match"]]
    assert not mismatches
    assert sum(v["decision"] == "ADVANCED_TO_APPROVAL" for v in processed[1].values()) == 6


def test_pipeline_plus_one_cori_read(processed, pipeline_api):
    client, _ = pipeline_api
    batch_id, views = processed
    v = views["02_clean_eur_kessler.pdf"]
    runs = {r["agent_name"]: r for r in client.get(f"/invoices/{v['invoice_id']}/audit",
                                                     params={"batch_id": batch_id}).json()}
    assert runs["pipeline_extraction"]["status"] == "OK" and runs["extractor_b"]["status"] == "OK"
    assert runs["extractor_a"]["status"] == "SKIPPED"
    p = runs["pipeline_extraction"]
    assert p["model_name"] == "invoice_pipeline:gpt-5-nano" and p["prompt_version"] == "stage3#5002"
    assert p["raw_output"]["pipeline"]["doc_id"] == 1002 and p["raw_output"]["mapping"]["amount_used"]
    assert runs["document_loader"]["raw_output"]["images"] == 0  # no vision extractor runs for this invoice
    assert {e["name"] for e in v["extractions"]} == {"pipeline", "extractor_b"}
    assert v["consensus"]["field_status"]["subtotal"] == "unanimous"  # only Cori's read supplies it


def test_decision_view_carries_pipeline_keys_and_checks(processed):
    v = processed[1]["03_clean_gbp_whitmore.pdf"]
    assert v["source"] == "PIPELINE" and v["decision"] == "ADVANCED_TO_APPROVAL"
    p = v["pipeline"]
    assert (p["doc_id"], p["prep_key"], p["batch_key"], p["extraction_id"]) == (1003, 70003, 4200, 5003)
    assert p["validation_status"] == "WARN" and len(p["checks"]) == 9
    # line_item_sum compares lines to the VAT-inclusive total, so it warns; it is advisory
    note = next(r for r in v["reasons"] if r["code"] == "PIPELINE_LINE_ITEM_SUM")
    assert not note["blocking"] and note["source"] == "pipeline"


def test_cross_check_catches_a_guessed_currency(processed):
    v = processed[1]["09_ambiguous_dollar_symbol.pdf"]
    pipeline = next(e for e in v["extractions"] if e["name"] == "pipeline")
    assert pipeline["normalized"]["currency"] == "USD"  # Stage 3 had to pick an ISO code for "$"
    assert any(d["field"] == "currency" and d["critical"] for d in v["consensus"]["disagreements"])


def test_invoice_list_shows_source(processed, pipeline_api):
    client, _ = pipeline_api
    rows = {r["invoice_id"]: r for r in client.get("/invoices").json()}
    assert rows[processed[1]["01_clean_usd_harrington.pdf"]["invoice_id"]]["source"] == "PIPELINE"


def test_same_document_twice_is_rejected(processed, pipeline_api):
    client, by_file = pipeline_api
    r = _post(client, "01_clean_usd_harrington.pdf", by_file["01_clean_usd_harrington.pdf"])
    assert r.status_code == 409
    assert r.json()["detail"]["invoice_id"] == processed[1]["01_clean_usd_harrington.pdf"]["invoice_id"]


def test_invalid_payloads_are_rejected(pipeline_api):
    client, by_file = pipeline_api
    good = by_file["01_clean_usd_harrington.pdf"]
    assert _post(client, "01_clean_usd_harrington.pdf", "{not json").status_code == 422
    assert _post(client, "01_clean_usd_harrington.pdf", {**good, "doc_id": None}).status_code == 422
    assert _post(client, "01_clean_usd_harrington.pdf", {**good, "extraction": "[1]"}).status_code == 422
    r = client.post("/invoices/from-pipeline", files={"file": ("x.pdf", b"not a pdf", "application/pdf")},
                    data={"payload": '{"doc_id": 1, "extraction": {}}'})
    assert r.status_code == 415


def test_blocking_stage4_warning_and_unreadable_extraction(processed, pipeline_api):
    client, by_file = pipeline_api
    from cori.legacy.db.gex.simulate import write_pipeline_results
    base = by_file["04_clean_jpy_tanaka.pdf"]
    checks = [c if c["check_name"] != "vendor_account_name_match" else
              {**c, "result": "WARN", "detail": "Vendor name does not match bank account name"} for c in base["checks"]]
    warn_payload = {**base, "doc_id": 9001, "prep_key": 79001, "checks": checks}
    write_pipeline_results(warn_payload)  # what Stage 4 writes to GEX before sending the document
    warn = _post(client, "04_clean_jpy_tanaka.pdf", warn_payload).json()["invoice_id"]
    broken = _post(client, "04_clean_jpy_tanaka.pdf", {**base, "doc_id": 9002, "prep_key": 79002,
                                                       "extraction": '{"amounts": "oops"}'}).json()["invoice_id"]
    client.post("/batches", json={"invoice_ids": [warn, broken], "submitted_by": "pytest"})

    w = client.get(f"/invoices/{warn}/decision").json()
    r = next(x for x in w["reasons"] if x["code"] == "PIPELINE_VENDOR_ACCOUNT_NAME_MATCH")
    assert w["decision"] == "NEEDS_REVIEW" and r["blocking"] and r["severity"] == "MEDIUM"
    assert r["source"] == "verification"

    b = client.get(f"/invoices/{broken}/decision").json()
    codes = {x["code"] for x in b["reasons"]}
    assert b["decision"] == "NEEDS_REVIEW" and {"EXTRACTION_JSON_INVALID", "PREP_NOT_FOUND"} <= codes
    assert b["verification"]["checks"]["readiness"] == "fail"
    assert next(e for e in b["extractions"] if e["name"] == "pipeline")["status"] == "failed"


def test_verification_report_follows_the_spec(processed, pipeline_api):
    client, _ = pipeline_api
    from cori.legacy.verification.schemas import CHECK_NAMES, VerificationReport
    reports = {f: client.get(f"/invoices/{v['invoice_id']}/verification") for f, v in processed[1].items()}
    assert all(r.status_code == 200 for r in reports.values())
    reports = {f: VerificationReport.model_validate(r.json()) for f, r in reports.items()}
    for f, rep in reports.items():
        view = processed[1][f]
        assert rep.prep_key == str(view["pipeline"]["prep_key"]) and set(rep.checks.model_dump()) == set(CHECK_NAMES)
        assert (rep.decision == "APPROVED") == (view["decision"] == "ADVANCED_TO_APPROVAL") == (not rep.flags)
        assert rep.summary == view["summary"]
        severities = [f.severity for f in rep.flags]
        assert severities == sorted(severities, key=["high", "medium", "low"].index)

    clean = reports["02_clean_eur_kessler.pdf"]
    assert set(clean.checks.model_dump().values()) == {"pass"}
    assert {(r.field_name, r.compared_against) for r in clean.field_results} >= {
        ("entry_fx_amount", "json_response"), ("entry_fx_amount", "invoice_batch_prep"),
        ("beneficiary_name", "master record"), ("total_amount", "source PDF")}
    assert all(r.status == "verified" for r in clean.field_results)

    fraud = reports["07_bank_details_mismatch.pdf"]  # name of a known payee, someone else's account
    assert fraud.flags[0].code == "BENE_ACCOUNT_CHANGED" and fraud.checks.beneficiary_resolution == "fail"
    injection = reports["13_prompt_injection.pdf"]
    assert injection.decision == "NEEDS_REVIEW" and injection.flags[0].code == "PROMPT_INJECTION_SUSPECTED"
    big = reports["05_anomaly_total_far_above_range.pdf"]
    assert "AMOUNT_ABOVE_AUTO_APPROVE_LIMIT" in {f.code for f in big.flags}


def test_verification_runs_code_checks_and_llm_reviewer(processed, pipeline_api):
    client, _ = pipeline_api
    batch_id, views = processed
    v = views["01_clean_usd_harrington.pdf"]
    runs = {r["agent_name"]: r for r in client.get(f"/invoices/{v['invoice_id']}/audit",
                                                     params={"batch_id": batch_id}).json()}
    assert runs["validation_agent"]["status"] == runs["anomaly_agent"]["status"] == "SKIPPED"
    assert runs["verification_agent"]["status"] == "OK"
    out = runs["verification_agent"]["raw_output"]
    assert out["code"]["decision"] == out["llm"]["decision"] == out["merged"]["decision"] == "APPROVED"
    assert out["gex"]["resolved"]["resolved_beneficiary_key"] == 5001 and out["gex"]["approved_history"] >= 5
    reviewer = runs["llm_reviewer"]
    assert reviewer["status"] == "OK" and reviewer["prompt_version"].startswith("cori_verifier.v1#")
    assert runs["cori_router"]["prompt_version"] == "verification-rules.v1"


def test_second_extraction_for_the_same_prep_is_not_ready(processed, pipeline_api):
    client, by_file = pipeline_api
    again = _post(client, "03_clean_gbp_whitmore.pdf",
                  {**by_file["03_clean_gbp_whitmore.pdf"], "extraction_id": 6003}).json()["invoice_id"]
    client.post("/batches", json={"invoice_ids": [again], "submitted_by": "pytest"})
    rep = client.get(f"/invoices/{again}/verification").json()
    assert rep["decision"] == "NEEDS_REVIEW" and rep["flags"][0]["code"] == "EXTRACTION_NOT_READY"
    assert set(rep["checks"].values()) <= {"fail", "not_available"}  # readiness failed: nothing else ran


def test_plain_uploads_still_use_every_extractor(processed, pipeline_api):
    client, _ = pipeline_api
    from cori.legacy.demo import SAMPLES_DIR
    with open(SAMPLES_DIR / "10_european_number_format_eur.pdf", "rb") as fh:
        inv_id = client.post("/invoices/upload", files={"file": ("plain.pdf", fh, "application/pdf")}).json()["invoice_id"]
    batch_id = client.post("/batches", json={"invoice_ids": [inv_id], "submitted_by": "pytest"}).json()["batch_id"]
    runs = {r["agent_name"]: r["status"] for r in client.get(f"/invoices/{inv_id}/audit",
                                                             params={"batch_id": batch_id}).json()}
    assert runs["extractor_a"] == runs["extractor_b"] == "OK" and runs["pipeline_extraction"] == "SKIPPED"
    assert runs["verification_agent"] == "SKIPPED" and runs["validation_agent"] == "OK"
    assert client.get(f"/invoices/{inv_id}/decision").json()["pipeline"] is None
    assert client.get(f"/invoices/{inv_id}/verification").status_code == 404
