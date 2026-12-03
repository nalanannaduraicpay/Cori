"""The mock database: write guard on reference tables, document lifecycle, reviews."""
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError


def test_hosted_postgres_urls_use_psycopg(monkeypatch):
    from cori.db import store

    monkeypatch.setenv("CORI_DB_URL", "postgres://u:p@ep-x.neon.tech/cori?sslmode=require")
    assert store.db_url() == "postgresql+psycopg://u:p@ep-x.neon.tech/cori?sslmode=require"
    monkeypatch.setenv("CORI_DB_URL", "postgresql://u:p@db.supabase.co:6543/postgres")
    assert store.db_url() == "postgresql+psycopg://u:p@db.supabase.co:6543/postgres"
    monkeypatch.setenv("CORI_DB_URL", "postgresql+psycopg://u:p@localhost/cori")
    assert store.db_url() == "postgresql+psycopg://u:p@localhost/cori"


def test_seeded_reference_data(mock_db):
    store = mock_db
    assert len(store.list_vendors(1)) == 4
    assert len(store.list_matters(1)) == 5
    hist = store.vendor_history(1)
    assert len(hist) == 18 and all(h["lines"] for h in hist)


def test_cori_never_writes_reference_tables(mock_db):
    store = mock_db
    for table in store.REFERENCE_TABLES:
        with store.engine().begin() as conn, pytest.raises(PermissionError):
            store._insert(conn, table, {"id": 999})


def test_lifecycle_is_enforced(mock_db):
    store = mock_db
    doc = store.insert_document(firm_id=1, filename="a.pdf", sha256="a" * 64)
    with pytest.raises(store.StatusError):
        store.update_document(doc, status=store.REVIEWED)
    store.update_document(doc, status=store.PARSED)
    store.fail_document(doc, "boom")
    assert store.get_document(doc)["status"] == store.FAILED
    with pytest.raises(store.StatusError):
        store.update_document(doc, status=store.EXTRACTED)
    store.reopen_document(doc)  # retry
    d = store.get_document(doc)
    assert d["status"] == store.UPLOADED and d["error"] is None


def test_same_file_cannot_be_stored_twice(mock_db):
    store = mock_db
    store.insert_document(firm_id=1, filename="a.pdf", sha256="b" * 64)
    with pytest.raises(IntegrityError):
        store.insert_document(firm_id=1, filename="copy.pdf", sha256="b" * 64)


def test_review_round_trip_and_reviewed_numbers(mock_db):
    store = mock_db
    doc = store.insert_document(firm_id=1, filename="a.pdf", sha256="c" * 64)
    store.update_document(doc, status=store.PARSED)
    store.update_document(doc, status=store.EXTRACTED, extracted_json={"invoice_number": {"value": "AV-1"}})
    rid = store.save_review(document_id=doc, vendor_id=1, decision="AP_REVIEW", risk_score=20, confidence=0.9,
                            reasons=[{"code": "X"}], approvers=[],
                            flags=[{"agent": "anomaly", "code": "X", "severity": "medium", "message": "m"}],
                            splits=[{"matter_id": 1, "share": "1", "amount": "10.00", "currency": "EUR",
                                     "matter_currency": "EUR", "fx_required": False, "attorney_id": 1}])
    review = store.get_review(rid)
    assert review["flags"][0]["code"] == "X" and len(review["splits"]) == 1
    assert store.get_document(doc)["status"] == store.REVIEWED
    assert [r["invoice_number"] for r in store.reviewed_invoice_numbers(1)] == ["AV-1"]
    assert store.reviewed_invoice_numbers(1, exclude_document_id=doc) == []
    store.insert_feedback(rid, [{"field": "iban", "cori_value": "a", "ap_value": "b"}])
    assert store.latest_review(doc)["feedback"][0]["ap_value"] == "b"
    with store.engine().connect() as conn:
        assert conn.execute(sa.select(sa.func.count()).select_from(store.cori_flags)).scalar() == 1
