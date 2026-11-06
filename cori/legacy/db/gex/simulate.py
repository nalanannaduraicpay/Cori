"""Dev/demo stand-in for the GEX side of InvoicePipeline (admin connection).

* ``seed_gex`` fills the simulated GEX tables from the demo dataset: one
  beneficiary per vendor with its address, account and bank, the client
  ``ai_field_mapping`` rows, and every approved historical invoice as an
  entered prep record in an approved batch.
* ``write_pipeline_results`` mirrors ``pipeline_field_writer.write_pipeline_results``
  plus ``WriteCustomFields`` (InvoicePipeline Stage 4): one buffer row per
  non-null field (``json_to_buffer``), a simplified resolver, the resolver-key rows, and the
  ``update_field_value`` write-back onto the prep record.

Never used at runtime: Cori only reads GEX (``cori/db/gex/repository.py``).
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

from rapidfuzz import fuzz

from cori.consensus.normalize import normalize_vendor_name
from cori.currency.reference import CURRENCIES
from cori.legacy.db import mapping as M
from cori.legacy.db import repository as repo
from cori.legacy.db.gex import mapping as G
from cori.legacy.samples import demo_data as D
from cori.legacy.verification.checks import json_to_buffer

ROLE = "admin"
HISTORY_KEY_OFFSET = 1_000_000  # history prep keys: offset + Cori INVOICES.INVOICE_ID
CLIENT_BATCH_OFFSET = 100_000   # one approved history batch per client
OLD_ACCOUNT_KEY = 7100
GLOBAL_FIELDS = ["invoice_number", "invoice_date", "description", "project_code", "currency", "entry_fx_amount",
                 "entry_usd_amount", "beneficiary_key", "entry_fx_account_key", "entry_usd_account_key",
                 "address_key"]  # the live GEX global ai_field_mapping rows (InvoicePipeline 000_baseline.sql)


def bene_key(vendor_id: str) -> int:
    return 5000 + int(vendor_id[1:])


def client_key(client_number: str) -> int:
    """Same rule the demo payloads use for DOCUMENTS.CLIENT_KEY."""
    return int(re.sub(r"\D", "", client_number) or 0)


def currency_keys() -> dict[str, int]:
    return {code: i for i, code in enumerate(sorted(CURRENCIES), start=1)}


def _n(vendor_id: str) -> int:
    return int(vendor_id[1:])


def seed_gex() -> dict:
    ckeys = currency_keys()
    repo.admin_insert_many(G.CURRENCY, [{"object_key": k, "abbr": c} for c, k in ckeys.items()])
    repo.admin_insert_many(G.BANK, [{"object_key": 8000 + _n(v.vendor_id), "name": v.bank_name,
                                     "swift_code": v.swift, "bic_code": v.swift[:8], "active": G.ACTIVE}
                                    for v in D.VENDORS] +
                           [{"object_key": 8100, "name": "Old Street Savings Bank", "swift_code": "OSSBGB21",
                             "bic_code": "OSSBGB21", "active": G.ACTIVE}])
    repo.admin_insert_many(G.BENEFICIARY, [{"object_key": bene_key(v.vendor_id), "name": v.name,
                                            "company_name": v.name, "short_name": v.prefix} for v in D.VENDORS])
    repo.admin_insert_many(G.ADDRESS, [{"object_key": 6000 + _n(v.vendor_id), "beneficiary_key": bene_key(v.vendor_id),
                                        "address_city": v.city, "address_one_line": f"{v.city}, {v.country_name}",
                                        "address_active": G.ACTIVE} for v in D.VENDORS])
    accounts = [{"object_key": 7000 + _n(v.vendor_id), "beneficiary_key": bene_key(v.vendor_id),
                 "account_name": v.name, "wire_account_number": v.account, "benebank_key": 8000 + _n(v.vendor_id),
                 "default_currency_key": ckeys[v.default_currency], "active": G.ACTIVE} for v in D.VENDORS]
    old = D.VENDOR_BY_ID["V002"]  # the deactivated account Cori's own seed also keeps
    accounts.append({"object_key": OLD_ACCOUNT_KEY, "beneficiary_key": bene_key("V002"), "account_name": old.name,
                     "wire_account_number": D.make_iban("GB", "OSSB40051299887766"), "benebank_key": 8100,
                     "default_currency_key": ckeys["GBP"], "active": 0})
    repo.admin_insert_many(G.ACCOUNT, accounts)

    global_rows = [{"object_key": i, "client_key": None, "database_field_name": f, "is_global": -1,
                    "extracted_label": f} for i, f in enumerate(GLOBAL_FIELDS, start=1)]
    client_rows = [{"object_key": len(global_rows) + i, "client_key": client_key(number),  # matter number -> PROJECT_CODE
                    "database_field_name": "project_code", "is_global": 0, "extracted_label": "matter_number"}
                   for i, (_, number, _name) in enumerate(D.CLIENTS, start=1)]
    for rows in (global_rows, client_rows):  # separate calls: Oracle executemany binds by the first row's types
        repo.admin_insert_many(G.FIELD_MAPPING, rows)

    today = D.today()
    repo.admin_insert_many(G.BATCH, [{"object_key": CLIENT_BATCH_OFFSET + client_key(n), "client_key": client_key(n),
                                      "batch_approve_date": today - timedelta(days=D.HISTORY_GAP_DAYS),
                                      "batch_closed_date": None} for _, n, _name in D.CLIENTS])
    I, Mt, C = M.INVOICES, M.MATTERS, M.CLIENTS
    history = repo._fetchall(
        f"SELECT {I.select('invoice_id', 'vendor_id', 'invoice_number', 'invoice_date', 'currency', 'total', 'total_usd', alias='i')}, "
        f"c.{C.client_number} AS client_number FROM {I} i JOIN {Mt} m ON m.{Mt.matter_id} = i.{I.matter_id} "
        f"JOIN {C} c ON c.{C.client_id} = m.{Mt.client_id} WHERE i.{I.status} = :st",
        {"st": M.STATUS_HISTORICAL}, role=ROLE)
    repo.admin_insert_many(G.PREP, [{
        "object_key": HISTORY_KEY_OFFSET + h["invoice_id"], "batch_key": CLIENT_BATCH_OFFSET + client_key(h["client_number"]),
        "invoice_number": h["invoice_number"], "invoice_date": h["invoice_date"],
        "currency_key": ckeys[h["currency"]], "entry_currency_key": ckeys[h["currency"]],
        "entry_fx_amount": h["total"], "usd_amount": h["total_usd"], "beneficiary_key": bene_key(h["vendor_id"]),
        "address_key": 6000 + _n(h["vendor_id"]), "entry_fx_account_key": 7000 + _n(h["vendor_id"]),
        "invoice_key": h["invoice_id"], "is_deleted": 0, "ignore_document": 0} for h in history])
    return {"beneficiaries": len(D.VENDORS), "accounts": len(accounts),
            "field_mappings": len(global_rows) + len(client_rows), "history_preps": len(history)}


# ----------------------------------------------------------------------------
# pipeline_field_writer stand-in
# ----------------------------------------------------------------------------
def _str(v) -> str | None:
    return None if v is None else str(v)


def _norm_acct(s: str | None) -> str:
    """pipeline_resolver.normalize_acct: no spaces/dashes, upper case, no leading zeros."""
    return re.sub(r"[\s-]", "", s or "").upper().lstrip("0")


def resolve(name: str | None, account: str | None) -> tuple[int | None, int | None, int | None, str]:
    """(bene_key, address_key, fx_account_key, decision), a simplified pipeline_resolver:
    exact account match first (AUTO_ACCEPT), then name similarity >= 85 (REVIEW, no account)."""
    A, Bn = G.ACCOUNT, G.BENEFICIARY
    acct = _norm_acct(account)
    if acct:
        for a in repo._fetchall(f"SELECT {A.select()} FROM {A} WHERE {A.active} = -1", role=ROLE):
            if _norm_acct(a["wire_account_number"]) == acct:
                return int(a["beneficiary_key"]), _address_of(int(a["beneficiary_key"])), int(a["object_key"]), "AUTO_ACCEPT"
    key = normalize_vendor_name(name) or ""
    best, score = None, 0.0
    for b in repo._fetchall(f"SELECT {Bn.select()} FROM {Bn}", role=ROLE):
        s = fuzz.token_sort_ratio(key, normalize_vendor_name(b["name"]) or "")
        if s > score:
            best, score = b, s
    if best and score >= 85:
        return int(best["object_key"]), _address_of(int(best["object_key"])), None, "REVIEW"
    return None, None, None, "NO_MATCH"


def _address_of(bene: int) -> int | None:
    Ad = G.ADDRESS
    row = repo._fetchall(f"SELECT {Ad.select('object_key')} FROM {Ad} WHERE {Ad.beneficiary_key} = :b "
                         f"AND {Ad.address_active} = -1 ORDER BY {Ad.object_key}", {"b": bene}, role=ROLE)
    return int(row[0]["object_key"]) if row else None


def write_pipeline_results(payload: dict, file_name: str | None = None) -> dict | None:
    """Simulate Stage 4's GEX exit for one PipelineSubmission-shaped payload. Returns the
    resolver result, or None when the payload has no prep_key (no GEX record to write)."""
    prep_key, batch_key = payload.get("prep_key"), payload.get("batch_key")
    if prep_key is None:
        return None
    ext = payload["extraction"]
    ref = G.reference_id(prep_key)
    if not repo._fetchall(f"SELECT {G.BATCH.object_key} AS object_key FROM {G.BATCH} WHERE {G.BATCH.object_key} = :k",
                          {"k": batch_key}, role=ROLE):
        repo.admin_insert_many(G.BATCH, [{"object_key": batch_key, "client_key": None, "batch_approve_date": None,
                                          "batch_closed_date": None}])
    if not repo._fetchall(f"SELECT {G.PREP.object_key} AS object_key FROM {G.PREP} WHERE {G.PREP.object_key} = :k",
                          {"k": prep_key}, role=ROLE):
        repo.admin_insert_many(G.PREP, [{"object_key": prep_key, "batch_key": batch_key, "file_name": file_name,
                                         "is_deleted": 0, "ignore_document": 0}])

    fields = json_to_buffer(ext)
    labels = {r["extracted_label"]: r["database_field_name"] for r in repo._fetchall(
        f"SELECT {G.FIELD_MAPPING.select('extracted_label', 'database_field_name')} FROM {G.FIELD_MAPPING} "
        f"WHERE {G.FIELD_MAPPING.client_key} = :c", {"c": payload.get("client_key")}, role=ROLE)}
    for label, value in (ext.get("custom_fields") or {}).items():  # WriteCustomFields
        if value and labels.get(label):
            fields[labels[label]] = str(value)
    bank = fields["fx_iban"] or fields["fx_account_number"]
    bene, address, account, decision = resolve(fields["beneficiary_name"], bank)
    if decision in ("AUTO_ACCEPT", "REVIEW"):
        fields.update({"beneficiary_key": _str(bene), "address_key": _str(address),
                       "entry_fx_account_key": _str(account)})
    rows = [{"prep_key": prep_key, "batch_key": batch_key, "field_name": f, "field_value": v, "raw_value": v,
             "reference_id": ref, "object_class": G.PIPELINE_OBJECT_CLASS} for f, v in fields.items() if v is not None]
    repo.admin_insert_many(G.BUFFER, rows)
    _update_prep(prep_key, fields)
    return {"bene_key": bene, "address_key": address, "fx_account_key": account, "decision": decision}


def _update_prep(prep_key: int, fields: dict[str, str | None]) -> None:
    """update_field_value: the buffer field name is the prep column, with a few special cases."""
    P = G.PREP
    sets: dict[str, object] = {}
    ccy = (fields.get("currency") or "").strip().upper()
    if ccy:
        key = currency_keys().get(ccy if len(ccy) == 3 else "XXX")
        sets.update(currency_key=key, entry_currency_key=key)
    for f in ("invoice_number", "project_code", "description"):
        if fields.get(f) is not None:
            sets[f] = fields[f]
    if fields.get("invoice_date"):
        try:
            sets["invoice_date"] = date.fromisoformat(fields["invoice_date"][:10])
        except ValueError:
            pass  # GEX leaves an unparseable date unset
    for f in ("entry_fx_amount", "entry_usd_amount"):
        if fields.get(f) is not None:
            sets[f] = Decimal(fields[f])
    for f in ("beneficiary_key", "address_key", "entry_fx_account_key"):
        if fields.get(f) is not None:
            sets[f] = int(fields[f])
    for i in range(1, 5):
        if fields.get(f"custom_data_{i}") is not None:
            sets[f"custom_data_{i}"] = fields[f"custom_data_{i}"]
    if not sets:
        return
    assign = ", ".join(f"{P.col(c)} = :{c}" for c in sets)
    repo._execute(f"UPDATE {P} SET {assign} WHERE {P.object_key} = :pk", {**sets, "pk": prep_key}, role=ROLE)
