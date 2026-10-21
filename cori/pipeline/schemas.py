"""InvoicePipeline output, as Cori receives it.

``PipelineExtraction`` mirrors the Stage 3 JSON schema that InvoicePipeline
stores in ``INVOICE_EXTRACTIONS.EXTRACTION_JSON`` (see the pipeline's
``Stage3Worker/ExtractionPromptBuilder.cs``). Every field is optional and
unknown keys are ignored, because the JSON is model output.

``PipelineSubmission`` is the payload of ``POST /invoices/from-pipeline``;
``PipelineInput`` is the stored form the invoice graph reads.
"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator

from cori.currency.parsing import parse_amount


def _to_text(v: Any) -> str | None:
    """Model output sometimes returns a number where a string belongs (invoice 12345)."""
    if v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float, Decimal)):
        return str(v)
    raise ValueError(f"expected text, got {type(v).__name__}")


def _to_decimal(v: Any) -> Decimal | None:
    """Numbers as JSON numbers (parsed as Decimal) or, defensively, as printed text."""
    if v is None or isinstance(v, Decimal):
        return v
    if isinstance(v, bool):
        raise ValueError("expected a number")
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, str):
        return parse_amount(v)
    raise ValueError(f"expected a number, got {type(v).__name__}")


Text = Annotated[str | None, BeforeValidator(_to_text)]
Number = Annotated[Decimal | None, BeforeValidator(_to_decimal)]


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="ignore")


class PipelineBankDetails(_Lenient):
    account_name: Text = None
    bank_name: Text = None
    bank_address: Text = None
    iban: Text = None
    bic: Text = None
    account_number: Text = None
    routing_number: Text = None
    sort_code: Text = None
    bsb: Text = None
    branch: Text = None


class PipelineAmount(_Lenient):
    currency: Text = None
    amount: Number = None
    role: Text = None  # vendor_currency | client_equivalent
    exchange_rate: Number = None
    bank_details: PipelineBankDetails | None = None


class PipelineLineItem(_Lenient):
    description: Text = None
    quantity: Number = None
    unit_price: Number = None
    total: Number = None
    currency: Text = None


class PipelineExtraction(_Lenient):
    vendor_name: Text = None
    vendor_address: Text = None
    vendor_postal_code: Text = None
    vendor_country: Text = None
    invoice_number: Text = None
    invoice_date: Text = None
    client_reference: Text = None
    client_reference_label: Text = None
    description: Text = None
    amounts: list[PipelineAmount] = Field(default_factory=list)
    line_items: list[PipelineLineItem] | None = None  # null = not extracted by the pipeline
    extraction_notes: Text = None
    custom_fields: dict[str, Text] | None = None

    @field_validator("amounts", mode="before")
    @classmethod
    def _null_amounts(cls, v):
        return [] if v is None else v


CheckResultValue = Literal["PASS", "WARN", "FAIL", "SKIP"]


class PipelineCheck(BaseModel):
    """One INVOICE_CHECKS row from pipeline Stage 4."""
    check_name: str = Field(..., min_length=1, max_length=100, examples=["line_item_sum"])
    result: CheckResultValue
    detail: str | None = Field(None, max_length=2000)

    @field_validator("result", mode="before")
    @classmethod
    def _upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v


def loads_exact(text: str) -> Any:
    """json.loads keeping every non-integer JSON number as an exact Decimal."""
    return json.loads(text, parse_float=Decimal)


def dumps_exact(obj: Any) -> str:
    """json.dumps that writes Decimal values as JSON numbers without going through float."""
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError(f"not a finite number: {obj}")
        return str(obj)
    if isinstance(obj, dict):
        return "{" + ", ".join(f"{json.dumps(str(k), ensure_ascii=False)}: {dumps_exact(v)}"
                               for k, v in obj.items()) + "}"
    if isinstance(obj, (list, tuple)):
        return "[" + ", ".join(dumps_exact(v) for v in obj) + "]"
    return json.dumps(obj, ensure_ascii=False)


class PipelineSubmission(BaseModel):
    """What InvoicePipeline (or the GEX integration) sends with each document."""
    doc_id: int = Field(..., description="DOCUMENTS.DOC_ID in the pipeline database")
    prep_key: int | None = Field(None, description="DOCUMENTS.PREP_KEY (invoice_batch_prep key)")
    batch_key: int | None = Field(None, description="DOCUMENTS.BATCH_KEY")
    client_key: int | None = Field(None, description="DOCUMENTS.CLIENT_KEY (gex.client.object_key)")
    extraction_id: int | None = Field(None, description="INVOICE_EXTRACTIONS.EXTRACTION_ID")
    model_name: str | None = Field(None, max_length=100, examples=["gpt-5-nano"])
    extraction: dict[str, Any] | str = Field(
        ..., description="INVOICE_EXTRACTIONS.EXTRACTION_JSON, as a JSON object or as the raw CLOB string")
    validation_status: Literal["PASS", "WARN", "FAIL"] | None = Field(
        None, description="INVOICE_FACTS.VALIDATION_STATUS from pipeline Stage 4")
    checks: list[PipelineCheck] = Field(default_factory=list, description="INVOICE_CHECKS rows from Stage 4")
    original_filename: str | None = Field(None, max_length=255)

    @field_validator("validation_status", mode="before")
    @classmethod
    def _upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("extraction")
    @classmethod
    def _parseable(cls, v):
        if isinstance(v, str):
            try:
                parsed = loads_exact(v)
            except ValueError as exc:
                raise ValueError(f"extraction is not valid JSON: {exc}") from None
            if not isinstance(parsed, dict):
                raise ValueError("extraction must be a JSON object")
        return v

    def extraction_text(self) -> str:
        """The extraction exactly as received (string), or serialized without losing precision."""
        if isinstance(self.extraction, str):
            return self.extraction
        return dumps_exact(self.extraction)


class PipelineInput(BaseModel):
    """A stored pipeline submission (AGENT_PIPELINE_INPUTS row)."""
    invoice_id: int
    doc_id: int
    prep_key: int | None = None
    batch_key: int | None = None
    client_key: int | None = None
    extraction_id: int | None = None
    model_name: str | None = None
    extraction_json: str
    validation_status: str | None = None
    checks: list[PipelineCheck] = Field(default_factory=list)
    received_at: datetime | None = None

    def keys(self) -> dict[str, Any]:
        return self.model_dump(mode="json", include={"doc_id", "prep_key", "batch_key", "client_key",
                                                     "extraction_id", "model_name"})
