"""InvoicePipeline output -> Cori extraction, and Stage 4 checks -> reasons (pure, no DB)."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from cori.config import PipelineConfig
from cori.currency.parsing import parse_amount
from cori.models.schemas import Severity
from cori.legacy.pipeline.adapter import (
    parse_extraction, pipeline_extractor_result, pipeline_reasons, printed, to_extracted_invoice,
)
from cori.legacy.pipeline.schemas import PipelineInput, PipelineSubmission, dumps_exact, loads_exact

CFG = PipelineConfig(enabled=True)

EXTRACTION = {
    "vendor_name": "Kessler & Partner GmbH",
    "vendor_address": "Frankfurt am Main, Germany",
    "vendor_country": "Germany",
    "invoice_number": "KP-2026-5002",
    "invoice_date": "2026-10-14",
    "client_reference": "2024-0301",
    "client_reference_label": "Your Ref",
    "description": "Advice on a share purchase agreement",
    "amounts": [
        {"currency": "USD", "amount": 30000.5, "role": "client_equivalent", "exchange_rate": None,
         "bank_details": {"iban": "US00 WRONG", "bic": "WRONGUS33"}},
        {"currency": "eur", "amount": 27790.31, "role": "vendor_currency", "exchange_rate": None,
         "bank_details": {"account_name": "Kessler & Partner GmbH", "bank_name": "Rheinland Handelsbank AG",
                          "iban": "DE12 3704 0044 0532 0130 00", "bic": "RHBKDEFFXXX"}},
    ],
    "line_items": [
        {"description": "Draft SPA", "quantity": 10.5, "unit_price": 561.6, "total": 5896.8, "currency": "EUR"},
        {"description": "Due diligence", "quantity": 1.234, "unit_price": 1000, "total": 1234, "currency": "EUR"},
    ],
    "extraction_notes": None,
    "custom_fields": None,
}


def _ext(**overrides):
    return parse_extraction(json.dumps({**EXTRACTION, **overrides}))


def _input(**overrides) -> PipelineInput:
    base = dict(invoice_id=900001, doc_id=42, extraction_id=7, model_name="gpt-5-nano",
                extraction_json=json.dumps(EXTRACTION), validation_status="PASS", checks=[])
    return PipelineInput(**{**base, **overrides})


# ----------------------------------------------------------------------------
# field mapping
# ----------------------------------------------------------------------------
def test_maps_vendor_currency_amount_and_its_bank_details():
    inv, not_provided, notes = to_extracted_invoice(_ext(), CFG)
    assert inv.currency == "EUR" and inv.currency_evidence == "EUR"  # client_equivalent entry is ignored
    assert parse_amount(inv.total_amount, "EUR") == Decimal("27790.31")
    assert inv.bank_account == "DE12 3704 0044 0532 0130 00" and inv.swift_bic == "RHBKDEFFXXX"
    assert inv.bank_name == "Rheinland Handelsbank AG"
    assert inv.vendor_name == "Kessler & Partner GmbH" and inv.invoice_number == "KP-2026-5002"
    assert notes["amounts_received"] == 2 and notes["amount_used"]["role"] == "vendor_currency"
    assert {"subtotal", "tax_amount", "vendor_id", "due_date", "client_number"} <= set(not_provided)


def test_first_amount_used_when_no_vendor_currency_role():
    amounts = [{"currency": "GBP", "amount": 100, "role": None, "bank_details": None}]
    inv, _, _ = to_extracted_invoice(_ext(amounts=amounts), CFG)
    assert inv.currency == "GBP" and inv.bank_account is None


def test_no_amounts_leaves_total_and_currency_empty():
    inv, _, _ = to_extracted_invoice(_ext(amounts=None), CFG)
    assert inv.total_amount is None and inv.currency is None


def test_bank_account_falls_back_to_account_number():
    amounts = [{"currency": "USD", "amount": 10, "role": "vendor_currency",
                "bank_details": {"iban": None, "account_number": "0260095934471", "bic": "FMBKUS33"}}]
    inv, _, _ = to_extracted_invoice(_ext(amounts=amounts), CFG)
    assert inv.bank_account == "0260095934471"


def test_matter_number_prefers_custom_field_then_client_reference():
    inv, _, notes = to_extracted_invoice(_ext(custom_fields={"matter_number": "2025-1003"}), CFG)
    assert inv.matter_number == "2025-1003" and notes["matter_number_from"] == "custom_fields.matter_number"
    assert inv.customer_reference == "2024-0301"  # client_reference is still kept as context
    inv, _, notes = to_extracted_invoice(_ext(custom_fields={"matter_number": None}), CFG)
    assert inv.matter_number == "2024-0301" and notes["matter_number_from"] == "client_reference"
    inv, _, notes = to_extracted_invoice(_ext(client_reference=None), CFG)
    assert inv.matter_number is None and notes["matter_number_from"] is None


def test_custom_field_keys_are_configurable():
    cfg = PipelineConfig(enabled=True, matter_number_field="matter_id", client_number_field="client_code")
    inv, not_provided, _ = to_extracted_invoice(
        _ext(custom_fields={"matter_id": "2024-0101", "client_code": "C1001"}), cfg)
    assert inv.matter_number == "2024-0101" and inv.client_number == "C1001"
    assert "client_number" not in not_provided


def test_line_items_map_total_to_amount_and_null_becomes_empty():
    inv, _, notes = to_extracted_invoice(_ext(), CFG)
    assert [li.description for li in inv.line_items] == ["Draft SPA", "Due diligence"]
    assert notes["line_items_received"] == 2
    inv, _, notes = to_extracted_invoice(_ext(line_items=None), CFG)
    assert inv.line_items == [] and notes["line_items_received"] is None


def test_lenient_types_from_model_output():
    ext = _ext(invoice_number=12345, amounts=[{"currency": "USD", "amount": "1,234.56", "role": "vendor_currency"}],
               unexpected_key="ignored")
    assert ext.invoice_number == "12345" and ext.amounts[0].amount == Decimal("1234.56")


# ----------------------------------------------------------------------------
# amounts survive the trip through Cori's own parser
# ----------------------------------------------------------------------------
@pytest.mark.parametrize("value, currency, expected", [
    ("1500.000", "USD", Decimal("1500.00")),       # would read as 1,500,000 if passed through as text
    ("1500.000", None, Decimal("1500.000")),
    ("1.234", None, Decimal("1.234")),             # a quantity, not 1,234
    ("3135704", "JPY", Decimal("3135704")),
    ("123.456", "KWD", Decimal("123.456")),
    ("27790.31", "EUR", Decimal("27790.31")),
    ("0.5", None, Decimal("0.5")),
    ("1E+3", None, Decimal("1000")),
    ("-12.5", "USD", Decimal("-12.50")),
])
def test_printed_round_trips_through_parse_amount(value, currency, expected):
    assert parse_amount(printed(Decimal(value), currency), currency) == expected


def test_extractor_result_is_normalized_like_cori_extractors():
    res, notes = pipeline_extractor_result(_input(), CFG)
    assert res.status == "ok" and res.name == "pipeline" and res.method == "pipeline"
    assert res.provider == "invoice_pipeline" and res.model_name == "gpt-5-nano"
    assert res.prompt_version == "stage3#7" and res.raw_text == json.dumps(EXTRACTION)
    n = res.normalized
    assert n.total_amount == Decimal("27790.31") and n.currency == "EUR" and n.invoice_date == date(2026, 10, 14)
    assert n.bank_account == "DE12370400440532013000" and n.swift_bic == "RHBKDEFF"
    assert n.vendor_name_key == "kessler and partner" and n.vendor_country == "DE"
    assert n.matter_number == "2024-0301"
    assert [li.amount for li in n.line_items] == [Decimal("5896.80"), Decimal("1234.00")]
    assert n.line_items[1].quantity == Decimal("1.234") and not n.parse_errors
    assert "subtotal" in res.fields_not_provided and notes["context"]["client_reference_label"] == "Your Ref"


@pytest.mark.parametrize("raw", ['{"amounts": "oops"}', "[1, 2]", "not json"])
def test_unreadable_extraction_fails_the_source(raw):
    res, notes = pipeline_extractor_result(_input(extraction_json=raw), CFG)
    assert res.status == "failed" and "could not be read" in res.error and notes == {}


# ----------------------------------------------------------------------------
# Stage 4 checks -> reasons
# ----------------------------------------------------------------------------
def _checks(*rows):
    return [{"check_name": n, "result": r, "detail": d} for n, r, d in rows]


def test_fail_and_warn_block_by_default():
    inp = _input(validation_status="FAIL", checks=_checks(
        ("required_fields", "FAIL", "Missing required fields: amounts"),
        ("vendor_account_name_match", "WARN", "may indicate a third-party payment"),
        ("currency_code_format", "PASS", None), ("exchange_rate_consistency", "SKIP", "Not dual-currency")))
    reasons = {r.code: r for r in pipeline_reasons(inp, CFG)}
    assert set(reasons) == {"PIPELINE_REQUIRED_FIELDS", "PIPELINE_VENDOR_ACCOUNT_NAME_MATCH"}
    assert reasons["PIPELINE_REQUIRED_FIELDS"].severity == Severity.HIGH and reasons["PIPELINE_REQUIRED_FIELDS"].blocking
    warn = reasons["PIPELINE_VENDOR_ACCOUNT_NAME_MATCH"]
    assert warn.severity == Severity.MEDIUM and warn.blocking and warn.source == "pipeline"
    assert "third-party payment" in warn.message


def test_advisory_checks_are_notes():
    inp = _input(validation_status="WARN", checks=_checks(("line_item_sum", "WARN", "difference 922.69")))
    (r,) = pipeline_reasons(inp, CFG)
    assert r.code == "PIPELINE_LINE_ITEM_SUM" and not r.blocking and r.severity == Severity.LOW
    assert "advisory" in r.message


def test_block_on_is_configurable():
    inp = _input(validation_status="WARN", checks=_checks(("date_parseable", "WARN", "could not parse")))
    (r,) = pipeline_reasons(inp, PipelineConfig(enabled=True, block_on=["FAIL"]))
    assert not r.blocking and r.severity == Severity.LOW
    (r,) = pipeline_reasons(inp, CFG)
    assert r.blocking and r.severity == Severity.MEDIUM


def test_status_without_matching_check_rows_still_counts():
    (r,) = pipeline_reasons(_input(validation_status="FAIL", checks=[]), CFG)
    assert r.code == "PIPELINE_VALIDATION_FAIL" and r.blocking and r.severity == Severity.HIGH
    assert pipeline_reasons(_input(validation_status="PASS"), CFG) == []
    assert pipeline_reasons(None, CFG) == []


def test_extraction_notes_become_a_truncated_note():
    notes = "Total partially obscured by a stamp; please verify. " * 20
    (r,) = pipeline_reasons(_input(extraction_json=json.dumps({**EXTRACTION, "extraction_notes": notes})), CFG)
    assert r.code == "PIPELINE_NOTE" and not r.blocking and r.message.endswith("...")
    assert len(r.message) < 600


# ----------------------------------------------------------------------------
# submission payload
# ----------------------------------------------------------------------------
def test_submission_accepts_object_or_raw_clob_string():
    raw = '{"vendor_name": "X", "amounts": [{"currency": "USD", "amount": 1500.000}]}'
    as_text = PipelineSubmission(doc_id=1, extraction=raw)
    assert as_text.extraction_text() == raw  # stored exactly as received
    as_obj = PipelineSubmission.model_validate(loads_exact('{"doc_id": 1, "extraction": ' + raw + "}"))
    assert '"amount": 1500.000' in as_obj.extraction_text()  # no float round trip
    assert parse_extraction(as_obj.extraction_text()).amounts[0].amount == Decimal("1500.000")


def test_submission_rejects_bad_input():
    with pytest.raises(ValidationError):
        PipelineSubmission(doc_id=1, extraction="{not json")
    with pytest.raises(ValidationError):
        PipelineSubmission(doc_id=1, extraction="[1, 2]")
    with pytest.raises(ValidationError):
        PipelineSubmission.model_validate({"extraction": {}})  # doc_id is required
    with pytest.raises(ValidationError):
        PipelineSubmission(doc_id=1, extraction={}, checks=[{"check_name": "x", "result": "MAYBE"}])


def test_submission_normalizes_case():
    s = PipelineSubmission(doc_id=1, extraction={}, validation_status="warn",
                           checks=[{"check_name": "line_item_sum", "result": "warn"}])
    assert s.validation_status == "WARN" and s.checks[0].result == "WARN"


def test_dumps_exact_keeps_decimals_and_escapes_text():
    obj = {"a": Decimal("1500.000"), "b": [Decimal("1E+3"), None, True], "c": 'quote " and ü'}
    text = dumps_exact(obj)
    assert loads_exact(text) == obj and '"a": 1500.000' in text
