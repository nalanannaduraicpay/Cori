"""Collect everything verification needs for one prep record into a ``VerificationBundle``.

Reads GEX (read-only, ``cori/db/gex/repository.py``), Cori's stored pipeline
submissions and FX rates, plus the PDF Cori already loaded and Cori's own
cross-check read of it. No judgement happens here.
"""
from __future__ import annotations

from datetime import date

from rapidfuzz import fuzz

from cori.config import Settings
from cori.consensus.normalize import normalize_vendor_name
from cori.currency.fx import FxRateNotFound, FxService
from cori.legacy.db import repository as repo
from cori.legacy.db.gex import repository as gex
from cori.models.schemas import ExtractorResult
from cori.legacy.pdf import DocumentContent
from cori.legacy.pipeline.schemas import PipelineInput
from cori.legacy.verification.schemas import (
    BufferRow, ExtractionRow, FxToBase, HistoryRow, SourceDocument, VerificationBundle,
)

MAX_TEXT_CHARS = 20000
MAX_NAME_MATCHES = 5
RESOLVED_FIELDS = {"beneficiary_key": "resolved_beneficiary_key", "address_key": "resolved_beneficiary_address_key",
                   "entry_fx_account_key": "resolved_beneficiary_account_key"}
LEGACY_ACCOUNT_FIELD = "account_key"  # older GEX AI path


def _int(value: str | None) -> int | None:
    try:
        return int(str(value).strip()) if value not in (None, "") else None
    except ValueError:
        return None


def _value(rows: list[BufferRow], name: str) -> str | None:
    return next((r.raw_value for r in rows if r.field_name == name), None)


def _history(rows: list[dict], codes: dict[int, str | None]) -> list[HistoryRow]:
    out = []
    for r in rows:
        key = r.get("currency_key")
        if key is not None and key not in codes:
            codes[key] = gex.get_currency_code(key)
        out.append(HistoryRow(prep_key=r["object_key"], invoice_number=r.get("invoice_number"),
                              invoice_date=r.get("invoice_date"), currency=codes.get(key),
                              amount=r.get("entry_fx_amount"), usd_amount=r.get("usd_amount")))
    return out


def _name_matches(raw_name: str | None, threshold: int) -> list[dict]:
    """Known beneficiaries whose name or alias is like the name on the invoice, with their accounts."""
    key = normalize_vendor_name(raw_name)
    if not key:
        return []
    scored = []
    for b in gex.find_beneficiaries_by_name(raw_name):
        names = [b["name"], *b.get("aliases", [])]
        score = max(fuzz.token_sort_ratio(key, normalize_vendor_name(n) or "") for n in names)
        if score >= threshold:
            scored.append({**b, "match_score": round(score, 1), "accounts": gex.get_bene_accounts(b["object_key"])})
    scored.sort(key=lambda b: -b["match_score"])
    return scored[:MAX_NAME_MATCHES]


def _fx(currency: str | None, on: date, settings: Settings) -> FxToBase | None:
    if not currency:
        return None
    try:
        used = FxService(repo.get_fx_rate_to_usd).get_rate(currency, settings.base_currency, on)
    except (FxRateNotFound, ValueError):
        return None
    return FxToBase(currency=currency, base_currency=settings.base_currency, rate=used.rate, rate_date=used.rate_date)


def build_bundle(pipeline: PipelineInput, document: DocumentContent | None, cross_read: ExtractorResult | None,
                 settings: Settings, file_name: str | None = None, today: date | None = None) -> VerificationBundle:
    prep_key = pipeline.prep_key
    today = today or date.today()
    prep = gex.get_prep(prep_key)
    batch = gex.get_batch(prep.get("batch_key")) if prep else None
    client_key = pipeline.client_key if pipeline.client_key is not None else (batch or {}).get("client_key")

    extractions = [ExtractionRow(object_key=r.get("extraction_id"), prep_key=r.get("prep_key"), doc_id=r.get("doc_id"),
                                 model_name=r.get("model_name"), json_response=r["extraction_json"])
                   for r in repo.find_pipeline_inputs_by_prep(prep_key)]
    rows = [BufferRow(field_name=r["field_name"], raw_value=r.get("raw_value"), field_value=r.get("field_value"))
            for r in gex.get_buffer_rows(prep_key)]
    resolved = {spec: _int(_value(rows, field)) for field, spec in RESOLVED_FIELDS.items()}
    if resolved["resolved_beneficiary_account_key"] is None:
        resolved["resolved_beneficiary_account_key"] = _int(_value(rows, LEGACY_ACCOUNT_FIELD))

    bene_key = resolved["resolved_beneficiary_key"]
    bene = gex.get_beneficiary(bene_key)
    if bene:
        bene["aliases"] = gex.get_aliases(bene["object_key"])
    account = gex.get_account(resolved["resolved_beneficiary_account_key"])
    if account:
        bank = gex.get_bank(account.get("benebank_key")) or {}
        account.update(swift_code=bank.get("swift_code"), bic_code=bank.get("bic_code"), bank_name=bank.get("name"))

    expected = gex.get_expected_fields(client_key)
    codes: dict[int, str | None] = {}
    invoice_number = _value(rows, "invoice_number")
    same_number = gex.find_same_invoice_number(bene_key, invoice_number, prep_key) \
        if bene_key is not None and invoice_number else []
    history = gex.get_approved_history(client_key, bene_key, prep_key,
                                       settings.verification.history_requires_batch_approved) \
        if bene_key is not None and client_key is not None else []

    try:
        on = date.fromisoformat((_value(rows, "invoice_date") or "")[:10])
    except ValueError:
        on = today
    text = document.guardrail_text if document else ""
    return VerificationBundle(
        prep_key=prep_key, client_key=client_key, as_of=today, base_currency=settings.base_currency,
        invoice_batch_prep=prep,
        prep_currency_code=gex.get_currency_code(prep.get("currency_key")) if prep else None,
        ai_field_buffer=extractions,
        stage4_validation_status=pipeline.validation_status, stage4_checks=pipeline.checks,
        infrrd_field_buffer=rows, **resolved,
        beneficiary=bene,
        beneficiary_address=gex.get_address(resolved["resolved_beneficiary_address_key"]),
        beneficiary_account=account,
        beneficiary_accounts_on_file=gex.get_bene_accounts(bene_key) if bene_key is not None else [],
        name_matches=_name_matches(_value(rows, "beneficiary_name"), settings.consensus.fuzzy_threshold),
        expected_fields=expected,
        field_labels={r["extracted_label"]: r["database_field_name"] for r in expected if r.get("is_global") != -1},
        cross_read=cross_read.model_copy(update={"raw_text": None}) if cross_read else None,
        source_document=SourceDocument(
            available=document is not None, file_name=file_name,
            page_count=document.page_count if document else 0,
            pages_read=min(document.page_count, settings.pdf.max_pages) if document else 0,
            text=text[:MAX_TEXT_CHARS], text_truncated=len(text) > MAX_TEXT_CHARS),
        fx_to_base=_fx((_value(rows, "currency") or "").strip().upper() or None, on, settings),
        same_invoice_number=_history(same_number, codes),
        approved_history=_history(history, codes),
        unresolved_bene_keys=settings.gex.unresolved_bene_keys,
    )
