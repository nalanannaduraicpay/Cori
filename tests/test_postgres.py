"""The store tests again, against the PostgreSQL database in CORI_DB_URL (Neon, Supabase, local).

Opt in, because seeding drops and recreates every table in that database:

    $env:CORI_TEST_POSTGRES=1; pytest -m postgres
"""
from __future__ import annotations

import os
from decimal import Decimal

import pytest

from tests.test_store import (test_cori_never_writes_reference_tables, test_lifecycle_is_enforced,  # noqa: F401
                              test_review_round_trip_and_reviewed_numbers, test_same_file_cannot_be_stored_twice,
                              test_seeded_reference_data)

pytestmark = [pytest.mark.postgres,
              pytest.mark.skipif(os.getenv("CORI_TEST_POSTGRES") != "1",
                                 reason="set CORI_TEST_POSTGRES=1 to run against CORI_DB_URL (reseeds every table)")]


@pytest.fixture
def mock_db(tmp_path, monkeypatch):
    """Overrides the SQLite fixture: the fictional reference data, freshly seeded into CORI_DB_URL."""
    from cori.db import store
    from cori.mockdata.reference import seed

    if not store.db_url().startswith("postgresql"):
        pytest.skip("CORI_DB_URL is not a PostgreSQL URL")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    store.dispose()
    seed()
    yield store
    store.dispose()


def test_postgres_backend_and_exact_money(mock_db):
    store = mock_db
    assert store.engine().dialect.name == "postgresql" and store.ping()
    amounts = [h["total_amount"] for h in store.vendor_history(1)]
    assert amounts and all(isinstance(a, Decimal) for a in amounts)
    doc = store.insert_document(firm_id=1, filename="a.pdf", sha256="d" * 64)
    store.update_document(doc, status=store.PARSED, parse_json={"lines": [{"n": 1, "text": "Größe €"}]})
    assert store.get_document(doc)["parse_json"]["lines"][0]["text"] == "Größe €"
