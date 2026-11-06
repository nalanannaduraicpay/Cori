"""InvoicePipeline-style payloads for the sample invoices (fictional data).

Each payload is what InvoicePipeline would send for one sample PDF: a Stage 3
extraction built from the same values ``generate.build_values`` prints on the
PDF, and Stage 4 check results computed with the pipeline's own rules
(``Stage4Worker/InternalValidator.cs``) for the checks that can be derived here.

Half the samples carry the matter number in ``custom_fields`` (as a client with
an ai_field_mapping entry would) and half only in ``client_reference``, so both
mapping paths are exercised.
"""
from __future__ import annotations

import re
from decimal import Decimal

from cori.legacy.samples import demo_data as D
from cori.legacy.samples.generate import build_values

MODEL_NAME = "gpt-5-nano"


def _extraction(spec: D.SampleSpec, v: dict, index: int) -> dict:
    vendor, matter = v["vendor"], v["matter"]
    # Stage 3 must return an ISO code; with only "$" printed the model has to guess one.
    ccy = "USD" if spec.currency_display == "symbol_only" else v["currency"]
    account = v["account"]
    iban = account if account[:2].isalpha() else None
    bank = {"account_name": vendor.name, "bank_name": v["bank_name"], "bank_address": None, "iban": iban,
            "bic": v["swift"], "account_number": None if iban else account, "routing_number": None,
            "sort_code": None, "bsb": None, "branch": None}
    custom = ({"matter_number": matter.matter_number, "client_number": matter.client_number}
              if index % 2 else None)
    return {
        "vendor_name": vendor.name,
        "vendor_address": f"{vendor.city}, {vendor.country_name}",
        "vendor_postal_code": None,
        "vendor_country": vendor.country_name,
        "invoice_number": v["invoice_number"],
        "invoice_date": v["invoice_date"].isoformat(),
        "client_reference": None if custom else matter.matter_number,
        "client_reference_label": None if custom else "Matter Number",
        "description": f"Legal services: {matter.description}"[:350],
        "amounts": [{"currency": ccy, "amount": v["total"], "role": "vendor_currency", "exchange_rate": None,
                     "bank_details": bank}],
        "line_items": [{"description": i["description"], "quantity": i["hours"], "unit_price": i["unit"],
                        "total": i["amount"], "currency": ccy} for i in v["items"]],
        "extraction_notes": None,
        "custom_fields": custom,
    }


def _check(name: str, result: str, detail: str | None = None) -> dict:
    return {"check_name": name, "result": result, "detail": detail}


def stage4_checks(ext: dict) -> list[dict]:
    """The nine Stage 4 checks, with the pipeline's rules for the ones that vary here."""
    amt = ext["amounts"][0]
    items = ext["line_items"] or []
    item_sum = sum((Decimal(i["total"]) for i in items), Decimal(0))
    expected = Decimal(amt["amount"])
    diff = abs(item_sum - expected)
    tolerance = max(Decimal("0.02"), expected * Decimal("0.01"))  # 1% or 0.02, as in CheckLineItemSum
    line_sum = (_check("line_item_sum", "PASS") if diff <= tolerance else
                _check("line_item_sum", "WARN", f"Line items sum to {item_sum:.2f} {amt['currency']}; "
                                                f"vendor_currency amount is {expected:.2f}; difference {diff:.2f}"))
    return [
        _check("required_fields", "PASS"),
        _check("date_parseable", "PASS"),
        _check("amount_positive", "PASS"),
        _check("vendor_currency_present", "PASS"),
        _check("currency_code_format", "PASS"),
        line_sum,
        _check("exchange_rate_consistency", "SKIP", "Not a dual-currency invoice"),
        _check("description_length", "PASS"),
        _check("vendor_account_name_match", "PASS"),
    ]


def validation_status(checks: list[dict]) -> str:
    results = {c["result"] for c in checks}
    return "FAIL" if "FAIL" in results else "WARN" if "WARN" in results else "PASS"


def build_payload(spec: D.SampleSpec, values: dict, index: int) -> dict:
    """A PipelineSubmission-shaped dict (amounts as Decimal) for one sample."""
    ext = _extraction(spec, values, index)
    checks = stage4_checks(ext)
    return {
        "doc_id": 1000 + index,
        "prep_key": 70000 + index,
        "batch_key": 4200,
        "client_key": int(re.sub(r"\D", "", values["matter"].client_number) or 0),
        "extraction_id": 5000 + index,
        "model_name": MODEL_NAME,
        "extraction": ext,
        "validation_status": validation_status(checks),
        "checks": checks,
        "original_filename": f"{spec.file_stem}.pdf",
    }


def payloads() -> dict[str, dict]:
    """{sample PDF file name: payload}, for the samples ``generate`` writes today."""
    return {f"{spec.file_stem}.pdf": build_payload(spec, build_values(spec, idx), idx)
            for idx, spec in enumerate(D.SAMPLES, start=1)}
