"""Azure Document Intelligence as the OCR engine. The offline tests stand in a fake
client; ``-m docintel`` calls the real service (AZURE_DOCINTEL_ENDPOINT / KEY)."""
from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from cori.config import ParserConfig
from cori.mockdata.invoices import mock_invoices, render_pdf
from cori.parsing import azure_ocr
from cori.parsing.parser import DocumentParser, ParseError

A4_INCHES = (595 / 72, 842 / 72)


def _word(text, offset, x, y, confidence):
    return NS(content=text, span=NS(offset=offset, length=len(text)), confidence=confidence,
              polygon=[x, y, x + 1, y, x + 1, y + 0.15, x, y + 0.15])


def _fake_page(page_number=1):
    words = [_word("Invoice", 0, 1.0, 1.00, 0.99), _word("AV-INV-0202", 8, 2.2, 1.04, 0.99),  # one skewed line
             _word("DE67999900010412345678", 20, 1.0, 3.0, 0.62)]
    lines = [NS(polygon=[1.0, 1.0, 3.2, 1.0, 3.2, 1.2, 1.0, 1.2], spans=[NS(offset=0, length=19)]),
             NS(polygon=[1.0, 3.0, 2.0, 3.0, 2.0, 3.2, 1.0, 3.2], spans=[NS(offset=20, length=22)])]
    return NS(page_number=page_number, width=A4_INCHES[0], height=A4_INCHES[1], unit="inch", words=words, lines=lines)


class FakeClient:
    calls: list[str] = []

    def begin_analyze_document(self, model_id, body, *, pages, content_type):
        FakeClient.calls.append(pages)
        result = NS(pages=[_fake_page(int(p)) for p in pages.split(",")])
        return NS(result=lambda timeout=None: result, done=lambda: True)


@pytest.fixture
def azure_parser(monkeypatch):
    monkeypatch.delenv("CORI_OCR_ENGINE", raising=False)
    monkeypatch.setenv("AZURE_DOCINTEL_ENDPOINT", "https://example.cognitiveservices.azure.com/")
    monkeypatch.setenv("AZURE_DOCINTEL_KEY", "test")
    monkeypatch.setattr(azure_ocr, "_client", FakeClient)
    FakeClient.calls = []
    p = DocumentParser(ParserConfig(pool_size=0, ocr_pool_size=0, ocr_engine="azure"))
    yield p
    p.close()


def _pdf(case):
    return render_pdf(next(i for i in mock_invoices() if i.case == case))


def test_scanned_page_is_read_by_azure(azure_parser):
    doc = azure_parser.parse(_pdf(6))
    assert FakeClient.calls == ["1"]
    assert doc.ocr_used and doc.ocr_pages == [1] and doc.pages[0]["ocr_engine"] == azure_ocr.ENGINE
    assert doc.to_json()["engine"].endswith("+ azure-di prebuilt-read")
    first, second = doc.lines
    assert first["text"] == "Invoice  AV-INV-0202"  # words share their Azure line despite the skew
    assert second["confidence"] == 0.62  # a weak word keeps its confidence, so the 0.85 rule sees it
    assert first["x"] == pytest.approx(72.0) and first["y"] == pytest.approx(72.0)  # inches -> points


def test_digital_invoice_never_calls_azure(azure_parser):
    doc = azure_parser.parse(_pdf(1))  # flagged sparse-text, but it has a text layer
    assert FakeClient.calls == []
    assert doc.ocr_enabled and not doc.ocr_used and doc.lines


def test_azure_engine_needs_its_keys(monkeypatch):
    monkeypatch.delenv("AZURE_DOCINTEL_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_DOCINTEL_KEY", raising=False)
    monkeypatch.setenv("CORI_OCR_ENGINE", "azure")
    with pytest.raises(RuntimeError, match="AZURE_DOCINTEL_ENDPOINT"):
        DocumentParser(ParserConfig(pool_size=0, ocr_pool_size=0))


def test_azure_failure_is_a_parse_error(azure_parser, monkeypatch):
    from azure.core.exceptions import HttpResponseError

    class Failing:
        def begin_analyze_document(self, *a, **kw):
            raise HttpResponseError(message="(401) Access denied due to invalid subscription key")

    monkeypatch.setattr(azure_ocr, "_client", Failing)
    with pytest.raises(ParseError, match="invalid subscription key"):
        azure_parser.parse(_pdf(6))


@pytest.mark.docintel
@pytest.mark.skipif(not azure_ocr.is_configured(), reason="AZURE_DOCINTEL_ENDPOINT / KEY not set")
def test_live_azure_reads_the_scanned_invoice(monkeypatch):
    monkeypatch.delenv("CORI_OCR_ENGINE", raising=False)
    p = DocumentParser(ParserConfig(pool_size=0, ocr_pool_size=0, ocr_engine="azure"))
    try:
        doc = p.parse(_pdf(6))
    finally:
        p.close()
    assert doc.ocr_used and doc.pages[0]["ocr_engine"] == azure_ocr.ENGINE
    text = "\n".join(ln["text"] for ln in doc.lines)
    assert "AV-INV-0202" in text and "DE67" in text.replace(" ", "")
