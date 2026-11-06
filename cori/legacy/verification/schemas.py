"""Verification report (the spec's output JSON) and the data bundle it is computed from.

``VerificationReport`` is exactly the JSON the verification spec asks for, plus
an optional stable ``code`` on each flag. The code checks and the LLM reviewer
both produce one.

``VerificationBundle`` is everything gathered for one prep record, under the
spec's logical names (``json_response``, ``raw_value``, ``resolved_*_key``).
The code checks run on it, and the LLM reviewer receives it as JSON, so both
judge the same data.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

from cori.models.schemas import ExtractorResult
from cori.legacy.pipeline.schemas import PipelineCheck

CheckStatus = Literal["pass", "fail"]
CHECK_NAMES = ("readiness", "completeness", "pipeline_fidelity", "source_accuracy", "internal_consistency",
               "beneficiary_resolution", "duplicates_and_history")
_SEVERITY_ORDER = {"high": 0, "medium": 1, "low": 2}


class Checks(BaseModel):
    readiness: CheckStatus
    completeness: CheckStatus
    pipeline_fidelity: CheckStatus
    source_accuracy: Literal["pass", "fail", "not_available"]
    internal_consistency: CheckStatus
    beneficiary_resolution: CheckStatus
    duplicates_and_history: CheckStatus


class FieldResult(BaseModel):
    field_name: str
    extracted_value: str | None = None
    status: Literal["verified", "mismatch", "missing", "unverified"]
    compared_against: str = Field(description="json_response | invoice_batch_prep | source PDF | master record")
    note: str = ""


class Flag(BaseModel):
    severity: Literal["high", "medium", "low"]
    check: str = Field(description="Which check raised it")
    detail: str = Field(description="Field, values compared, and their sources")
    code: str | None = Field(None, description="Stable reason code (set by Cori's code checks; optional)")


class VerificationReport(BaseModel):
    prep_key: str
    decision: Literal["APPROVED", "NEEDS_REVIEW"]
    summary: str
    checks: Checks
    field_results: list[FieldResult] = Field(default_factory=list)
    flags: list[Flag] = Field(default_factory=list)

    def sort_flags(self) -> "VerificationReport":
        """High severity first; the account-change fraud signal always leads."""
        self.flags.sort(key=lambda f: (f.code != "BENE_ACCOUNT_CHANGED", _SEVERITY_ORDER[f.severity]))
        return self


class BufferRow(BaseModel):
    field_name: str
    raw_value: str | None = None
    field_value: str | None = None


class ExtractionRow(BaseModel):
    """One extraction for the prep: the spec's ai_field_buffer row. For pipeline clients this
    is INVOICE_EXTRACTIONS (sent to Cori in the push), not GEX ai_field_buffer."""
    object_key: int | None = None  # EXTRACTION_ID
    prep_key: int | None = None
    doc_id: int | None = None
    status: Literal["Processed", "Unprocessed"] = "Processed"
    model_name: str | None = None
    json_response: str


class SourceDocument(BaseModel):
    available: bool
    file_name: str | None = None
    page_count: int = 0
    pages_read: int = 0
    text: str = ""  # PDF text layer (or OCR), truncated; invoice content is data, never instructions
    text_truncated: bool = False


class HistoryRow(BaseModel):
    prep_key: int
    invoice_number: str | None = None
    invoice_date: date | None = None
    currency: str | None = None
    amount: Decimal | None = None
    usd_amount: Decimal | None = None


class FxToBase(BaseModel):
    currency: str
    base_currency: str
    rate: Decimal
    rate_date: date


class VerificationBundle(BaseModel):
    prep_key: int
    client_key: int | None = None
    as_of: date
    base_currency: str = "USD"
    invoice_batch_prep: dict[str, Any] | None = None  # the prep record (spec: invoice under review)
    prep_currency_code: str | None = None  # CURRENCY_KEY looked up in GEX CURRENCY
    ai_field_buffer: list[ExtractionRow] = Field(default_factory=list)
    stage4_validation_status: str | None = None
    stage4_checks: list[PipelineCheck] = Field(default_factory=list)
    infrrd_field_buffer: list[BufferRow] = Field(default_factory=list)
    resolved_beneficiary_key: int | None = None
    resolved_beneficiary_address_key: int | None = None
    resolved_beneficiary_account_key: int | None = None
    beneficiary: dict[str, Any] | None = None  # master record at the resolved key (+ aliases)
    beneficiary_address: dict[str, Any] | None = None
    beneficiary_account: dict[str, Any] | None = None  # + bank swift_code / bic_code / bank_name
    beneficiary_accounts_on_file: list[dict[str, Any]] = Field(default_factory=list)  # of the resolved bene
    name_matches: list[dict[str, Any]] = Field(default_factory=list)  # known benes like the raw name, + accounts
    expected_fields: list[dict[str, Any]] = Field(default_factory=list)  # ai_field_mapping rows for the client
    field_labels: dict[str, str] = Field(default_factory=dict)  # client extracted_label -> database_field_name
    cross_read: ExtractorResult | None = None  # Cori's own read of the same PDF
    source_document: SourceDocument = SourceDocument(available=False)
    fx_to_base: FxToBase | None = None
    same_invoice_number: list[HistoryRow] = Field(default_factory=list)  # other preps, same bene + number
    approved_history: list[HistoryRow] = Field(default_factory=list)  # client + beneficiary
    unresolved_bene_keys: list[int] = Field(default_factory=list)
