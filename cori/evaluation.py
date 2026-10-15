"""Field-level scoring of an extraction against hand-written expected values.

Expected values are written the way a person reads the invoice
(``"231,600"``, ``"041-2717285"``, ``"2025-11-18"``) and compared after the
same normalization the pipeline applies, so formatting differences do not
count as errors. Used by ``scripts/eval_extraction.py``.

Expected-file keys are NormalizedInvoice field names, plus:
* ``line_item_amounts`` - list of line amounts (order ignored)
* ``cover_note.<field>`` - a field of the cover note
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from rapidfuzz import fuzz

from cori.consensus.normalize import (
    normalize_account, normalize_date, normalize_invoice_number, normalize_reference, normalize_swift,
    normalize_vendor_name,
)
from cori.currency.parsing import parse_amount
from cori.models.schemas import NormalizedInvoice

FUZZY = {"vendor_name", "bill_to_name", "bank_name", "customer_reference", "vendor_reference"}
FUZZY_THRESHOLD = 85
AMOUNTS = {"subtotal", "tax_amount", "total_amount"}


@dataclass
class FieldScore:
    field: str
    expected: Any
    actual: Any
    ok: bool


def _get(n: NormalizedInvoice, key: str) -> Any:
    if key == "line_item_amounts":
        return sorted(li.amount for li in n.line_items if li.amount is not None)
    if key.startswith("cover_note."):
        return getattr(n.cover_note, key.split(".", 1)[1], None) if n.cover_note else None
    return getattr(n, key)


def _key(field: str, v: Any) -> Any:
    """Bring an expected or actual value into comparable form."""
    if v is None or v == []:
        return None
    if field in AMOUNTS:
        return v if isinstance(v, Decimal) else parse_amount(str(v), None)
    if field == "line_item_amounts":
        return sorted(x if isinstance(x, Decimal) else parse_amount(str(x), None) for x in v)
    if field in ("invoice_date", "due_date"):
        return v if isinstance(v, date) else normalize_date(str(v))
    if field == "bank_account":
        return normalize_account(str(v))
    if field == "swift_bic":
        return normalize_swift(str(v))
    if field == "invoice_number":
        return normalize_invoice_number(str(v))
    if field in ("matter_number", "client_number", "cover_note.matter_number"):
        return normalize_reference(str(v))
    if field == "vendor_name" or field == "bill_to_name":
        return normalize_vendor_name(str(v))
    if isinstance(v, str):
        return " ".join(v.split()).lower()
    return v


def _equal(field: str, expected: Any, actual: Any) -> bool:
    if expected is None or actual is None:
        return expected is None and actual is None
    if field in FUZZY:
        return fuzz.token_sort_ratio(str(expected), str(actual)) >= FUZZY_THRESHOLD
    return expected == actual


def score(n: NormalizedInvoice | None, expected: dict[str, Any]) -> list[FieldScore]:
    out = []
    for field, exp in expected.items():
        if field.startswith("_"):  # comments
            continue
        actual = _get(n, field) if n is not None else None
        try:
            ok = n is not None and _equal(field, _key(field, exp), _key(field, actual))
        except (ValueError, ArithmeticError):
            ok = False
        out.append(FieldScore(field, exp, actual, ok))
    return out
