"""Azure AI Document Intelligence as Cori's OCR engine (``parser.ocr_engine: azure``).

Only the pages LiteParse's ``is_complex`` flags are sent, to the ``prebuilt-read``
model. Each word comes back as an :class:`OcrItem` in LiteParse's page units, so
``group_lines`` and the field confidences work exactly as with Tesseract. A
word takes the top of the Azure line it belongs to, so a skewed scan still
groups into the lines Azure read.

Configured through .env: AZURE_DOCINTEL_ENDPOINT and AZURE_DOCINTEL_KEY.
"""
from __future__ import annotations

import io
import os
from bisect import bisect_right
from dataclasses import dataclass

from liteparse import ParseError, ParseTimeoutError

MODEL_ID = "prebuilt-read"
ENGINE = f"azure-di {MODEL_ID}"


@dataclass
class OcrItem:
    """One Azure word, shaped like a LiteParse TextItem (``TextItemLike``)."""
    text: str
    x: float
    y: float
    width: float
    height: float
    confidence: float | None


def is_configured() -> bool:
    return bool(os.getenv("AZURE_DOCINTEL_ENDPOINT", "").strip() and os.getenv("AZURE_DOCINTEL_KEY", "").strip())


def _client():
    from azure.ai.documentintelligence import DocumentIntelligenceClient
    from azure.core.credentials import AzureKeyCredential

    return DocumentIntelligenceClient(os.environ["AZURE_DOCINTEL_ENDPOINT"].strip(),
                                      AzureKeyCredential(os.environ["AZURE_DOCINTEL_KEY"].strip()))


def _box(polygon: list[float], sx: float, sy: float) -> tuple[float, float, float, float]:
    xs, ys = polygon[0::2], polygon[1::2]
    return min(xs) * sx, min(ys) * sy, (max(xs) - min(xs)) * sx, (max(ys) - min(ys)) * sy


def _page_items(page, size: tuple[float, float]) -> list[OcrItem]:
    sx = size[0] / page.width if page.width else 1.0
    sy = size[1] / page.height if page.height else 1.0
    lines = sorted((s.offset, s.offset + s.length, _box(ln.polygon, sx, sy)[1])
                   for ln in (page.lines or []) if ln.polygon for s in (ln.spans or []))
    starts = [start for start, _, _ in lines]
    items = []
    for word in page.words or []:
        if not word.polygon:
            continue
        x, y, w, h = _box(word.polygon, sx, sy)
        i = bisect_right(starts, word.span.offset) - 1
        if i >= 0 and word.span.offset < lines[i][1]:
            y = lines[i][2]
        items.append(OcrItem(text=word.content, x=x, y=y, width=w, height=h, confidence=word.confidence))
    return items


def read_pages(data: bytes, pages: list[int], page_sizes: dict[int, tuple[float, float]],
               timeout: float) -> dict[int, list[OcrItem]]:
    """OCR ``pages`` (1-based) of a PDF; returns each page's words in LiteParse units.

    ``page_sizes`` maps a page to its LiteParse (width, height), which sets the scale
    (Azure reports PDF pages in inches). Raises ParseTimeoutError or ParseError.
    """
    if not pages:
        return {}
    if not is_configured():
        raise ParseError("Azure Document Intelligence is not configured: set AZURE_DOCINTEL_ENDPOINT and "
                         "AZURE_DOCINTEL_KEY in .env, or set CORI_OCR_ENGINE=tesseract")
    from azure.core.exceptions import AzureError

    try:
        poller = _client().begin_analyze_document(MODEL_ID, io.BytesIO(data), pages=",".join(map(str, pages)),
                                                  content_type="application/octet-stream")
        result = poller.result(timeout=timeout)
    except AzureError as exc:
        raise ParseError(f"Azure Document Intelligence failed: {getattr(exc, 'message', None) or exc}") from exc
    if not poller.done() or result is None:
        raise ParseTimeoutError(f"Azure Document Intelligence did not answer within {timeout:g} s",
                                source=f"<{len(data)} bytes>", timeout=timeout)
    return {p.page_number: _page_items(p, page_sizes.get(p.page_number, (p.width, p.height)))
            for p in result.pages or [] if p.page_number in pages}
