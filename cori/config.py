"""Configuration: config.yaml (behaviour) + .env (secrets/connections)."""
from __future__ import annotations

import os
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


class ExtractorConfig(BaseModel):
    enabled: bool = True
    method: str = "text"  # vision | ocr | text
    provider: str = "default"
    model: str = "default"
    prompt: str = "extractor_text.v1"


class ConsensusConfig(BaseModel):
    fuzzy_threshold: int = 90
    critical_fields: list[str] = Field(default_factory=lambda: [
        "total_amount", "currency", "vendor_name", "invoice_number",
        "matter_number", "bank_account", "swift_bic"])
    line_items_critical: bool = True


class ValidationConfig(BaseModel):
    duplicate_window_days: int = 30
    max_invoice_age_days: int = 365
    amount_tolerance_minor_units: int = 1


class AnomalyConfig(BaseModel):
    percentile: float = 95
    z_score: float = 3.0
    cold_start_min: int = 5
    global_max_total_usd: float = 50000
    rate_spike_pct: float = 30
    frequency_window_days: int = 30
    frequency_multiplier: float = 2.0
    frequency_min_count: int = 3
    similar_invoices_k: int = 5


class EmbeddingConfig(BaseModel):
    provider: str = "local"
    dim: int = 384


class SummaryConfig(BaseModel):
    use_llm: bool = True


class PdfConfig(BaseModel):
    render_dpi: int = 150
    max_pages: int = 5


class PipelineConfig(BaseModel):
    """Invoices that arrive with InvoicePipeline output (POST /invoices/from-pipeline)."""
    enabled: bool = False
    cross_check_extractor: str = "extractor_b"  # Cori's own second read of the same PDF
    matter_number_field: str = "matter_number"  # custom_fields key; falls back to client_reference
    client_number_field: str = "client_number"
    block_on: list[str] = Field(default_factory=lambda: ["FAIL", "WARN"])  # Stage 4 results that block
    # Stage 4 checks shown as notes only, because Cori runs a stricter version itself
    # (line_item_sum compares lines to the tax-inclusive total) or they do not bear on
    # approval (description_length is the GEX field limit).
    advisory_checks: list[str] = Field(default_factory=lambda: ["line_item_sum", "description_length"])


class GexConfig(BaseModel):
    """Read-only access to the GEX tables the pipeline writes (cori/db/gex)."""
    owner: str = ""  # schema prefix, e.g. GEX; empty = unqualified (dev simulation in Cori's schema)
    # Beneficiary keys GEX uses for "not found" (294105 not found AI bene, 270137 infrrd not found vendor)
    unresolved_bene_keys: list[int] = Field(default_factory=lambda: [294105, 270137])


class LlmReviewerConfig(BaseModel):
    enabled: bool = True
    provider: str = "default"
    model: str = "default"
    prompt: str = "cori_verifier.v1"


class VerificationConfig(BaseModel):
    """GEX verification of pipeline invoices (cori/verification). Rounding tolerance and
    invoice age come from ``validation``, deviation thresholds from ``anomaly``."""
    enabled: bool = False
    auto_approve_max_amount: Decimal = Decimal("50000")  # in base_currency
    min_prior_invoices: int = 5  # approved invoices for this client + beneficiary
    history_requires_batch_approved: bool = True
    # ai_field_mapping fields that are not required on every invoice
    optional_fields: list[str] = Field(default_factory=lambda: ["entry_usd_amount", "entry_usd_account_key"])
    llm_reviewer: LlmReviewerConfig = LlmReviewerConfig()


class ParserConfig(BaseModel):
    """LiteParse (cori/parsing). OCR language, server and tessdata come from .env."""
    pool_size: int | None = None  # worker processes for text-layer parses; None = CPU count - 1, 0 = in-process
    ocr_pool_size: int | None = None  # worker processes for OCR parses; None = half of pool_size
    parse_timeout: float = 30  # seconds; a parse that runs longer is killed and the document FAILS
    dpi: float = 150  # render resolution for OCR and page screenshots
    line_y_tolerance: float = 4.0  # points; text items closer than this vertically share a line
    ocr_engine: str = "tesseract"  # tesseract (LiteParse) | azure (Document Intelligence); CORI_OCR_ENGINE overrides

    def engine(self) -> str:
        engine = (os.getenv("CORI_OCR_ENGINE", "").strip() or self.ocr_engine).lower()
        if engine not in ("tesseract", "azure"):
            raise ValueError(f"unknown OCR engine {engine!r}: use tesseract or azure")
        return engine

    def text_pool_size(self) -> int:
        return max(1, (os.cpu_count() or 2) - 1) if self.pool_size is None else self.pool_size

    def ocr_pool(self) -> int:
        if self.ocr_pool_size is not None:
            return self.ocr_pool_size
        return max(1, self.text_pool_size() // 2) if self.text_pool_size() else 0


class ExtractionConfig(BaseModel):
    """Extraction agent: numbered LiteParse lines -> fields with source lines (cori/agents/extraction.py)."""
    model: str = "claude-opus-5-5"
    effort: str = "medium"  # low | medium | high | xhigh | max
    max_tokens: int = 16000
    prompt: str = "extractor_lines.v1"
    confidence_cap: float = 0.95  # a field is never more certain than this, even on a clean text layer
    max_concurrent_uploads: int = 4


class ChatConfig(BaseModel):
    """Cori's conversation agent (cori/console/chat.py): read-only tools over the database."""
    model: str = "claude-opus-5-5"
    effort: str = "medium"  # low | medium | high | xhigh | max
    max_tokens: int = 16000
    prompt: str = "cori_chat.v1"
    max_tool_rounds: int = 12  # model turns per question before Cori stops and says so
    max_conversations: int = 50  # kept in memory; the oldest is dropped first


class SeverityWeights(BaseModel):
    high: int = 50
    medium: int = 20
    low: int = 5


class ReviewConfig(BaseModel):
    """Every threshold the review graph uses (cori/agents/*, cori/graph)."""
    vendor_match_threshold: float = 0.85  # fuzzy vendor-name score (0-1) to count as a known vendor
    required_fields: list[str] = Field(default_factory=lambda: [
        "vendor_name", "invoice_number", "invoice_date", "currency", "total", "iban"])
    # fields whose reading confidence is checked against min_field_confidence
    confidence_checked_fields: list[str] = Field(default_factory=lambda: [
        "vendor_name", "invoice_number", "invoice_date", "currency", "subtotal", "tax", "total", "iban", "swift"])
    min_field_confidence: float = 0.85
    amount_tolerance_minor_units: int = 1  # rounding allowed in line/subtotal/total arithmetic
    max_invoice_age_days: int = 180
    duplicate_amount_window_days: int = 45
    amount_spike_multiple: float = 3.0  # total above this multiple of the vendor's median is flagged
    min_split_confidence: float = 0.80  # share of past invoices that used the historical split
    auto_approve_min_confidence: float = 0.90
    severity_weights: SeverityWeights = SeverityWeights()
    risk_cap: int = 100
    new_bank_details_patterns: list[str] = Field(default_factory=lambda: [
        r"\bnew\s+bank(ing)?\s+(details|account|information)\b",
        r"\b(changed|updated?|amended)\s+(our\s+)?(bank(ing)?|payment|remittance)\s+(details|account|information)\b",
        r"\b(bank(ing)?|payment)\s+(details|account)\s+(have|has)\s+changed\b",
        r"\bplease\s+(note|update)\b.{0,60}\bbank\b",
        r"\bnew\s+(iban|account\s+number)\b",
    ])


class Settings(BaseModel):
    base_currency: str = "USD"
    max_concurrent_invoices: int = 4
    parser: ParserConfig = ParserConfig()
    extraction: ExtractionConfig = ExtractionConfig()
    review: ReviewConfig = ReviewConfig()
    chat: ChatConfig = ChatConfig()
    extractors: dict[str, ExtractorConfig] = Field(default_factory=dict)
    consensus: ConsensusConfig = ConsensusConfig()
    validation: ValidationConfig = ValidationConfig()
    anomaly: AnomalyConfig = AnomalyConfig()
    embeddings: EmbeddingConfig = EmbeddingConfig()
    summary: SummaryConfig = SummaryConfig()
    pdf: PdfConfig = PdfConfig()
    pipeline: PipelineConfig = PipelineConfig()
    gex: GexConfig = GexConfig()
    verification: VerificationConfig = VerificationConfig()

    # --- from environment ---
    @property
    def db_backend(self) -> str:
        return os.getenv("DB_BACKEND", "oracle").lower()

    @property
    def llm_provider(self) -> str:
        return os.getenv("LLM_PROVIDER", "mock").lower()

    @property
    def ocr_language(self) -> str:
        return os.getenv("CORI_OCR_LANGUAGE", "").strip() or "eng"

    @property
    def ocr_server_url(self) -> str | None:
        return os.getenv("CORI_OCR_SERVER_URL", "").strip() or None

    @property
    def tessdata_path(self) -> str | None:
        return os.getenv("TESSDATA_PREFIX", "").strip() or None

    @property
    def extraction_model(self) -> str:
        return os.getenv("CORI_EXTRACTION_MODEL", "").strip() or self.extraction.model

    @property
    def upload_dir(self) -> Path:
        p = Path(os.getenv("UPLOAD_DIR", "uploads"))
        return p if p.is_absolute() else ROOT / p

    def enabled_extractors(self) -> dict[str, ExtractorConfig]:
        return {k: v for k, v in self.extractors.items() if v.enabled}


def _config_path() -> Path:
    return Path(os.getenv("CORI_CONFIG", ROOT / "config.yaml"))


@lru_cache
def get_settings() -> Settings:
    path = _config_path()
    data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    return Settings.model_validate(data or {})


def reload_settings() -> Settings:
    get_settings.cache_clear()
    return get_settings()
