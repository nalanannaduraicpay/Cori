"""Use cases behind the API: upload documents, send them to Cori, record AP feedback.

Upload, per file:
    hash -> reject a file already uploaded (same SHA-256) -> UPLOADED
    -> LiteParse from bytes -> save the original (and screenshots of OCR'd pages) -> PARSED
    -> extraction agent -> EXTRACTED
Any failure marks the document FAILED with a plain-English error. The review
graph runs later, on "Send to Cori" (``run_cori``).
"""
from __future__ import annotations

import hashlib
import logging
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cori.agents.extraction import ExtractionError, extract
from cori.config import Settings, get_settings
from cori.db import store
from cori.graph.build_graph import run_review
from cori.parsing.parser import DocumentParser, ParseError, ParseTimeoutError, get_parser

log = logging.getLogger(__name__)
PDF_MAGIC = b"%PDF-"


class NotFound(LookupError):
    pass


def safe_name(filename: str) -> str:
    name = Path(filename or "document.pdf").name
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", name).strip(" .") or "document.pdf"
    return name if name.lower().endswith(".pdf") else f"{name}.pdf"


def document_dir(settings: Settings, document_id: int) -> Path:
    return settings.upload_dir / "documents" / str(document_id)


def page_image_path(settings: Settings, document_id: int, page: int) -> Path:
    return document_dir(settings, document_id) / f"page-{page}.png"


def _summary(document_id: int) -> dict:
    doc = store.get_document(document_id)
    return {"document_id": doc["id"], "filename": doc["filename"], "status": doc["status"],
            "ocr_used": doc["ocr_used"], "mean_confidence": doc["mean_confidence"], "error": doc["error"]}


def ingest_one(filename: str, data: bytes, firm_id: int, settings: Settings | None = None,
               parser: DocumentParser | None = None) -> dict:
    settings = settings or get_settings()
    parser = parser or get_parser()
    filename = safe_name(filename)
    if not data.startswith(PDF_MAGIC):
        return {"document_id": None, "filename": filename, "status": "REJECTED",
                "error": "Only PDF files can be uploaded; this file is not a PDF."}
    sha256 = hashlib.sha256(data).hexdigest()
    existing = store.find_document_by_sha256(sha256)
    if existing and existing["status"] == store.FAILED:  # same file again after a failure: retry it
        store.reopen_document(existing["id"])
        return process(existing["id"], existing["filename"], data, settings, parser)
    if existing:
        return {"document_id": existing["id"], "filename": filename, "status": "DUPLICATE",
                "error": f"This exact file was already uploaded as document {existing['id']} "
                         f"({existing['filename']}); it was not added again."}
    document_id = store.insert_document(firm_id=firm_id, filename=filename, sha256=sha256)
    return process(document_id, filename, data, settings, parser)


def retry(document_id: int, settings: Settings | None = None, parser: DocumentParser | None = None) -> dict:
    """Process a FAILED document again from its saved original (e.g. after adding the API key)."""
    settings = settings or get_settings()
    doc = store.get_document(document_id)
    if doc is None:
        raise NotFound(f"document {document_id} not found")
    if doc["status"] != store.FAILED:
        raise store.StatusError(f"document {document_id} is {doc['status']}; only FAILED documents can be retried")
    if not doc.get("file_path") or not Path(doc["file_path"]).exists():
        raise NotFound(f"the original file of document {document_id} is missing; upload it again")
    store.reopen_document(document_id)
    return process(document_id, doc["filename"], Path(doc["file_path"]).read_bytes(), settings,
                   parser or get_parser())


def process(document_id: int, filename: str, data: bytes, settings: Settings, parser: DocumentParser) -> dict:
    """UPLOADED document -> parse -> save original + OCR screenshots -> extract."""
    run_id = f"upload-{uuid.uuid4().hex}"
    folder = document_dir(settings, document_id)

    started = store.now()
    try:
        parsed = parser.parse(data)
        parse_error = None
    except ParseTimeoutError as exc:
        parsed, parse_error = None, (f"Reading the PDF took longer than {exc.timeout:g} seconds and was stopped. "
                                     f"The file may be damaged or very large; try re-saving it as PDF.")
    except ParseError as exc:
        parsed, parse_error = None, f"The PDF could not be read ({exc}). Check that it opens, then upload it again."
    finally:  # keep the original even when parsing fails, so AP can open it
        folder.mkdir(parents=True, exist_ok=True)
        original = folder / filename
        original.write_bytes(data)
        store.update_document(document_id, file_path=str(original))
    store.log_agent_run(run_id=run_id, document_id=document_id, agent="parser", started_at=started,
                        status="ERROR" if parse_error else "OK", error=parse_error,
                        model=parsed.engine if parsed else "liteparse",
                        output=None if parsed is None else {
                            "ocr_enabled": parsed.ocr_enabled, "ocr_used": parsed.ocr_used,
                            "mean_confidence": parsed.mean_confidence, "pages": parsed.pages})
    if parsed is None:
        store.fail_document(document_id, parse_error)
        return _summary(document_id)
    store.update_document(document_id, status=store.PARSED, parse_json=parsed.to_json(), ocr_used=parsed.ocr_used,
                          mean_confidence=parsed.mean_confidence)
    try:
        for page, png in parser.screenshots(original, parsed.ocr_pages).items():
            page_image_path(settings, document_id, page).write_bytes(png)
    except ParseError:
        log.warning("could not screenshot OCR pages of document %s", document_id, exc_info=True)

    started = store.now()
    try:
        record = extract(parsed.lines, settings)
    except ExtractionError as exc:
        store.log_agent_run(run_id=run_id, document_id=document_id, agent="extraction", started_at=started,
                            status="ERROR", error=str(exc), prompt_version=settings.extraction.prompt)
        store.fail_document(document_id, str(exc))
        return _summary(document_id)
    except Exception as exc:
        log.exception("extraction failed for document %s", document_id)
        store.log_agent_run(run_id=run_id, document_id=document_id, agent="extraction", started_at=started,
                            status="ERROR", error=f"{type(exc).__name__}: {exc}")
        store.fail_document(document_id, f"Cori could not read the invoice fields ({type(exc).__name__}).")
        return _summary(document_id)
    meta = record["extraction"]
    store.log_agent_run(run_id=run_id, document_id=document_id, agent="extraction", started_at=started, status="OK",
                        model=f"{meta['provider']}:{meta['model']}", prompt_version=meta["prompt_version"],
                        output=record)
    store.update_document(document_id, status=store.EXTRACTED, extracted_json=record)
    return _summary(document_id)


def ingest(files: list[tuple[str, bytes]], firm_id: int, settings: Settings | None = None,
           parser: DocumentParser | None = None) -> list[dict]:
    """Upload several files; results come back in the order given."""
    settings = settings or get_settings()
    if store.get_firm(firm_id) is None:
        raise NotFound(f"firm {firm_id} not found")
    parser = parser or get_parser()
    workers = max(1, min(settings.extraction.max_concurrent_uploads, len(files)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(lambda f: ingest_one(f[0], f[1], firm_id, settings, parser), files))


def run_cori(document_ids: list[int], settings: Settings | None = None) -> dict:
    """Send documents to the review graph ("Send to Cori")."""
    missing = [d for d in document_ids if store.get_document(d) is None]
    if missing:
        raise NotFound(f"document(s) not found: {', '.join(map(str, missing))}")
    return run_review(document_ids, settings)


def page_image(document_id: int, page: int, settings: Settings | None = None,
               parser: DocumentParser | None = None) -> Path:
    """PNG of a page: the OCR screenshot saved at upload, or rendered now and kept."""
    settings = settings or get_settings()
    doc = store.get_document(document_id)
    if doc is None or not doc.get("file_path"):
        raise NotFound(f"document {document_id} has no file")
    path = page_image_path(settings, document_id, page)
    if not path.exists():
        shots = (parser or get_parser()).screenshots(Path(doc["file_path"]), [page])
        if page not in shots:
            raise NotFound(f"document {document_id} has no page {page}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(shots[page])
    return path
