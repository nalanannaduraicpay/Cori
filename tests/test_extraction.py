"""Extraction agent: post-processing of the model's answer, the mock reader and the Claude call."""
from types import SimpleNamespace

import pytest

from cori.agents import extraction
from cori.agents.extraction import ExtractionError, FieldRead, InvoiceRead, LineItemRead, build_record
from cori.config import Settings
from cori.llm.mock_lines import read_lines
from cori.parsing.lines import group_lines
from tests.conftest import Item

ROWS = [  # (y, [(x, text, confidence)]) of a small scanned invoice
    (49, [(50, "Achterberg Voss Rechtsanwalte PartG mbB", 0.916), (464, "INVOICE", 0.965)]),
    (143, [(50, "Invoice No:", 0.968), (135, "AV-INV-0202", 0.883)]),
    (157, [(50, "Invoice Date:", 0.97), (135, "01.11.2026", 0.962)]),
    (186, [(50, "Currency:", 0.967), (136, "EUR", 0.96)]),
    (238, [(48, "Description", 0.964), (507, "Amount", 0.958)]),
    (263, [(51, "Procedural order review", 0.965), (506, "3.980,00", 0.916)]),
    (279, [(51, "Drafting of rejoinder", 0.963), (506, "4.415,00", 0.91)]),
    (302, [(376, "Subtotal:", 0.919), (482, "8.395,00 EUR", 0.927)]),
    (322, [(317, "VAT (reverse charge):", 0.968), (502, "0,00 EUR", 0.959)]),
    (338, [(367, "Total due:", 0.962), (482, "8.395,00 EUR", 0.93)]),
    (408, [(51, "IBAN:", 0.903), (136, "DE67 9999 0001 0412 3456 78", 0.846)]),
    (423, [(50, "SWIFT/BIC:", 0.869), (136, "RWPBDEF0", 0.48)]),
]


@pytest.fixture
def lines():
    items = [Item(text, x, y, confidence=c) for y, row in ROWS for x, text, c in row]
    return [ln.to_dict() for ln in group_lines(items, page=1)]


def test_mock_reader_finds_labelled_fields_and_table(lines):
    read = read_lines(lines)
    assert read.vendor_name.value == "Achterberg Voss Rechtsanwalte PartG mbB" and read.vendor_name.line == 1
    assert (read.invoice_number.value, read.invoice_number.line) == ("AV-INV-0202", 2)
    assert read.invoice_date.value == "2026-11-01"
    assert read.total.value == "8.395,00" and read.currency.value == "EUR"
    assert [(li.description, li.amount) for li in read.line_items] == [
        ("Procedural order review", "3.980,00"), ("Drafting of rejoinder", "4.415,00")]


def test_record_normalizes_values_and_scores_the_value_span(lines):
    rec = build_record(read_lines(lines), lines, cap=0.95)
    assert rec["total"]["value"] == "8395.00" and rec["total"]["confidence"] == 0.93
    assert rec["subtotal"]["source_line"] == 8
    assert rec["iban"] == {"value": "DE67999900010412345678", "confidence": 0.846, "source_line": 11,
                           "raw": "DE67 9999 0001 0412 3456 78"}
    assert rec["swift"]["confidence"] == 0.48
    assert rec["invoice_number"]["confidence"] == 0.883
    assert [li["amount"] for li in rec["line_items"]] == ["3980.00", "4415.00"]
    assert all(c["passed"] for c in rec["self_checks"].values())


def test_native_text_is_capped(lines):
    for ln in lines:  # pretend it was a clean text layer
        ln["confidence"] = 1.0
        ln["spans"] = [[s, e, 1.0] for s, e, _ in ln["spans"]]
    rec = build_record(read_lines(lines), lines, cap=0.95)
    assert rec["vendor_name"]["confidence"] == 0.95


def _read(**fields):
    empty = FieldRead(value=None, line=None)
    base = {n: empty for n in InvoiceRead.model_fields if n != "line_items"}
    base.update({k: FieldRead(value=v[0], line=v[1]) for k, v in fields.items()})
    return InvoiceRead(**base, line_items=[])


def test_wrong_line_cited_is_corrected_and_unknown_value_scores_half(lines):
    rec = build_record(_read(invoice_number=("AV-INV-0202", 9), your_ref=("Q3 fees", 2)), lines, cap=0.95)
    assert rec["invoice_number"]["source_line"] == 2 and rec["invoice_number"]["confidence"] == 0.883
    # not printed anywhere: falls back to the cited line's weakest item
    assert rec["your_ref"]["confidence"] == 0.883
    rec = build_record(_read(your_ref=("Q3 fees", None)), lines, cap=0.95)
    assert rec["your_ref"]["confidence"] == 0.5


def test_dates_currency_and_bad_amounts(lines):
    rec = build_record(_read(invoice_date=("01.11.2026", 3), currency=("eur", 4), total=("n/a", 10)), lines, cap=0.95)
    assert rec["invoice_date"]["value"] == "2026-11-01"
    assert rec["currency"]["value"] == "EUR"
    assert rec["total"]["value"] is None and rec["total"]["confidence"] == 0.0


def test_self_checks_catch_bad_arithmetic(lines):
    read = _read(subtotal=("8.395,00", 8), tax=("0,00", 9), total=("8.395,00", 10), currency=("EUR", 4))
    read.line_items = [LineItemRead(description="A", matter_ref=None, amount="3.980,00", line=6)]
    rec = build_record(read, lines, cap=0.95)
    assert rec["self_checks"]["lines_sum"]["passed"] is False
    assert rec["self_checks"]["total"]["passed"] is True


def test_unsupported_provider(monkeypatch, lines):
    monkeypatch.setenv("LLM_PROVIDER", "azure")
    with pytest.raises(ExtractionError, match="not supported"):
        extraction.extract(lines, Settings())


def test_claude_call_uses_structured_output_and_fallbacks(monkeypatch, lines):
    calls = {}
    parsed = read_lines(lines)

    class FakeMessages:
        def parse(self, **kwargs):
            calls.update(kwargs)
            return SimpleNamespace(model="claude-opus-5-5", stop_reason="end_turn", parsed_output=parsed,
                                   usage=SimpleNamespace(input_tokens=900, output_tokens=300))

    class FakeClient:
        def __init__(self, **_):
            self.beta = SimpleNamespace(messages=FakeMessages())

    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    rec = extraction.extract(lines, Settings())
    assert calls["model"] == "claude-opus-5-5" and calls["output_format"] is InvoiceRead
    assert calls["fallbacks"] == "default" and calls["betas"] == ["server-side-fallback-2026-07-01"]
    assert calls["output_config"] == {"effort": "medium"}
    assert "temperature" not in calls
    assert "L2: Invoice No:  AV-INV-0202" in calls["messages"][0]["content"]
    assert rec["extraction"]["provider"] == "anthropic" and rec["extraction"]["usage"]["output_tokens"] == 300
    assert rec["iban"]["confidence"] == 0.846


def test_claude_refusal_is_an_extraction_error(monkeypatch, lines):
    class FakeClient:
        def __init__(self, **_):
            self.beta = SimpleNamespace(messages=SimpleNamespace(parse=lambda **_: SimpleNamespace(
                model="m", stop_reason="refusal", parsed_output=None,
                usage=SimpleNamespace(input_tokens=1, output_tokens=0))))

    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    with pytest.raises(ExtractionError, match="declined"):
        extraction.extract(lines, Settings())
