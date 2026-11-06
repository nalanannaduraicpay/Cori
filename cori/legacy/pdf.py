"""PDF helpers: text extraction (Azure Document Intelligence OCR or the
pdfplumber text layer), PyMuPDF page rendering, and image-to-PDF conversion."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

# Magic bytes of the image formats accepted at upload (converted to PDF).
IMAGE_SIGNATURES = {
    b"\xff\xd8\xff": "jpeg",
    b"\x89PNG\r\n\x1a\n": "png",
    b"II*\x00": "tiff",
    b"MM\x00*": "tiff",
}


@dataclass
class DocumentContent:
    path: str
    text: str = ""
    page_count: int = 0
    images: list[bytes] = field(default_factory=list)
    text_source: str = "pdfplumber"  # pdfplumber | azure_di
    notes: list[str] = field(default_factory=list)  # e.g. pages beyond max_pages not read
    text_layer: str = ""  # raw pdfplumber text, kept even when OCR is used: hidden (white/tiny) text lives here

    @property
    def guardrail_text(self) -> str:
        """Everything the content guardrail should scan: OCR output plus the PDF text layer."""
        return self.text if self.text == self.text_layer else f"{self.text}\n{self.text_layer}"


def extract_text(path: str, max_pages: int = 5) -> tuple[str, int]:
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        pages = pdf.pages[:max_pages]
        return "\n".join((p.extract_text() or "") for p in pages), len(pdf.pages)


def render_pages(path: str, dpi: int = 150, max_pages: int = 5) -> list[bytes]:
    import pymupdf

    out = []
    with pymupdf.open(path) as doc:
        for page in list(doc)[:max_pages]:
            out.append(page.get_pixmap(dpi=dpi).tobytes("png"))
    return out


def ocr_enabled() -> bool:
    """Azure Document Intelligence is used when configured, except in mock
    mode, which stays fully offline."""
    from cori.config import get_settings
    from cori.legacy.ocr import azure_di
    return get_settings().llm_provider != "mock" and azure_di.is_configured()


def _ocr_or_layer(path: str, max_pages: int, layer: str) -> tuple[str, str, list[str]]:
    """Return (text, source, notes). Falls back to the pdfplumber text layer
    when Document Intelligence is not configured or fails."""
    notes: list[str] = []
    if ocr_enabled():
        from cori.legacy.ocr import azure_di
        try:
            return azure_di.analyze_layout(path, max_pages).text, "azure_di", notes
        except Exception as exc:  # network / service errors: keep going on the text layer
            log.exception("Document Intelligence failed for %s", path)
            notes.append(f"OCR failed ({type(exc).__name__}: {exc}); used the PDF text layer instead.")
    return layer, "pdfplumber", notes


def load_document(path: str, with_images: bool, dpi: int = 150, max_pages: int = 5,
                  ocr: bool = False) -> DocumentContent:
    layer, count = extract_text(path, max_pages)
    text, source, notes = layer, "pdfplumber", []
    if ocr:
        text, source, notes = _ocr_or_layer(path, max_pages, layer)
    if count > max_pages:
        notes.append(f"Document has {count} pages; only the first {max_pages} were read.")
    images = render_pages(path, dpi, max_pages) if with_images else []
    return DocumentContent(path=path, text=text, page_count=count, images=images, text_source=source, notes=notes,
                           text_layer=layer)


def image_kind(data: bytes) -> str | None:
    return next((kind for sig, kind in IMAGE_SIGNATURES.items() if data.startswith(sig)), None)


def image_to_pdf(data: bytes) -> bytes:
    """Wrap a JPEG/PNG/TIFF (multi-page TIFF included) as a PDF, one page per
    frame, so everything downstream only ever handles PDFs."""
    import pymupdf

    kind = image_kind(data)
    if not kind:
        raise ValueError("not a supported image (JPEG, PNG or TIFF)")
    with pymupdf.open(stream=data, filetype=kind) as img:
        return img.convert_to_pdf()


def pdf_name(filename: str) -> str:
    stem, ext = os.path.splitext(filename)
    return filename if ext.lower() == ".pdf" else f"{stem or 'invoice'}.pdf"
