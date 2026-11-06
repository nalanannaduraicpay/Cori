"""InvoicePipeline output -> Cori's extraction schema (plain Python, no LLM).

The pipeline's Stage 3 JSON becomes one more extractor result, named
``pipeline``. It goes through the same ``normalize_extraction`` as Cori's own
extractors, then into consensus next to Cori's cross-check extractor, so the
"two independent reads must agree on every critical field" rule still holds.

Stage 4 check results become routing reasons (``pipeline_reasons``).
"""
from __future__ import annotations

import re
import time
from decimal import Decimal

from pydantic import ValidationError

from cori.config import PipelineConfig
from cori.consensus.normalize import normalize_extraction
from cori.currency.parsing import quantize
from cori.currency.reference import get_currency
from cori.models.schemas import ExtractedInvoice, ExtractedLineItem, ExtractorResult, Reason, Severity
from cori.legacy.pipeline.schemas import PipelineAmount, PipelineExtraction, PipelineInput, loads_exact

NAME = "pipeline"
METHOD = "pipeline"
PROVIDER = "invoice_pipeline"
# ExtractedInvoice fields the Stage 3 schema has no slot for. Consensus ignores
# them for this source (non-critical fields only), so Cori's own read supplies them.
NOT_PROVIDED = ["subtotal", "tax_amount", "vendor_id", "due_date"]
_NOTE_LIMIT = 500


def parse_extraction(raw: str | dict) -> PipelineExtraction:
    data = loads_exact(raw) if isinstance(raw, str) else raw
    if not isinstance(data, dict):
        raise ValueError("pipeline extraction must be a JSON object")
    return PipelineExtraction.model_validate(data)


def printed(value: Decimal | None, currency: str | None = None) -> str | None:
    """Render a number as text that ``parse_amount`` reads back exactly.

    ``parse_amount`` treats one separator followed by exactly 3 digits as a
    thousands separator, so ``1500.000`` would come back as 1,500,000. Group the
    thousands with ',' and pad a bare 3-digit fraction to 4 digits."""
    if value is None:
        return None
    if currency and get_currency(currency):
        value = quantize(value, currency)
    s = f"{value:,f}"
    if "," not in s and "." in s and len(s.rsplit(".", 1)[1]) == 3:
        s += "0"
    return s


def _vendor_amount(amounts: list[PipelineAmount]) -> PipelineAmount | None:
    return next((a for a in amounts if (a.role or "").strip().lower() == "vendor_currency"), None) or \
        (amounts[0] if amounts else None)


def _custom(ext: PipelineExtraction, key: str) -> str | None:
    return ((ext.custom_fields or {}).get(key) or "").strip() or None


def to_extracted_invoice(ext: PipelineExtraction, cfg: PipelineConfig) -> tuple[ExtractedInvoice, list[str], dict]:
    """Return (invoice, fields this source does not provide, mapping notes for the audit trail)."""
    amt = _vendor_amount(ext.amounts)
    ccy = ((amt.currency or "").strip().upper() or None) if amt else None
    bank = amt.bank_details if amt else None

    matter = _custom(ext, cfg.matter_number_field)
    matter_from = f"custom_fields.{cfg.matter_number_field}" if matter else None
    if not matter and (ext.client_reference or "").strip():
        matter, matter_from = ext.client_reference.strip(), "client_reference"
    client = _custom(ext, cfg.client_number_field)

    not_provided = list(NOT_PROVIDED)
    if ext.custom_fields is None or cfg.client_number_field not in ext.custom_fields:
        not_provided.append("client_number")  # the client field was not requested for this client

    items = [ExtractedLineItem(description=li.description, quantity=printed(li.quantity),
                               unit_price=printed(li.unit_price, li.currency or ccy),
                               amount=printed(li.total, li.currency or ccy))
             for li in ext.line_items or []]
    inv = ExtractedInvoice(
        vendor_name=ext.vendor_name,
        vendor_country=ext.vendor_country,
        invoice_number=ext.invoice_number,
        invoice_date=ext.invoice_date,
        currency=ccy,
        currency_evidence=ccy,
        total_amount=printed(amt.amount, ccy) if amt else None,
        client_number=client,
        matter_number=matter,
        matter_number_source="invoice" if matter else None,
        bank_name=bank.bank_name if bank else None,
        bank_account=(bank.iban or bank.account_number) if bank else None,
        swift_bic=bank.bic if bank else None,
        line_items=items,
        customer_reference=ext.client_reference,
    )
    notes = {
        "amount_used": amt.model_dump(mode="json") if amt else None,
        "amounts_received": len(ext.amounts),
        "matter_number_from": matter_from,
        "line_items_received": None if ext.line_items is None else len(ext.line_items),
        "context": ext.model_dump(mode="json", include={"vendor_address", "vendor_postal_code", "description",
                                                         "client_reference_label", "extraction_notes"}),
    }
    return inv, not_provided, notes


def pipeline_extractor_result(inp: PipelineInput, cfg: PipelineConfig) -> tuple[ExtractorResult, dict]:
    """The pipeline's extraction as an extractor result, plus mapping notes for the audit trail."""
    started = time.perf_counter()
    base = dict(name=NAME, method=METHOD, provider=PROVIDER, model_name=inp.model_name or "unknown",
                prompt_version=f"stage3#{inp.extraction_id}" if inp.extraction_id is not None else "stage3",
                raw_text=inp.extraction_json, attempts=1)
    try:
        raw, not_provided, notes = to_extracted_invoice(parse_extraction(inp.extraction_json), cfg)
        normalized = normalize_extraction(raw)
    except (ValueError, ValidationError) as exc:
        error = f"pipeline extraction could not be read: {type(exc).__name__}: {exc}"
        return (ExtractorResult(**base, status="failed", error=error[:1000],
                                duration_ms=int((time.perf_counter() - started) * 1000)), {})
    return (ExtractorResult(**base, status="ok", raw=raw, normalized=normalized, fields_not_provided=not_provided,
                            duration_ms=int((time.perf_counter() - started) * 1000)), notes)


def _code(check_name: str) -> str:
    return "PIPELINE_" + (re.sub(r"[^A-Z0-9]+", "_", check_name.upper()).strip("_") or "CHECK")


def pipeline_reasons(inp: PipelineInput | None, cfg: PipelineConfig) -> list[Reason]:
    """Stage 4 WARN/FAIL results and the model's extraction notes as routing reasons.

    A result listed in ``block_on`` blocks advancement (FAIL = HIGH, WARN =
    MEDIUM) unless the check is in ``advisory_checks``; everything else is a
    LOW note."""
    if inp is None:
        return []
    block_on = {r.upper() for r in cfg.block_on}
    advisory = set(cfg.advisory_checks)
    reasons: list[Reason] = []
    for c in inp.checks:
        if c.result not in ("FAIL", "WARN"):
            continue
        is_advisory = c.check_name in advisory
        blocking = c.result in block_on and not is_advisory
        severity = (Severity.HIGH if c.result == "FAIL" else Severity.MEDIUM) if blocking else Severity.LOW
        message = f"Invoice Pipeline check '{c.check_name}' returned {c.result}"
        message += f": {c.detail}" if c.detail else "."
        if is_advisory:
            message += " (advisory: Cori runs its own check for this)"
        reasons.append(Reason(code=_code(c.check_name), source="pipeline", severity=severity, message=message,
                              blocking=blocking))

    status = inp.validation_status
    if status in ("FAIL", "WARN") and not any(c.result == status for c in inp.checks):
        blocking = status in block_on
        severity = (Severity.HIGH if status == "FAIL" else Severity.MEDIUM) if blocking else Severity.LOW
        reasons.append(Reason(code=f"PIPELINE_VALIDATION_{status}", source="pipeline", severity=severity,
                              blocking=blocking,
                              message=f"Invoice Pipeline validation status is {status}, but no {status} check "
                                      "results were sent."))

    try:
        notes = (parse_extraction(inp.extraction_json).extraction_notes or "").strip()
    except (ValueError, ValidationError):
        notes = ""  # the extractor result already reports the unreadable extraction
    if notes:
        if len(notes) > _NOTE_LIMIT:
            notes = notes[:_NOTE_LIMIT].rstrip() + "..."
        reasons.append(Reason(code="PIPELINE_NOTE", source="pipeline", severity=Severity.LOW, blocking=False,
                              message=f"Invoice Pipeline extraction note: {notes}"))
    return reasons
