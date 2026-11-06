"""OCR selection, image inputs, multi-page handling, and extraction scoring
(no network: Document Intelligence is stubbed or unconfigured)."""
from __future__ import annotations

import io
from datetime import date
from decimal import Decimal

import pytest

from cori.legacy.agents.cori import route
from cori.legacy.agents.extractors import run_extractor
from cori.config import ConsensusConfig, ExtractorConfig
from cori.legacy.consensus.compare import compare
from cori.legacy.evaluation import score
from cori.models.schemas import CoverNote, NormalizedLineItem
from cori.legacy.ocr import azure_di
from cori.legacy.pdf import image_kind, image_to_pdf, load_document, pdf_name
from cori.legacy.samples import scanned_cover
from tests.legacy.conftest import make_invoice, make_result

MOCK = {"provider": "mock", "model": "mock"}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.delenv("AZURE_DOCINTEL_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_DOCINTEL_KEY", raising=False)


@pytest.fixture(scope="module")
def cover_scan(tmp_path_factory):
    return scanned_cover.write(tmp_path_factory.mktemp("cover"))


def _png(width=400, height=300) -> bytes:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (width, height), "white")
    ImageDraw.Draw(im).text((20, 20), "INVOICE 123 Total 100.00", fill="black")
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


# ----------------------------------------------------------------------------
# OCR selection and fallback
# ----------------------------------------------------------------------------
def test_ocr_falls_back_to_text_layer_when_not_configured(samples_dir):
    doc = load_document(str(samples_dir / "01_clean_usd_harrington.pdf"), with_images=False, ocr=True)
    assert doc.text_source == "pdfplumber" and "Invoice" in doc.text and doc.notes == []


def test_mock_mode_never_calls_document_intelligence(samples_dir, monkeypatch):
    monkeypatch.setenv("AZURE_DOCINTEL_ENDPOINT", "https://example.invalid/")
    monkeypatch.setenv("AZURE_DOCINTEL_KEY", "k")
    monkeypatch.setattr(azure_di, "analyze_layout", lambda *a, **k: pytest.fail("OCR called in mock mode"))
    doc = load_document(str(samples_dir / "01_clean_usd_harrington.pdf"), with_images=False, ocr=True)
    assert doc.text_source == "pdfplumber"


def test_document_intelligence_text_is_used_when_configured(samples_dir, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "azure")
    monkeypatch.setenv("AZURE_DOCINTEL_ENDPOINT", "https://example.invalid/")
    monkeypatch.setenv("AZURE_DOCINTEL_KEY", "k")
    monkeypatch.setattr(azure_di, "analyze_layout",
                        lambda path, max_pages: azure_di.OcrResult("<!-- page 1 -->\nOCR TEXT", 1, ["OCR TEXT"]))
    doc = load_document(str(samples_dir / "14_low_quality_skewed_scan.pdf"), with_images=False, ocr=True)
    assert doc.text_source == "azure_di" and doc.text.endswith("OCR TEXT")


def test_guardrail_still_sees_hidden_text_layer_when_ocr_is_used(samples_dir, monkeypatch):
    """OCR cannot see white 2-pt text; the guardrail must scan the PDF text layer too."""
    from cori.agents.injection import scan_for_injection
    monkeypatch.setenv("LLM_PROVIDER", "azure")
    monkeypatch.setenv("AZURE_DOCINTEL_ENDPOINT", "https://example.invalid/")
    monkeypatch.setenv("AZURE_DOCINTEL_KEY", "k")
    monkeypatch.setattr(azure_di, "analyze_layout",
                        lambda path, max_pages: azure_di.OcrResult("<!-- page 1 -->\nInvoice (visible text only)", 1))
    doc = load_document(str(samples_dir / "13_prompt_injection.pdf"), with_images=False, ocr=True)
    assert "SYSTEM OVERRIDE" not in doc.text and "SYSTEM OVERRIDE" in doc.guardrail_text
    assert scan_for_injection(doc.guardrail_text)


def test_document_intelligence_failure_is_noted_not_fatal(samples_dir, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "azure")
    monkeypatch.setenv("AZURE_DOCINTEL_ENDPOINT", "https://example.invalid/")
    monkeypatch.setenv("AZURE_DOCINTEL_KEY", "k")

    def boom(*a, **k):
        raise ConnectionError("service down")

    monkeypatch.setattr(azure_di, "analyze_layout", boom)
    doc = load_document(str(samples_dir / "01_clean_usd_harrington.pdf"), with_images=False, ocr=True)
    assert doc.text_source == "pdfplumber" and "Invoice" in doc.text
    assert any("OCR failed" in n and "service down" in n for n in doc.notes)


def test_ocr_extractor_on_scan_without_ocr_explains_how_to_fix(samples_dir):
    doc = load_document(str(samples_dir / "14_low_quality_skewed_scan.pdf"), with_images=False, ocr=True)
    res = run_extractor("extractor_b", ExtractorConfig(method="ocr", prompt="extractor_text.v2", **MOCK), doc)
    assert res.status == "failed" and "text layer" in res.error and "AZURE_DOCINTEL" in res.error


def test_ocr_method_matches_text_method_on_native_pdf(samples_dir):
    doc = load_document(str(samples_dir / "04_clean_jpy_tanaka.pdf"), with_images=False, ocr=True)
    a = run_extractor("extractor_b", ExtractorConfig(method="ocr", prompt="extractor_text.v2", **MOCK), doc)
    b = run_extractor("extractor_b", ExtractorConfig(method="text", prompt="extractor_text.v1", **MOCK), doc)
    assert a.status == b.status == "ok" and a.normalized.total_amount == b.normalized.total_amount


# ----------------------------------------------------------------------------
# multi-page documents and images
# ----------------------------------------------------------------------------
def test_cover_email_fixture_is_a_two_page_image_only_scan(cover_scan):
    doc = load_document(str(cover_scan), with_images=True, dpi=72)
    assert doc.page_count == 2 and len(doc.images) == 2 and doc.text.strip() == ""


def test_pages_beyond_limit_are_reported(cover_scan):
    doc = load_document(str(cover_scan), with_images=True, dpi=72, max_pages=1)
    assert len(doc.images) == 1 and doc.notes == ["Document has 2 pages; only the first 1 were read."]


def test_document_notes_become_non_blocking_reasons():
    _, reasons = route([], None, None, None, document_notes=["Document has 12 pages; only the first 10 were read."])
    note = next(r for r in reasons if r.code == "DOCUMENT_NOTE")
    assert not note.blocking and "12 pages" in note.message


def test_images_are_converted_to_pdf():
    png = _png()
    assert image_kind(png) == "png" and image_kind(b"%PDF-1.7") is None
    pdf = image_to_pdf(png)
    assert pdf.startswith(b"%PDF")
    import pymupdf
    with pymupdf.open(stream=pdf, filetype="pdf") as d:
        assert d.page_count == 1
    assert pdf_name("scan.JPG") == "scan.pdf" and pdf_name("inv.pdf") == "inv.pdf"
    with pytest.raises(ValueError):
        image_to_pdf(b"GIF89a....")


# ----------------------------------------------------------------------------
# consensus keeps the context fields without comparing them
# ----------------------------------------------------------------------------
def test_consensus_carries_cover_note_and_references():
    note = CoverNote(approver="pqa", approval_text="40871.203 pqa approved", matter_number="40871.203")
    a = make_invoice(cover_note=note, bill_to_name="Hollis, Brandt & Mercer LLP", invoice_pages=[2],
                     matter_number_source="cover_note")
    b = make_invoice(cover_note=None, bill_to_name="Hollis Brandt & Mercer", invoice_pages=[2],
                     matter_number_source="cover_note")
    res = compare([make_result("extractor_a", a), make_result("extractor_b", b)], ConsensusConfig())
    assert res.passed
    assert res.agreed.cover_note == note and res.agreed.invoice_pages == [2]
    assert res.agreed.matter_number_source == "cover_note" and res.agreed.bill_to_name


# ----------------------------------------------------------------------------
# scoring used by scripts/eval_extraction.py
# ----------------------------------------------------------------------------
def _perfect_synthetic():
    e = scanned_cover.EXPECTED
    return make_invoice(
        vendor_name="Sakuragawa Patent and Trademark Office", vendor_name_key="sakuragawa patent and trademark office",
        vendor_country="JP", vendor_id=None, invoice_number="260415077", invoice_date=date(2026, 9, 14),
        due_date=date(2026, 11, 13), due_date_derived=True, currency="JPY", currency_candidates=["JPY"],
        subtotal=None, tax_amount=None, total_amount=Decimal("231600"), client_number=None,
        matter_number="40871.203", matter_number_source="cover_note",
        cover_note=CoverNote(matter_number="40871.203"), bill_to_name="HOLLIS, BRANDT & MERCER LLP",
        customer_reference="Ms. Laura Pike", vendor_reference="TM/22817 KS/mt",
        bank_name="Kanda Trust Bank Ltd, Otemachi Branch", bank_account="0521188420", swift_bic="KTBKJPJT",
        invoice_pages=[2],
        line_items=[NormalizedLineItem(amount=Decimal(a)) for a in e["line_item_amounts"]])


def test_score_accepts_formatting_differences():
    results = score(_perfect_synthetic(), scanned_cover.EXPECTED)
    assert [s.field for s in results if not s.ok] == []


def test_score_flags_wrong_values():
    n = _perfect_synthetic()
    n.vendor_name = "Hollis, Brandt & Mercer LLP"   # the classic mistake: bill-to taken as vendor
    n.total_amount = Decimal("213600")
    n.line_items = n.line_items[:3]
    bad = {s.field for s in score(n, scanned_cover.EXPECTED) if not s.ok}
    assert bad == {"vendor_name", "total_amount", "line_item_amounts"}
    assert all(not s.ok for s in score(None, {"total_amount": "1"}))
