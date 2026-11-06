"""Flags raised by the review agents. A flag is a plain dict so it can travel
through the LangGraph state and into ``cori_flags`` unchanged:
``{"agent", "code", "severity", "message", **details}``. Messages are written
for an AP clerk: what is wrong and what to do about it."""
from __future__ import annotations

from decimal import Decimal

HIGH, MEDIUM, LOW = "high", "medium", "low"
SEVERITY_ORDER = {HIGH: 0, MEDIUM: 1, LOW: 2}

FIELD_LABELS = {
    "vendor_name": "vendor name", "invoice_number": "invoice number", "invoice_date": "invoice date",
    "currency": "currency", "your_ref": "Your Ref", "subtotal": "subtotal", "tax": "tax amount",
    "total": "total", "iban": "IBAN", "swift": "SWIFT/BIC",
}


def flag(agent: str, code: str, severity: str, message: str, **details) -> dict:
    return {"agent": agent, "code": code, "severity": severity, "message": message,
            **{k: str(v) if isinstance(v, Decimal) else v for k, v in details.items()}}


def by_severity(flags: list[dict]) -> list[dict]:
    return sorted(flags, key=lambda f: SEVERITY_ORDER.get(f["severity"], 9))


def value(record: dict, name: str):
    """The normalized value of an extracted field, or None."""
    return (record.get(name) or {}).get("value")


def money(record: dict, name: str) -> Decimal | None:
    v = value(record, name)
    return Decimal(v) if v is not None else None
