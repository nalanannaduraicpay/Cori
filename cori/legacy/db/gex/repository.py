"""Read-only queries against the GEX tables (role ``gex``). Never writes.

Table and column names come from ``cori/db/gex/mapping.py``; every query is
parameterized and aliases columns back to their logical names.
"""
from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from cori.legacy.db import repository as repo
from cori.legacy.db.connection import limit
from cori.legacy.db.gex import mapping as G

ROLE = "gex"
_AMOUNTS = {"entry_fx_amount", "entry_usd_amount", "usd_amount"}
_DATES = {"invoice_date", "batch_approve_date", "batch_closed_date"}


def _coerce(row: dict[str, Any]) -> dict[str, Any]:
    for k, v in row.items():
        if v is None:
            continue
        if k in _AMOUNTS:
            row[k] = v if isinstance(v, Decimal) else Decimal(str(v))
        elif k in _DATES:
            row[k] = v.date() if isinstance(v, datetime) else (v if isinstance(v, date) else date.fromisoformat(str(v)[:10]))
        elif (k.endswith("_key") or k in ("is_deleted", "ignore_document", "active", "address_active", "is_global")) \
                and not isinstance(v, int):
            row[k] = int(v)
    return row


def _all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    return [_coerce(r) for r in repo._fetchall(sql, params, role=ROLE)]


def _one(sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
    rows = _all(sql, params)
    return rows[0] if rows else None


def _by_key(table, key: int | None) -> dict | None:
    if key is None:
        return None
    return _one(f"SELECT {table.select()} FROM {G.q(table)} WHERE {table.object_key} = :k", {"k": key})


def get_prep(prep_key: int) -> dict | None:
    return _by_key(G.PREP, prep_key)


def get_batch(batch_key: int | None) -> dict | None:
    return _by_key(G.BATCH, batch_key)


def get_buffer_rows(prep_key: int) -> list[dict]:
    """Rows pipeline_field_writer (and WriteCustomFields) wrote for this prep."""
    B = G.BUFFER
    return _all(f"SELECT {B.select()} FROM {G.q(B)} WHERE {B.prep_key} = :p AND {B.reference_id} = :ref "
                f"ORDER BY {B.field_name}", {"p": prep_key, "ref": G.reference_id(prep_key)})


def get_beneficiary(key: int | None) -> dict | None:
    return _by_key(G.BENEFICIARY, key)


def get_aliases(bene_key: int) -> list[str]:
    A = G.BENEFICIARY_ALIAS
    return [r["alias"] for r in _all(f"SELECT {A.select('alias')} FROM {G.q(A)} WHERE {A.bene_key} = :k",
                                     {"k": bene_key})]


def get_address(key: int | None) -> dict | None:
    return _by_key(G.ADDRESS, key)


def get_account(key: int | None) -> dict | None:
    return _by_key(G.ACCOUNT, key)


def get_bank(key: int | None) -> dict | None:
    return _by_key(G.BANK, key)


def get_bene_accounts(bene_key: int) -> list[dict]:
    """Every account on file for a beneficiary (active and inactive), with its bank's SWIFT/BIC."""
    A, K = G.ACCOUNT, G.BANK
    return _all(f"SELECT {A.select(alias='a')}, k.{K.swift_code} AS swift_code, k.{K.bic_code} AS bic_code, "
                f"k.{K.name} AS bank_name FROM {G.q(A)} a LEFT JOIN {G.q(K)} k ON k.{K.object_key} = a.{A.benebank_key} "
                f"WHERE a.{A.beneficiary_key} = :k ORDER BY a.{A.object_key}", {"k": bene_key})


def find_beneficiaries_by_name(name: str, max_rows: int = 50) -> list[dict]:
    """Candidates sharing the longest word of ``name`` (name or alias). The caller scores them;
    this only narrows a large beneficiary table without database-specific fuzzy functions."""
    words = sorted(re.findall(r"[A-Za-z0-9]{3,}", name or ""), key=len, reverse=True)
    if not words:
        return []
    Bn, A = G.BENEFICIARY, G.BENEFICIARY_ALIAS
    pat = f"%{words[0].upper()}%"
    rows = _all(f"SELECT {Bn.select()} FROM {G.q(Bn)} WHERE UPPER({Bn.name}) LIKE :pat "
                f"OR {Bn.object_key} IN (SELECT {A.bene_key} FROM {G.q(A)} WHERE UPPER({A.alias}) LIKE :pat) "
                f"ORDER BY {Bn.object_key}" + limit(max_rows), {"pat": pat})
    for r in rows:
        r["aliases"] = get_aliases(r["object_key"])
    return rows


def get_currency_code(currency_key: int | None) -> str | None:
    row = _by_key(G.CURRENCY, currency_key)
    return row["abbr"].strip().upper() if row else None


def get_expected_fields(client_key: int | None) -> list[dict]:
    """ai_field_mapping rows that apply to the client: global (is_global = -1) plus client-specific."""
    F = G.FIELD_MAPPING
    sql = f"SELECT {F.select()} FROM {G.q(F)} WHERE {F.is_global} = -1"
    params: dict[str, Any] = {}
    if client_key is not None:
        sql += f" OR {F.client_key} = :c"
        params["c"] = client_key
    return _all(sql + f" ORDER BY {F.object_key}", params)


def find_same_invoice_number(bene_key: int, invoice_number: str, exclude_prep_key: int) -> list[dict]:
    """Other, not deleted prep records with this beneficiary and invoice number (any amount)."""
    P = G.PREP
    return _all(f"SELECT {P.select()} FROM {G.q(P)} WHERE {P.beneficiary_key} = :b "
                f"AND UPPER({P.invoice_number}) = :n AND {P.object_key} <> :ex AND {P.is_deleted} = 0",
                {"b": bene_key, "n": invoice_number.strip().upper(), "ex": exclude_prep_key})


def get_approved_history(client_key: int, bene_key: int, exclude_prep_key: int,
                         require_batch_approved: bool = True) -> list[dict]:
    """Earlier invoices for this client and beneficiary that were entered (INVOICE_KEY set),
    not deleted and, by default, in an approved batch. GEX has no status on prep."""
    P, Bt = G.PREP, G.BATCH
    sql = (f"SELECT {P.select('object_key', 'invoice_number', 'invoice_date', 'currency_key', 'entry_fx_amount', 'usd_amount', alias='p')} "
           f"FROM {G.q(P)} p JOIN {G.q(Bt)} b ON b.{Bt.object_key} = p.{P.batch_key} "
           f"WHERE b.{Bt.client_key} = :c AND p.{P.beneficiary_key} = :b AND p.{P.object_key} <> :ex "
           f"AND p.{P.invoice_key} IS NOT NULL AND p.{P.is_deleted} = 0")
    if require_batch_approved:
        sql += f" AND b.{Bt.batch_approve_date} IS NOT NULL"
    return _all(sql + f" ORDER BY p.{P.invoice_date}", {"c": client_key, "b": bene_key, "ex": exclude_prep_key})
