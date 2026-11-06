"""verify: is the invoice complete, readable and internally consistent?

Rules (thresholds in ``config.review``):
* a required field is missing                         -> high
* a field was read with confidence < min_field_confidence -> medium
* line items do not add up / subtotal + tax != total  -> high
* the IBAN fails its checksum                         -> high
* currency differs from the vendor's default          -> medium
* invoice dated in the future                         -> medium
* invoice older than max_invoice_age_days             -> low
* text aimed at AI systems (prompt injection)         -> high
"""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from cori.agents.flags import FIELD_LABELS, HIGH, LOW, MEDIUM, flag, money, value
from cori.agents.injection import scan_for_injection
from cori.config import ReviewConfig
from cori.rules.banking import mask_iban
from cori.rules.checks import check_iban, check_lines_sum, check_total

AGENT = "verify"


def shown(name: str, v) -> str:
    """How a value appears in a message (IBANs masked)."""
    return mask_iban(v) if name == "iban" else str(v)


def required_fields(record: dict, cfg: ReviewConfig) -> list[dict]:
    out = []
    for name in cfg.required_fields:
        if value(record, name) is None:
            label = FIELD_LABELS.get(name, name)
            out.append(flag(AGENT, "REQUIRED_FIELD_MISSING", HIGH,
                            f"Cori could not read the {label} on the invoice. Enter it from the PDF before the "
                            f"invoice can be paid.", field=name))
    return out


def field_confidence(record: dict, cfg: ReviewConfig, ocr_used: bool) -> list[dict]:
    out = []
    for name in cfg.confidence_checked_fields:
        f = record.get(name) or {}
        if f.get("value") is None or f.get("confidence") is None:
            continue
        if f["confidence"] < cfg.min_field_confidence:
            label = FIELD_LABELS.get(name, name)
            where = f" on line {f['source_line']}" if f.get("source_line") else ""
            source = "scanned page" if ocr_used else "PDF"
            out.append(flag(AGENT, "LOW_FIELD_CONFIDENCE", MEDIUM,
                            f"The {label} was read as {shown(name, f['value'])}{where} with only "
                            f"{f['confidence']:.1%} confidence from the {source}. Check it against the page image "
                            f"and correct it if needed.", field=name, confidence=f["confidence"]))
    return out


def arithmetic(record: dict, cfg: ReviewConfig) -> list[dict]:
    ccy = value(record, "currency")
    sub, tax, total = money(record, "subtotal"), money(record, "tax"), money(record, "total")
    amounts = [Decimal(li["amount"]) if li.get("amount") is not None else None
               for li in record.get("line_items", [])]
    out = []
    lines = check_lines_sum(amounts, sub, tax, total, ccy, cfg.amount_tolerance_minor_units)
    if lines["passed"] is False:
        out.append(flag(AGENT, "LINES_DO_NOT_ADD_UP", HIGH,
                        f"{lines['message']} Check the amounts against the PDF; if the invoice itself is wrong, "
                        f"ask the vendor for a corrected invoice."))
    totals = check_total(sub, tax, total, ccy, cfg.amount_tolerance_minor_units)
    if totals["passed"] is False and total is not None:
        out.append(flag(AGENT, "TOTAL_DOES_NOT_ADD_UP", HIGH,
                        f"{totals['message']} Check the amounts against the PDF; if the invoice itself is wrong, "
                        f"ask the vendor for a corrected invoice."))
    return out


def iban_checksum(record: dict) -> list[dict]:
    res = check_iban(value(record, "iban"))
    if res["passed"] is False:
        return [flag(AGENT, "IBAN_INVALID", HIGH,
                     f"{res['message']} Do not pay to this account. Check the IBAN on the PDF, and if it is "
                     f"printed that way, confirm the bank details with the vendor through a known contact.")]
    return []


def vendor_currency(record: dict, vendor: dict | None) -> list[dict]:
    ccy = value(record, "currency")
    if vendor is None or not ccy or not vendor.get("default_currency") or ccy == vendor["default_currency"]:
        return []
    return [flag(AGENT, "CURRENCY_NOT_VENDOR_DEFAULT", MEDIUM,
                 f"The invoice is in {ccy}, but {vendor['name']} normally bills in {vendor['default_currency']}. "
                 f"Confirm the currency with the vendor or the responsible attorney before paying.",
                 invoice_currency=ccy, vendor_currency=vendor["default_currency"])]


def invoice_date(record: dict, cfg: ReviewConfig, today: date) -> list[dict]:
    raw = value(record, "invoice_date")
    if not raw:
        return []
    d = date.fromisoformat(raw)
    if d > today:
        return [flag(AGENT, "INVOICE_DATE_IN_FUTURE", MEDIUM,
                     f"The invoice is dated {d:%d %b %Y}, which is in the future. Check the date on the PDF; "
                     f"if it is printed that way, ask the vendor to reissue the invoice.")]
    if d < today - timedelta(days=cfg.max_invoice_age_days):
        return [flag(AGENT, "INVOICE_OLD", LOW,
                     f"The invoice is dated {d:%d %b %Y}, more than {cfg.max_invoice_age_days} days ago. "
                     f"Check that it has not already been paid through another channel.")]
    return []


def injection(lines: list[dict]) -> list[dict]:
    hits = scan_for_injection("\n".join(ln["text"] for ln in lines))
    if not hits:
        return []
    return [flag(AGENT, "INSTRUCTIONS_IN_INVOICE", HIGH,
                 f"The invoice contains text addressed to automated systems (\"{hits[0][:80]}\"). Cori ignored "
                 f"it, but treat the invoice as suspicious and review every field by hand.", matches=hits)]


def run_verify(record: dict, vendor: dict | None, lines: list[dict], cfg: ReviewConfig,
               today: date | None = None, ocr_used: bool = False) -> list[dict]:
    today = today or date.today()
    return (required_fields(record, cfg) + field_confidence(record, cfg, ocr_used) + arithmetic(record, cfg)
            + iban_checksum(record) + vendor_currency(record, vendor) + invoice_date(record, cfg, today)
            + injection(lines))
