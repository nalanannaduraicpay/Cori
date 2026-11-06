"""LangGraph state definitions."""
from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict


class ReviewState(TypedDict, total=False):
    run_id: str
    document_id: int
    firm_id: int
    record: dict[str, Any]  # cori_documents.extracted_json; the graph never re-parses
    lines: list[dict]  # numbered LiteParse lines from parse_json
    ocr_used: bool
    matters: list[dict]
    match: dict[str, Any]  # resolve_vendor: vendor row (or None), score, closest name
    accounts: list[dict]  # the vendor's bank accounts on file
    history: list[dict]  # the vendor's paid invoices with matter lines
    reviewed: list[dict]  # invoice numbers Cori already reviewed for this vendor
    flags: Annotated[list[dict], operator.add]  # fan-in from verify | anomaly | split
    split: dict[str, Any]
    outcome: dict[str, Any]  # decision, risk_score, confidence, reasons, approvers
    review_id: int


class BatchState(TypedDict, total=False):
    run_id: str
    document_ids: list[int]
    results: Annotated[list[dict[str, Any]], operator.add]  # fan-in from per-document subgraphs
