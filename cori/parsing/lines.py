"""Turn LiteParse text items into numbered reading lines.

Items whose top edges are within ``y_tolerance`` points of the line's running
mean y share a line; a line's items are sorted left to right and joined with
two spaces (so column gaps stay visible to the extraction agent). Every item
keeps a ``(start, end, confidence)`` span in the joined text, which is how a
field's confidence is traced back to exactly the OCR words it was read from.
Native PDF text has no OCR confidence (``None``); it counts as 1.0.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Iterable, Protocol

JOIN = "  "


class TextItemLike(Protocol):
    text: str
    x: float
    y: float
    width: float
    height: float
    confidence: float | None


@dataclass
class Span:
    start: int
    end: int
    confidence: float


@dataclass
class Line:
    n: int  # 1-based, numbered across the whole document
    page: int
    text: str
    x: float
    y: float
    confidence: float  # weakest item on the line
    spans: list[Span] = field(default_factory=list)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["x"], d["y"], d["confidence"] = round(self.x, 1), round(self.y, 1), round(self.confidence, 4)
        d["spans"] = [[s.start, s.end, round(s.confidence, 4)] for s in self.spans]
        return d


def item_confidence(conf: float | None) -> float:
    return 1.0 if conf is None else max(0.0, min(1.0, float(conf)))


def group_lines(items: Iterable[TextItemLike], page: int, start_n: int = 1,
                y_tolerance: float = 4.0) -> list[Line]:
    """Group one page's text items into lines, numbered from ``start_n``."""
    usable = [it for it in items if (it.text or "").strip()]
    usable.sort(key=lambda it: (it.y, it.x))
    rows: list[list[TextItemLike]] = []
    mean_y: list[float] = []
    for it in usable:
        if rows and abs(it.y - mean_y[-1]) <= y_tolerance:
            rows[-1].append(it)
            mean_y[-1] = sum(i.y for i in rows[-1]) / len(rows[-1])
        else:
            rows.append([it])
            mean_y.append(it.y)
    lines = []
    for offset, row in enumerate(rows):
        row.sort(key=lambda it: it.x)
        text, spans = "", []
        for it in row:
            piece = re.sub(r"\s+", " ", it.text.strip())
            if text:
                text += JOIN
            spans.append(Span(len(text), len(text) + len(piece), item_confidence(it.confidence)))
            text += piece
        lines.append(Line(n=start_n + offset, page=page, text=text, x=row[0].x, y=mean_y[offset],
                          confidence=min(s.confidence for s in spans), spans=spans))
    return lines


def _compact(s: str) -> str:
    return re.sub(r"[^0-9a-z]", "", s.lower())


def value_confidence(line: dict, value: str | None) -> float | None:
    """Confidence of the spans on ``line`` (a ``Line.to_dict()``) that hold ``value``.

    Matching ignores spacing and punctuation, so an IBAN printed in groups or an
    amount followed by its currency still finds its item. Returns None when the
    value is not on the line at all.
    """
    if not value:
        return None
    want = _compact(str(value))
    if not want:
        return None
    text = line["text"]
    hits = []
    for start, end, conf in line["spans"]:
        got = _compact(text[start:end])
        if got and (got in want or want in got):
            hits.append(conf)
    if hits:
        return min(hits)
    return line["confidence"] if want in _compact(text) else None


def numbered_text(lines: list[dict]) -> str:
    """The text the extraction agent reads: one ``L<n>: <text>`` per line, page breaks marked."""
    out, page = [], None
    for ln in lines:
        if ln["page"] != page:
            page = ln["page"]
            out.append(f"--- page {page} ---")
        out.append(f"L{ln['n']}: {ln['text']}")
    return "\n".join(out)
