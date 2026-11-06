"""Offline stand-in for the extraction model (LLM_PROVIDER=mock).

Not an LLM: it reads labelled values ("Invoice No:", "IBAN:", "Total due:" ...)
from the numbered LiteParse lines and the line-item table between the
"Description" header and the subtotal, and answers in the same shape as the
model (value as printed + source line). Good enough for the test invoices and
for running Cori end to end without an API key.
"""
from __future__ import annotations

import re

from cori.agents.extraction import FieldRead, InvoiceRead, LineItemRead
from cori.consensus.normalize import normalize_date
from cori.currency.parsing import AmountParseError, parse_amount

# label (full match on the text before the colon) -> field; first match wins
LABELS: list[tuple[str, str]] = [
    ("invoice_number", r"invoice\s*(no\.?|number|nr\.?|#)"),
    ("invoice_date", r"(invoice\s*)?date(\s*of\s*issue)?"),
    ("your_ref", r"your\s*ref(erence)?\.?|client\s*ref(erence)?\.?"),
    ("currency", r"currency"),
    ("iban", r"iban"),
    ("swift", r"swift\s*/\s*bic|swift|bic"),
    ("subtotal", r"sub-?\s*total|net\s*amount"),
    ("tax", r"(vat|tax|iva|tva|mwst|moms|gst)(?!\s*(id|no|number|reg))\b[^:]*"),
    ("total", r"total(\s*due)?|amount\s*due|invoice\s*total"),
]
TITLE = re.compile(r"^(invoice|tax invoice|rechnung|facture|factura|faktura)$", re.IGNORECASE)
MATTER = re.compile(r"^\d{4}-\d{4}$")
CCY_SUFFIX = re.compile(r"\s*\b([A-Z]{3})$")
AMOUNT = re.compile(r"^\(?-?[\d][\d.,'\s]*\d\)?(\s*[A-Z]{3})?$")


def _segments(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"\s{2,}", text) if s.strip()]


def _field_for(label: str) -> str | None:
    for name, pattern in LABELS:
        if re.fullmatch(pattern, label.strip(), re.IGNORECASE):
            return name
    return None


def _is_amount(value: str) -> bool:
    if not AMOUNT.match(value.strip()):
        return False
    try:
        parse_amount(CCY_SUFFIX.sub("", value))
        return True
    except AmountParseError:
        return False


def read_lines(lines: list[dict]) -> InvoiceRead:
    found: dict[str, FieldRead] = {}
    for ln in lines:
        segs = _segments(ln["text"])
        for i, seg in enumerate(segs):
            if ":" not in seg:
                continue
            label, _, rest = seg.partition(":")
            name = _field_for(label)
            if not name or name in found:
                continue
            value = rest.strip() or (segs[i + 1] if i + 1 < len(segs) else "")
            if name in ("subtotal", "tax", "total"):
                if not _is_amount(value):
                    continue
                m = CCY_SUFFIX.search(value)
                if m and "currency" not in found:
                    found["currency"] = FieldRead(value=m.group(1), line=ln["n"])
                value = CCY_SUFFIX.sub("", value)
            if name == "invoice_date":
                try:
                    d = normalize_date(value)
                except ValueError:
                    continue
                value = d.isoformat() if d else value
            if value:
                found[name] = FieldRead(value=value, line=ln["n"])
    vendor = next(((seg, ln["n"]) for ln in lines for seg in _segments(ln["text"])[:1] if not TITLE.match(seg)),
                  (None, None))
    found["vendor_name"] = FieldRead(value=vendor[0], line=vendor[1])
    empty = FieldRead(value=None, line=None)
    return InvoiceRead(**{n: found.get(n, empty) for n in InvoiceRead.model_fields if n != "line_items"},
                       line_items=_line_items(lines))


def _line_items(lines: list[dict]) -> list[LineItemRead]:
    items, in_table = [], False
    for ln in lines:
        segs = _segments(ln["text"])
        if not segs:
            continue
        if segs[0].lower() == "description":
            in_table = True
            continue
        if not in_table:
            continue
        head = segs[0].partition(":")[0]
        if _field_for(head) in ("subtotal", "tax", "total"):
            break
        if len(segs) < 2 or not _is_amount(segs[-1]):
            continue
        matter = next((s for s in segs[1:-1] if MATTER.match(s)), None)
        items.append(LineItemRead(description=segs[0], matter_ref=matter, amount=CCY_SUFFIX.sub("", segs[-1]),
                                  line=ln["n"]))
    return items
