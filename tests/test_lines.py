"""Line building from LiteParse text items."""
from cori.parsing.lines import group_lines, item_confidence, numbered_text, value_confidence
from tests.conftest import Item


def test_items_within_tolerance_share_a_line_sorted_by_x():
    items = [Item("8.395,00 EUR", 482, 305, confidence=0.927), Item("Subtotal:", 376, 302, confidence=0.919),
             Item("VAT (reverse charge):", 317, 322), Item("0,00 EUR", 502, 322)]
    lines = group_lines(items, page=1)
    assert [ln.text for ln in lines] == ["Subtotal:  8.395,00 EUR", "VAT (reverse charge):  0,00 EUR"]
    assert [ln.n for ln in lines] == [1, 2]


def test_none_confidence_counts_as_certain():
    lines = group_lines([Item("Invoice No:", 50, 143), Item("AV-1", 135, 143)], page=1)
    assert item_confidence(None) == 1.0
    assert lines[0].confidence == 1.0
    assert [s.confidence for s in lines[0].spans] == [1.0, 1.0]


def test_line_confidence_is_the_weakest_item_and_spans_point_into_the_text():
    lines = group_lines([Item("IBAN:", 51, 408, confidence=0.903), Item("DE67 9999 0001", 136, 408, confidence=0.846)],
                        page=1)
    ln = lines[0]
    assert ln.confidence == 0.846
    assert [ln.text[s.start:s.end] for s in ln.spans] == ["IBAN:", "DE67 9999 0001"]


def test_items_beyond_tolerance_start_a_new_line_and_numbering_continues():
    lines = group_lines([Item("a", 10, 100), Item("b", 10, 104.5), Item("c", 10, 108)], page=2, start_n=7)
    assert [(ln.n, ln.page, ln.text) for ln in lines] == [(7, 2, "a"), (8, 2, "b  c")]


def test_blank_items_are_ignored_and_whitespace_collapsed():
    lines = group_lines([Item("  ", 10, 10), Item("Total   due:", 10, 50)], page=1)
    assert [ln.text for ln in lines] == ["Total due:"]


def test_value_confidence_uses_only_the_value_spans():
    line = group_lines([Item("SWIFT/BIC:", 50, 421, confidence=0.869), Item("RWPBDEF0", 136, 423, confidence=0.48)],
                       page=1)[0].to_dict()
    assert value_confidence(line, "RWPBDEF0") == 0.48
    assert value_confidence(line, "rwpb def0") == 0.48  # spacing and case ignored
    assert value_confidence(line, "NOT THERE") is None


def test_numbered_text_marks_pages():
    lines = [ln.to_dict() for ln in group_lines([Item("A", 1, 1)], page=1)]
    lines += [ln.to_dict() for ln in group_lines([Item("B", 1, 1)], page=2, start_n=2)]
    assert numbered_text(lines) == "--- page 1 ---\nL1: A\n--- page 2 ---\nL2: B"
