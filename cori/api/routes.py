"""HTTP API: upload invoices, send them to Cori, work the review queue.

Amounts are returned as strings ("8375.50") so no precision is lost in JSON.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from cori import service
from cori.config import get_settings
from cori.db import store

router = APIRouter()
DECISIONS = ("AUTO_APPROVE", "AP_REVIEW")
STATUSES = (store.UPLOADED, store.PARSED, store.EXTRACTED, store.REVIEWED, store.FAILED)


class JsonResponse(JSONResponse):
    """JSON with Decimals as strings and dates in ISO format."""

    def render(self, content: Any) -> bytes:
        return json.dumps(content, default=store.json_default, ensure_ascii=False).encode("utf-8")


class RunRequest(BaseModel):
    document_ids: list[int] = Field(min_length=1, description="Documents to review (status EXTRACTED or REVIEWED)")


class Correction(BaseModel):
    field: str = Field(description="Field name, e.g. invoice_number, iban, total, or split")
    cori_value: str | None = Field(None, description="What Cori had")
    ap_value: str | None = Field(None, description="The correct value according to AP")


class FeedbackRequest(BaseModel):
    corrections: list[Correction] = Field(min_length=1)


def _not_found(exc: Exception):
    raise HTTPException(status_code=404, detail=str(exc))


def enrich_review(review: dict, firm_id: int) -> dict:
    """Add matter, client and attorney names to the split lines."""
    matters = {m["id"]: m for m in store.list_matters(firm_id)}
    for s in review.get("splits", []):
        m = matters.get(s["matter_id"], {})
        s.update(matter_number=m.get("matter_number"), matter_description=m.get("description"),
                 client_name=m.get("client_name"), attorney_name=m.get("attorney_name"),
                 attorney_email=m.get("attorney_email"))
    vendor = store.get_vendor(review["vendor_id"]) if review.get("vendor_id") else None
    review["vendor_name"] = vendor["name"] if vendor else None
    return review


@router.get("/health", tags=["system"])
def health():
    settings = get_settings()
    try:
        db_ok = store.ping()
    except Exception as exc:  # noqa: BLE001 - report, don't fail the probe
        db_ok, db_error = False, str(exc)
    else:
        db_error = None
    return {"status": "ok" if db_ok else "degraded", "database": store.db_url().split("://")[0],
            "database_ok": db_ok, "database_error": db_error, "llm_provider": settings.llm_provider,
            "extraction_model": settings.extraction_model if settings.llm_provider == "anthropic" else "mock",
            "ocr_language": settings.ocr_language}


@router.post("/documents", tags=["documents"], status_code=201, response_class=JsonResponse)
def upload_documents(files: list[UploadFile] = File(..., description="Invoice PDFs"),
                     firm_id: int = Form(..., description="The law firm the invoices are billed to")):
    """Upload invoices: each is hashed (exact duplicates are not added again), parsed with LiteParse
    (OCR only when a page needs it), and read by the extraction agent. Send them to Cori afterwards."""
    payload = [(f.filename or "document.pdf", f.file.read()) for f in files]
    try:
        results = service.ingest(payload, firm_id)
    except service.NotFound as exc:
        _not_found(exc)
    return JsonResponse({"documents": results}, status_code=201)


@router.get("/documents", tags=["documents"], response_class=JsonResponse)
def list_documents(status: str | None = Query(None, enum=list(STATUSES)), firm_id: int | None = None):
    docs = store.list_documents(firm_id=firm_id, status=status)
    latest = {r["document_id"]: r for r in store.list_reviews()}
    for d in docs:
        r = latest.get(d["id"])
        d["review"] = {k: r[k] for k in ("id", "decision", "risk_score", "confidence", "run_at")} if r else None
    return JsonResponse({"documents": docs})


@router.get("/documents/{document_id}", tags=["documents"], response_class=JsonResponse)
def get_document(document_id: int):
    doc = store.get_document(document_id)
    if doc is None:
        raise HTTPException(404, f"document {document_id} not found")
    parse = doc.pop("parse_json") or {}
    doc["extracted"] = doc.pop("extracted_json")
    doc["pages"] = [{k: p[k] for k in ("page", "width", "height", "needs_ocr", "reasons", "ocr_text") if k in p}
                    for p in parse.get("pages", [])]
    doc["lines"] = [{k: ln[k] for k in ("n", "page", "text", "confidence")} for ln in parse.get("lines", [])]
    doc["parse_engine"] = parse.get("engine")
    review = store.latest_review(document_id)
    doc["review"] = enrich_review(review, doc["firm_id"]) if review else None
    return JsonResponse(doc)


@router.get("/documents/{document_id}/file", tags=["documents"])
def document_file(document_id: int):
    doc = store.get_document(document_id)
    if doc is None or not doc.get("file_path"):
        raise HTTPException(404, f"document {document_id} has no file")
    return FileResponse(doc["file_path"], media_type="application/pdf", filename=doc["filename"],
                        content_disposition_type="inline")


@router.get("/documents/{document_id}/pages/{page}", tags=["documents"])
def document_page(document_id: int, page: int):
    """PNG of one page (the OCR screenshot, or rendered on first request)."""
    try:
        path = service.page_image(document_id, page)
    except service.NotFound as exc:
        _not_found(exc)
    return FileResponse(path, media_type="image/png")


@router.post("/documents/{document_id}/retry", tags=["documents"], response_class=JsonResponse)
def retry_document(document_id: int):
    """Process a FAILED document again from its saved original (for example after adding the API key)."""
    try:
        return JsonResponse(service.retry(document_id))
    except service.NotFound as exc:
        _not_found(exc)
    except store.StatusError as exc:
        raise HTTPException(409, str(exc))


@router.get("/documents/{document_id}/runs", tags=["documents"], response_class=JsonResponse)
def document_runs(document_id: int):
    """Audit trail: every agent run for the document, with its output."""
    if store.get_document(document_id) is None:
        raise HTTPException(404, f"document {document_id} not found")
    return JsonResponse({"runs": store.agent_runs(document_id)})


@router.post("/cori/run", tags=["cori"], response_class=JsonResponse)
def send_to_cori(req: RunRequest):
    """"Send to Cori": run the review graph on extracted documents. Returns one result per
    document (decision, risk score, confidence) or the reason it could not be reviewed."""
    try:
        return JsonResponse(service.run_cori(req.document_ids))
    except service.NotFound as exc:
        _not_found(exc)


@router.get("/reviews", tags=["reviews"], response_class=JsonResponse)
def list_reviews(decision: str | None = Query(None, enum=list(DECISIONS))):
    """The review queue: the latest review of each document, newest first."""
    reviews = store.list_reviews(decision)
    vendor_names: dict[int, str | None] = {}
    for r in reviews:
        r["reasons"] = r.pop("reasons_json")
        r["approvers"] = r.pop("approvers_json")
        vid = r.get("vendor_id")
        if vid is not None and vid not in vendor_names:
            vendor_names[vid] = (store.get_vendor(vid) or {}).get("name")
        r["vendor_name"] = vendor_names.get(vid) if vid is not None else None
    return JsonResponse({"reviews": reviews})


@router.get("/reviews/{review_id}", tags=["reviews"], response_class=JsonResponse)
def get_review(review_id: int):
    review = store.get_review(review_id)
    if review is None:
        raise HTTPException(404, f"review {review_id} not found")
    doc = store.get_document(review["document_id"])
    review["reasons"] = review.pop("reasons_json")
    review["approvers"] = review.pop("approvers_json")
    review["filename"] = doc["filename"]
    return JsonResponse(enrich_review(review, doc["firm_id"]))


@router.post("/reviews/{review_id}/feedback", tags=["reviews"], status_code=201, response_class=JsonResponse)
def post_feedback(review_id: int, req: FeedbackRequest):
    """Record AP corrections to what Cori read or decided (kept for measuring and improving Cori)."""
    try:
        ids = store.insert_feedback(review_id, [c.model_dump() for c in req.corrections])
    except LookupError as exc:
        _not_found(exc)
    return JsonResponse({"feedback_ids": ids}, status_code=201)
