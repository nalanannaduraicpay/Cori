"""LangGraph orchestration ("Send to Cori").

Batch graph:
    START -> intake -> [Send(review_document) per document] -> END
    (bounded by ``max_concurrency`` = config max_concurrent_invoices)

Per-document review graph:
    START -> load_document -> resolve_vendor -> verify | anomaly | split (parallel) -> decide -> save -> END

The graph reads what upload stored (``extracted_json`` and the numbered lines
in ``parse_json``) and never re-parses or calls an LLM, so a review is
deterministic and can be re-run. Flags from the three parallel agents are
merged by the list reducer on ``ReviewState.flags``. Every node writes a
``cori_agent_runs`` row with its output, so any decision can be reconstructed.
"""
from __future__ import annotations

import functools
import logging
import uuid
from datetime import date
from typing import Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from cori.agents.anomaly import run_anomaly
from cori.agents.decide import decide
from cori.agents.flags import value
from cori.agents.split import run_split
from cori.agents.vendor import resolve_vendor
from cori.agents.verify import run_verify
from cori.config import Settings, get_settings
from cori.db import store
from cori.graph.state import BatchState, ReviewState

log = logging.getLogger(__name__)
DETERMINISTIC = "deterministic-python"
RULES_VERSION = "review-rules.v1"


def audited(agent: str):
    """Log the node's output (or error) to cori_agent_runs."""
    def deco(fn: Callable[[ReviewState], dict]):
        @functools.wraps(fn)
        def wrapper(state: ReviewState) -> dict:
            started = store.now()
            try:
                out = fn(state)
            except Exception as exc:
                store.log_agent_run(run_id=state["run_id"], document_id=state["document_id"], agent=agent,
                                    status="ERROR", started_at=started, model=DETERMINISTIC,
                                    prompt_version=RULES_VERSION, error=f"{type(exc).__name__}: {exc}")
                raise
            audit = out.pop("_audit", None)
            store.log_agent_run(run_id=state["run_id"], document_id=state["document_id"], agent=agent, status="OK",
                                started_at=started, model=DETERMINISTIC, prompt_version=RULES_VERSION,
                                output=audit if audit is not None else out)
            return out
        return wrapper
    return deco


def build_review_graph(settings: Settings, today: date | None = None):
    cfg = settings.review

    @audited("load_document")
    def load_document(state: ReviewState) -> dict:
        doc = store.get_document(state["document_id"])
        if doc is None:
            raise LookupError(f"document {state['document_id']} not found")
        if doc["status"] not in (store.EXTRACTED, store.REVIEWED) or not doc.get("extracted_json"):
            raise store.StatusError(f"document {doc['id']} is {doc['status']}; only extracted documents can be "
                                    f"sent to Cori")
        record, lines = doc["extracted_json"], (doc.get("parse_json") or {}).get("lines", [])
        return {"firm_id": doc["firm_id"], "record": record, "lines": lines, "ocr_used": bool(doc.get("ocr_used")),
                "matters": store.list_matters(doc["firm_id"]),
                "_audit": {"filename": doc["filename"], "status": doc["status"], "lines": len(lines),
                           "ocr_used": bool(doc.get("ocr_used"))}}

    @audited("resolve_vendor")
    def resolve(state: ReviewState) -> dict:
        match = resolve_vendor(value(state["record"], "vendor_name"), store.list_vendors(state["firm_id"]),
                               cfg.vendor_match_threshold)
        vendor = match["vendor"]
        out = {"match": match, "accounts": [], "history": [], "reviewed": []}
        if vendor is not None:
            out.update(accounts=store.vendor_bank_accounts_for(vendor["id"]),
                       history=store.vendor_history(vendor["id"]),
                       reviewed=store.reviewed_invoice_numbers(vendor["id"], exclude_document_id=state["document_id"]))
        out["_audit"] = {"vendor_id": vendor["id"] if vendor else None, "vendor": vendor["name"] if vendor else None,
                         "score": match["score"], "closest": match["closest"], "accounts": len(out["accounts"]),
                         "history": len(out["history"]), "reviewed_elsewhere": len(out["reviewed"])}
        return out

    @audited("verify")
    def verify(state: ReviewState) -> dict:
        flags = run_verify(state["record"], state["match"]["vendor"], state["lines"], cfg, today,
                           ocr_used=state.get("ocr_used", False))
        return {"flags": flags}

    @audited("anomaly")
    def anomaly(state: ReviewState) -> dict:
        flags = run_anomaly(state["record"], state["match"], state["accounts"], state["history"],
                            state["reviewed"], state["lines"], cfg)
        return {"flags": flags}

    @audited("split")
    def split(state: ReviewState) -> dict:
        res = run_split(state["record"], state["match"]["vendor"], state["history"], state["matters"], cfg)
        flags = res.pop("flags")
        return {"split": res, "flags": flags, "_audit": {**res, "flags": flags}}

    @audited("decide")
    def decide_node(state: ReviewState) -> dict:
        return {"outcome": decide(state["record"], state.get("flags", []), state["split"], cfg)}

    @audited("save")
    def save(state: ReviewState) -> dict:
        outcome, vendor = state["outcome"], state["match"]["vendor"]
        review_id = store.save_review(
            document_id=state["document_id"], vendor_id=vendor["id"] if vendor else None,
            decision=outcome["decision"], risk_score=outcome["risk_score"], confidence=outcome["confidence"],
            reasons=outcome["reasons"], approvers=outcome["approvers"], flags=state.get("flags", []),
            splits=state["split"]["lines"])
        return {"review_id": review_id}

    g = StateGraph(ReviewState)
    g.add_node("load_document", load_document)
    g.add_node("resolve_vendor", resolve)
    g.add_node("verify", verify)
    g.add_node("anomaly", anomaly)
    g.add_node("split", split)
    g.add_node("decide", decide_node)
    g.add_node("save", save)
    g.add_edge(START, "load_document")
    g.add_edge("load_document", "resolve_vendor")
    for agent in ("verify", "anomaly", "split"):
        g.add_edge("resolve_vendor", agent)
    g.add_edge(["verify", "anomaly", "split"], "decide")  # join: wait for all three
    g.add_edge("decide", "save")
    g.add_edge("save", END)
    return g.compile()


def build_batch_graph(settings: Settings | None = None, today: date | None = None):
    settings = settings or get_settings()
    review_graph = build_review_graph(settings, today)

    def intake(state: BatchState) -> dict:
        store.log_agent_run(run_id=state["run_id"], document_id=None, agent="cori_supervisor", status="OK",
                            started_at=store.now(), model=DETERMINISTIC, prompt_version=RULES_VERSION,
                            output={"document_ids": state["document_ids"],
                                    "max_concurrency": settings.max_concurrent_invoices})
        return {}

    def fan_out(state: BatchState):
        return [Send("review_document", {"run_id": state["run_id"], "document_id": d})
                for d in state["document_ids"]]

    def review_document(payload: dict) -> dict:
        document_id = payload["document_id"]
        try:
            out = review_graph.invoke({"run_id": payload["run_id"], "document_id": document_id, "flags": []})
        except Exception as exc:
            log.exception("review of document %s failed", document_id)
            return {"results": [{"document_id": document_id, "error": f"{type(exc).__name__}: {exc}"}]}
        o = out["outcome"]
        return {"results": [{"document_id": document_id, "review_id": out["review_id"], "decision": o["decision"],
                             "risk_score": o["risk_score"], "confidence": o["confidence"],
                             "flags": len(out.get("flags", []))}]}

    g = StateGraph(BatchState)
    g.add_node("intake", intake)
    g.add_node("review_document", review_document)
    g.add_edge(START, "intake")
    g.add_conditional_edges("intake", fan_out, ["review_document"])
    g.add_edge("review_document", END)
    return g.compile()


def run_review(document_ids: list[int], settings: Settings | None = None, today: date | None = None) -> dict:
    """Review documents; returns ``{"run_id", "results": [...]}`` in the order requested."""
    settings = settings or get_settings()
    run_id = uuid.uuid4().hex
    graph = build_batch_graph(settings, today)
    out = graph.invoke({"run_id": run_id, "document_ids": list(document_ids), "results": []},
                       config={"max_concurrency": settings.max_concurrent_invoices})
    by_id = {r["document_id"]: r for r in out.get("results", [])}
    return {"run_id": run_id, "results": [by_id[d] for d in document_ids if d in by_id]}
