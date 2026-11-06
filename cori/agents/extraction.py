"""Extraction agent: numbered LiteParse lines -> invoice fields with sources.

The model (or the offline mock) returns each field as printed plus the number
of the line it came from. Everything after that is deterministic code:

* values are normalized (ISO date, ISO currency, Decimal amounts, compact IBAN/SWIFT);
* each field's confidence is the LiteParse confidence of the items on the cited
  line that hold the value (native text counts as 1.0), capped at
  ``extraction.confidence_cap``; a value that cannot be found on its line is
  looked up on the other lines, and failing that scores 0.5;
* self-checks run (IBAN mod-97, lines = subtotal, subtotal + tax = total).

The stored record (``cori_documents.extracted_json``) has one entry per field,
``{"value", "confidence", "source_line", "raw"}``, plus ``line_items``,
``self_checks`` and ``extraction`` (provider, model, prompt version, usage).
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date
from decimal import Decimal

from pydantic import BaseModel

from cori.config import Settings, get_settings
from cori.consensus.normalize import normalize_date
from cori.currency.parsing import AmountParseError, parse_amount
from cori.parsing.lines import numbered_text, value_confidence
from cori.prompts.registry import load_prompt
from cori.rules.banking import compact
from cori.rules.checks import check_iban, check_lines_sum, check_total

log = logging.getLogger(__name__)

SCALAR_FIELDS = ("vendor_name", "invoice_number", "invoice_date", "currency", "your_ref",
                 "subtotal", "tax", "total", "iban", "swift")
AMOUNT_FIELDS = ("subtotal", "tax", "total")
UNVERIFIED_CONFIDENCE = 0.5  # the value is not on any line the parser produced


class ExtractionError(RuntimeError):
    """The extraction agent could not produce fields for this document."""


# --- what the model returns ---------------------------------------------------
class FieldRead(BaseModel):
    value: str | None
    line: int | None


class LineItemRead(BaseModel):
    description: str
    matter_ref: str | None
    amount: str | None
    line: int | None


class InvoiceRead(BaseModel):
    vendor_name: FieldRead
    invoice_number: FieldRead
    invoice_date: FieldRead
    currency: FieldRead
    your_ref: FieldRead
    subtotal: FieldRead
    tax: FieldRead
    total: FieldRead
    iban: FieldRead
    swift: FieldRead
    line_items: list[LineItemRead]


# --- readers -------------------------------------------------------------------
def read_with_claude(system: str, numbered: str, settings: Settings) -> tuple[InvoiceRead, dict]:
    import anthropic

    cfg = settings.extraction
    model = settings.extraction_model
    client = anthropic.Anthropic(timeout=180.0, max_retries=2)
    try:
        resp = client.beta.messages.parse(
            model=model,
            max_tokens=cfg.max_tokens,
            system=system,
            messages=[{"role": "user", "content": f"Invoice text:\n\n{numbered}"}],
            output_format=InvoiceRead,
            output_config={"effort": cfg.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # a declined request is re-run on Anthropic's recommended fallback model
        )
    except anthropic.AuthenticationError as exc:
        raise ExtractionError("The Anthropic API key in .env was rejected (ANTHROPIC_API_KEY).") from exc
    except anthropic.RateLimitError as exc:
        raise ExtractionError("The Anthropic API rate limit was reached; try the document again shortly.") from exc
    except anthropic.APIStatusError as exc:
        raise ExtractionError(f"The Anthropic API returned an error ({exc.status_code}): {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise ExtractionError("Could not reach the Anthropic API (network or proxy problem).") from exc
    meta = {"provider": "anthropic", "model": resp.model, "requested_model": model, "effort": cfg.effort,
            "stop_reason": resp.stop_reason, "request_id": getattr(resp, "_request_id", None),
            "usage": {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens}}
    if resp.stop_reason == "refusal":
        raise ExtractionError("The model declined to read this document; enter it manually.")
    if resp.stop_reason == "max_tokens":
        raise ExtractionError(f"The model's answer was cut off at {cfg.max_tokens} tokens; the invoice is too long.")
    if resp.parsed_output is None:
        raise ExtractionError("The model's answer did not match the field schema.")
    return resp.parsed_output, meta


def read_fields(lines: list[dict], settings: Settings) -> tuple[InvoiceRead, dict]:
    prompt = load_prompt(settings.extraction.prompt)
    numbered = numbered_text(lines)
    provider = settings.llm_provider
    if provider == "mock":
        from cori.llm.mock_lines import read_lines
        return read_lines(lines), {"provider": "mock", "model": "mock-line-reader-v1"}
    if provider == "anthropic":
        return read_with_claude(prompt.text, numbered, settings)
    raise ExtractionError(f"LLM_PROVIDER={provider} is not supported for extraction; use anthropic or mock.")


# --- post-processing -------------------------------------------------------------
def _line_lookup(lines: list[dict]) -> dict[int, dict]:
    return {ln["n"]: ln for ln in lines}


def locate(raw: str | None, cited: int | None, by_n: dict[int, dict]) -> tuple[float, int | None]:
    """(confidence, source line) for a value as printed."""
    line = by_n.get(cited) if cited is not None else None
    if line is not None:
        conf = value_confidence(line, raw)
        if conf is not None:
            return conf, cited
    for n, other in by_n.items():  # cited the wrong line: find where the value actually is
        conf = value_confidence(other, raw)
        if conf is not None:
            return conf, n
    if line is not None:  # e.g. a date printed 01.11.2026 and returned as 2026-11-01
        return line["confidence"], cited
    return UNVERIFIED_CONFIDENCE, cited


def _date(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip()).isoformat()
    except ValueError:
        pass
    try:
        d = normalize_date(raw)
        return d.isoformat() if d else None
    except ValueError:
        return None


def _amount(raw: str | None, currency: str | None) -> Decimal | None:
    if not raw:
        return None
    try:
        return parse_amount(raw, currency)
    except AmountParseError:
        return None


def _currency(raw: str | None) -> str | None:
    s = (raw or "").strip().upper()
    return s if re.fullmatch(r"[A-Z]{3}", s) else None


def normalize_field(name: str, raw: str | None, currency: str | None):
    if raw is None or not str(raw).strip():
        return None
    raw = str(raw).strip()
    if name == "invoice_date":
        return _date(raw)
    if name == "currency":
        return _currency(raw)
    if name in AMOUNT_FIELDS:
        amount = _amount(raw, currency)
        return str(amount) if amount is not None else None
    if name in ("iban", "swift"):
        return compact(raw) or None
    return re.sub(r"\s+", " ", raw)


def build_record(read: InvoiceRead, lines: list[dict], cap: float, tolerance_units: int = 1) -> dict:
    by_n = _line_lookup(lines)
    currency = _currency(read.currency.value)
    record: dict = {}
    for name in SCALAR_FIELDS:
        f: FieldRead = getattr(read, name)
        value = normalize_field(name, f.value, currency)
        if value is None:
            record[name] = {"value": None, "confidence": 0.0, "source_line": None, "raw": f.value}
            continue
        conf, source = locate(f.value, f.line, by_n)
        record[name] = {"value": value, "confidence": round(min(conf, cap), 4), "source_line": source,
                        "raw": f.value}
    items = []
    for li in read.line_items:
        amount = _amount(li.amount, currency)
        conf, source = locate(li.amount or li.description, li.line, by_n)
        items.append({"description": li.description.strip(), "matter_ref": (li.matter_ref or "").strip() or None,
                      "amount": str(amount) if amount is not None else None, "raw_amount": li.amount,
                      "confidence": round(min(conf, cap), 4), "source_line": source})
    record["line_items"] = items
    record["self_checks"] = self_checks(record, tolerance_units)
    return record


def decimal_value(record: dict, name: str) -> Decimal | None:
    v = (record.get(name) or {}).get("value")
    return Decimal(v) if v is not None else None


def self_checks(record: dict, tolerance_units: int = 1) -> dict:
    ccy = (record.get("currency") or {}).get("value")
    sub, tax, total = (decimal_value(record, n) for n in AMOUNT_FIELDS)
    amounts = [Decimal(li["amount"]) if li["amount"] is not None else None for li in record.get("line_items", [])]
    return {"iban_checksum": check_iban((record.get("iban") or {}).get("value")),
            "lines_sum": check_lines_sum(amounts, sub, tax, total, ccy, tolerance_units),
            "total": check_total(sub, tax, total, ccy, tolerance_units)}


def extract(lines: list[dict], settings: Settings | None = None) -> dict:
    """Read the fields of one parsed document. Raises ExtractionError."""
    settings = settings or get_settings()
    if not lines:
        raise ExtractionError("No text could be read from the document (empty page or failed OCR).")
    started = time.monotonic()
    read, meta = read_fields(lines, settings)
    record = build_record(read, lines, settings.extraction.confidence_cap,
                          settings.review.amount_tolerance_minor_units)
    record["extraction"] = {**meta, "prompt_version": load_prompt(settings.extraction.prompt).version_tag,
                            "duration_ms": round((time.monotonic() - started) * 1000),
                            "raw": read.model_dump(mode="json")}
    return record
