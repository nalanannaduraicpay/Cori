"""Azure AI Document Intelligence ``prebuilt-layout`` reader.

Works on scanned and native PDFs alike and returns Markdown (tables kept as
Markdown tables) with a ``<!-- page N -->`` marker before each page, so the
text extractor can tell a cover email from the invoice pages.

Configured through .env: AZURE_DOCINTEL_ENDPOINT and AZURE_DOCINTEL_KEY.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

MODEL_ID = "prebuilt-layout"


class OcrUnavailable(RuntimeError):
    """Document Intelligence is not configured."""


@dataclass
class OcrResult:
    text: str
    page_count: int  # pages analysed
    pages: list[str] = field(default_factory=list)  # markdown per analysed page
    model: str = MODEL_ID


def is_configured() -> bool:
    return bool(os.getenv("AZURE_DOCINTEL_ENDPOINT") and os.getenv("AZURE_DOCINTEL_KEY"))


def _client():
    if not is_configured():
        raise OcrUnavailable("AZURE_DOCINTEL_ENDPOINT / AZURE_DOCINTEL_KEY not set")
    from azure.ai.documentintelligence import DocumentIntelligenceClient
    from azure.core.credentials import AzureKeyCredential
    return DocumentIntelligenceClient(os.environ["AZURE_DOCINTEL_ENDPOINT"],
                                      AzureKeyCredential(os.environ["AZURE_DOCINTEL_KEY"]))


def _page_text(content: str, page) -> str:
    return "".join(content[s.offset:s.offset + s.length] for s in (page.spans or []))


def analyze_layout(path: str, max_pages: int = 10) -> OcrResult:
    from azure.ai.documentintelligence.models import DocumentContentFormat

    with open(path, "rb") as fh:
        poller = _client().begin_analyze_document(
            MODEL_ID, fh, pages=f"1-{max_pages}", output_content_format=DocumentContentFormat.MARKDOWN,
            content_type="application/octet-stream")
    result = poller.result()
    content = result.content or ""
    pages = [_page_text(content, p).replace("<!-- PageBreak -->", "").strip() for p in (result.pages or [])]
    if not pages and content:
        pages = [content]
    text = "\n\n".join(f"<!-- page {i} -->\n{t}" for i, t in enumerate(pages, start=1))
    return OcrResult(text=text, page_count=len(pages), pages=pages)
