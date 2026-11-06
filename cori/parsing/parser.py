"""LiteParse wrapper: the only module that talks to LiteParse.

One long-lived :class:`DocumentParser` per process (``get_parser()``), started
with ``warm_up()`` and stopped with ``close()`` in the API lifespan. LiteParse
fixes ``ocr_enabled`` at construction, so the parser holds two instances: a
text-layer instance and an OCR instance, each with its own worker pool so the
``parse_timeout`` deadline is enforced by killing the worker.

Routing: ``is_complex(bytes)`` runs first (cheap, text layer only). If no page
needs OCR the document is parsed with OCR off; otherwise with OCR on. Each
page's verdict and reasons are kept in the parse result (``cori_documents.parse_json``).
``ocr_enabled`` records the routing; ``ocr_used`` is true only when OCR actually
produced text (LiteParse keeps native text where a page has it, so a sparse but
digital invoice is routed to OCR yet read entirely from its text layer).

Documents are parsed from bytes, so an upload never touches disk before it is
parsed. Screenshots need a file path, so they are taken after the original is
saved.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from statistics import fmean

from liteparse import LiteParse, ParseError, ParseTimeoutError

from cori.config import ParserConfig, Settings, get_settings
from cori.parsing.lines import group_lines

log = logging.getLogger(__name__)

__all__ = ["DocumentParser", "ParsedDocument", "ParseError", "ParseTimeoutError", "get_parser", "close_parser"]


@dataclass
class ParsedDocument:
    pages: list[dict]  # page, width, height, needs_ocr, reasons, text_items
    lines: list[dict]  # Line.to_dict(), numbered across pages
    ocr_enabled: bool  # is_complex flagged at least one page, so the OCR instance parsed it
    ocr_used: bool  # some text came from OCR (items with an OCR confidence)
    mean_confidence: float

    @property
    def ocr_pages(self) -> list[int]:
        """Pages whose text came from OCR; these get a screenshot for the reviewer."""
        return [p["page"] for p in self.pages if p["ocr_text"]]

    def to_json(self) -> dict:
        return {"engine": f"liteparse {version('liteparse')}", "ocr_enabled": self.ocr_enabled, "ocr_used": self.ocr_used,
                "mean_confidence": self.mean_confidence, "pages": self.pages, "lines": self.lines}


class DocumentParser:
    def __init__(self, cfg: ParserConfig | None = None, settings: Settings | None = None):
        settings = settings or get_settings()
        self.cfg = cfg or settings.parser
        self.ocr_language = settings.ocr_language
        common = {"output_format": "json", "quiet": True, "dpi": self.cfg.dpi,
                  "ocr_language": self.ocr_language, "ocr_server_url": settings.ocr_server_url,
                  "tessdata_path": settings.tessdata_path}
        self._text = LiteParse(ocr_enabled=False, **common, **self._pool(self.cfg.text_pool_size()))
        self._ocr = LiteParse(ocr_enabled=True, **common, **self._pool(self.cfg.ocr_pool()))

    def _pool(self, size: int) -> dict:
        return {"pool_size": size, "parse_timeout": self.cfg.parse_timeout} if size > 0 else {}

    def warm_up(self) -> None:
        self._text.warm_up()
        self._ocr.warm_up()

    def close(self) -> None:
        self._text.close()
        self._ocr.close()

    def parse(self, data: bytes) -> ParsedDocument:
        """Parse PDF bytes. Raises ParseTimeoutError (pooled parse ran too long) or ParseError."""
        complexity = self._text.is_complex(data)
        needs = {c.page_number: c for c in complexity}
        ocr_enabled = any(c.needs_ocr for c in complexity)
        result = (self._ocr if ocr_enabled else self._text).parse(data)
        pages, lines, ocr_used = [], [], False
        for page in result.pages:
            c = needs.get(page.page_num)
            page_ocr = any(it.confidence is not None for it in page.text_items)
            ocr_used = ocr_used or page_ocr
            page_lines = group_lines(page.text_items, page.page_num, start_n=len(lines) + 1,
                                     y_tolerance=self.cfg.line_y_tolerance)
            lines.extend(ln.to_dict() for ln in page_lines)
            pages.append({"page": page.page_num, "width": round(page.width, 1), "height": round(page.height, 1),
                          "needs_ocr": bool(c and c.needs_ocr), "reasons": list(c.reasons) if c else [], "ocr_text": page_ocr,
                          "text_items": len(page.text_items), "lines": len(page_lines)})
        confidences = [s[2] for ln in lines for s in ln["spans"]]
        return ParsedDocument(pages=pages, lines=lines, ocr_enabled=ocr_enabled, ocr_used=ocr_used,
                              mean_confidence=round(fmean(confidences), 4) if confidences else 0.0)

    def screenshots(self, path: Path, page_numbers: list[int]) -> dict[int, bytes]:
        """PNG bytes per page for the saved original."""
        if not page_numbers:
            return {}
        return {s.page_num: s.image_bytes for s in self._text.screenshot(path, page_numbers=page_numbers)}


_parser: DocumentParser | None = None
_lock = threading.Lock()


def get_parser() -> DocumentParser:
    global _parser
    with _lock:
        if _parser is None:
            _parser = DocumentParser()
        return _parser


def close_parser() -> None:
    global _parser
    with _lock:
        if _parser is not None:
            _parser.close()
            _parser = None
