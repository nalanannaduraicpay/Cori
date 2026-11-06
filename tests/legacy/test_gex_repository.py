"""Read-only GEX queries against the simulated GEX tables (SQLite demo database)."""
from __future__ import annotations

from decimal import Decimal

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def gex(sqlite_demo):
    from cori.legacy.db.gex import repository
    return repository


def test_buffer_rows_and_resolver_keys(gex):
    rows = {r["field_name"]: r for r in gex.get_buffer_rows(70002)}  # 02_clean_eur_kessler
    assert rows["beneficiary_name"]["raw_value"] == "Kessler & Partner GmbH"
    assert rows["fx_iban"]["raw_value"].startswith("DE") and rows["currency"]["raw_value"] == "EUR"
    assert (rows["beneficiary_key"]["raw_value"], rows["entry_fx_account_key"]["raw_value"]) == ("5003", "7003")
    assert all(r["reference_id"] == "PL-70002" and r["object_class"] == "pipeline" for r in rows.values())


def test_prep_write_back(gex):
    prep = gex.get_prep(70002)
    assert prep["invoice_number"] == "KP-2026-5002" and prep["entry_fx_amount"] == Decimal("27790.31")
    assert (prep["beneficiary_key"], prep["address_key"], prep["entry_fx_account_key"]) == (5003, 6003, 7003)
    assert gex.get_currency_code(prep["currency_key"]) == "EUR"


def test_name_only_resolution_has_no_account(gex):
    rows = {r["field_name"] for r in gex.get_buffer_rows(70007)}  # 07: account not on file
    assert "beneficiary_key" in rows and "entry_fx_account_key" not in rows


def test_master_records(gex):
    assert gex.get_beneficiary(5003)["name"] == "Kessler & Partner GmbH"
    accounts = gex.get_bene_accounts(5002)  # Whitmore: active account plus a deactivated one
    assert sorted(a["active"] for a in accounts) == [-1, 0] and all(a["swift_code"] for a in accounts)
    assert gex.get_address(6003)["beneficiary_key"] == 5003
    matches = gex.find_beneficiaries_by_name("Kessler & Partner GmbH")
    assert [m["object_key"] for m in matches] == [5003]


def test_expected_fields_and_history(gex):
    fields = gex.get_expected_fields(1003)
    assert {f["database_field_name"] for f in fields if f["is_global"] == -1} >= {"invoice_number", "entry_fx_amount"}
    assert [f["extracted_label"] for f in fields if f["is_global"] == 0] == ["matter_number"]
    history = gex.get_approved_history(1003, 5003, 70002)
    assert len(history) >= 5 and all(h["usd_amount"] is not None for h in history)
    assert gex.get_approved_history(1005, 5011, 70011) == []  # 11: new beneficiary for this client
    dup = gex.find_same_invoice_number(5008, "AR-2026-0412", 70006)
    assert len(dup) == 1 and dup[0]["entry_fx_amount"] == gex.get_prep(70006)["entry_fx_amount"]


def test_owner_prefix(monkeypatch):
    from cori.config import get_settings
    from cori.legacy.db.gex import mapping as G
    monkeypatch.setattr(get_settings().gex, "owner", "GEX")
    assert G.q(G.PREP) == "GEX.INVOICE_BATCH_PREP"
