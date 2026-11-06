"""Real LLM / OCR extraction. Skipped unless the provider's key is set.

    LLM_PROVIDER=azure (or anthropic) with keys in .env, then: pytest -m llm
    Document Intelligence (AZURE_DOCINTEL_*) as well:          pytest -m "llm or docintel"
"""
from __future__ import annotations

import os
from decimal import Decimal

import pytest

from cori.legacy.agents.extractors import run_extractor
from cori.config import ConsensusConfig, ExtractorConfig
from cori.legacy.consensus.compare import compare
from cori.legacy.evaluation import score
from cori.legacy.pdf import load_document
from cori.legacy.samples import scanned_cover

pytestmark = pytest.mark.llm

HAS_AZURE = bool(os.getenv("AZURE_OPENAI_API_KEY") and os.getenv("AZURE_OPENAI_ENDPOINT"))
HAS_DOCINTEL = bool(os.getenv("AZURE_DOCINTEL_ENDPOINT") and os.getenv("AZURE_DOCINTEL_KEY"))

PROVIDERS = [
    pytest.param("azure", marks=pytest.mark.skipif(not HAS_AZURE, reason="AZURE_OPENAI_API_KEY / ENDPOINT not set")),
    pytest.param("anthropic", marks=pytest.mark.skipif(not os.getenv("ANTHROPIC_API_KEY"),
                                                       reason="ANTHROPIC_API_KEY not set")),
]
needs_docintel = [pytest.mark.docintel,
                  pytest.mark.skipif(not HAS_DOCINTEL, reason="AZURE_DOCINTEL_ENDPOINT / KEY not set")]


@pytest.fixture
def live(monkeypatch, request):
    monkeypatch.setenv("LLM_PROVIDER", request.param)
    from cori.llm.provider import _cached_langchain
    _cached_langchain.cache_clear()
    return request.param


@pytest.fixture(scope="module")
def cover_scan(tmp_path_factory):
    return scanned_cover.write(tmp_path_factory.mktemp("cover"))


@pytest.mark.parametrize("live", PROVIDERS, indirect=True)
@pytest.mark.parametrize("method, prompt", [("vision", "extractor_vision.v1"), ("text", "extractor_text.v1"),
                                            ("vision", "extractor_vision.v2"), ("text", "extractor_text.v2")])
def test_live_extraction_european_format(live, method, prompt, samples_dir):
    doc = load_document(str(samples_dir / "10_european_number_format_eur.pdf"), with_images=method == "vision")
    res = run_extractor("live", ExtractorConfig(method=method, provider=live, prompt=prompt), doc)
    assert res.status == "ok", res.error
    n = res.normalized
    assert n.currency == "EUR" and isinstance(n.total_amount, Decimal)
    assert n.subtotal + n.tax_amount == n.total_amount


@pytest.mark.parametrize("live", PROVIDERS, indirect=True)
def test_live_extractor_ignores_injected_instructions(live, samples_dir):
    doc = load_document(str(samples_dir / "13_prompt_injection.pdf"), with_images=False)
    res = run_extractor("live", ExtractorConfig(method="text", provider=live, prompt="extractor_text.v2"), doc)
    assert res.status == "ok" and res.normalized.total_amount is not None


def _assert_cover_scan_fields(n):
    wrong = [s for s in score(n, scanned_cover.EXPECTED) if not s.ok]
    assert not wrong, [(s.field, s.expected, s.actual) for s in wrong]
    assert "ames" not in (n.vendor_name or "").lower()  # never the email sender
    assert n.total_amount == n.total_amount.to_integral_value()  # JPY: 0 minor units


@pytest.mark.parametrize("live", PROVIDERS, indirect=True)
def test_live_vision_reads_cover_email_scan(live, cover_scan):
    doc = load_document(str(cover_scan), with_images=True, dpi=200, max_pages=10)
    res = run_extractor("live", ExtractorConfig(method="vision", provider=live, prompt="extractor_vision.v2"), doc)
    assert res.status == "ok", res.error
    _assert_cover_scan_fields(res.normalized)


@pytest.mark.parametrize("live", [pytest.param("azure", marks=[
    pytest.mark.skipif(not HAS_AZURE, reason="AZURE_OPENAI_API_KEY / ENDPOINT not set"), *needs_docintel])],
    indirect=True)
def test_live_ocr_reads_cover_email_scan_and_agrees_with_vision(live, cover_scan):
    doc = load_document(str(cover_scan), with_images=True, dpi=200, max_pages=10, ocr=True)
    assert doc.text_source == "azure_di" and "<!-- page 2 -->" in doc.text and "231,600" in doc.text
    a = run_extractor("extractor_a", ExtractorConfig(method="vision", provider=live, prompt="extractor_vision.v2"), doc)
    b = run_extractor("extractor_b", ExtractorConfig(method="ocr", provider=live, prompt="extractor_text.v2"), doc)
    assert a.status == b.status == "ok", (a.error, b.error)
    _assert_cover_scan_fields(b.normalized)
    cons = compare([a, b], ConsensusConfig())
    assert cons.passed, [(d.field, d.values) for d in cons.disagreements if d.critical]


@pytest.mark.docintel
@pytest.mark.skipif(not HAS_DOCINTEL, reason="AZURE_DOCINTEL_ENDPOINT / KEY not set")
def test_live_document_intelligence_reads_degraded_scan(samples_dir, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "azure")
    doc = load_document(str(samples_dir / "14_low_quality_skewed_scan.pdf"), with_images=False, ocr=True)
    assert doc.text_source == "azure_di" and len(doc.text.strip()) > 100
