"""Read models for the console: the agent map, system status, activity and run traces.

The map's review section comes from the compiled LangGraph graph
(``build_review_graph(...).get_graph()``), so a node or edge added to the graph
shows up without touching this file. The upload steps (parser -> extraction)
are not graph nodes: they run in ``cori.service.process`` in that order, and are
declared here. ``tests/test_console.py`` checks both against what a real
upload and review write to ``cori_agent_runs``.

Every count, time and model shown comes from ``cori_agent_runs``,
``cori_documents``, ``cori_reviews`` and ``cori_flags``; every threshold comes
from the loaded ``Settings``.
"""
from __future__ import annotations

import os
from collections import defaultdict

from cori.config import Settings, get_settings
from cori.db import store
from cori.graph.build_graph import build_review_graph

UPLOAD_STEPS = ("parser", "extraction")  # cori.service.process, in this order
SUPERVISOR = "cori_supervisor"  # the batch graph's intake node (cori.graph.build_graph.build_batch_graph)
CORI = "cori"  # the conversation agent (cori.console.chat); not part of the invoice runs


def chat_ready() -> bool:
    """True when an Anthropic credential is in the environment (.env is loaded by cori.config)."""
    return bool(os.getenv("ANTHROPIC_API_KEY", "").strip() or os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip())


def _pct(x: float) -> str:
    return f"{x:.0%}"


def agent_catalog(settings: Settings) -> dict[str, dict]:
    """What each agent does, with the thresholds it uses right now."""
    cfg, p, x = settings.review, settings.parser, settings.extraction
    w = cfg.severity_weights
    provider = settings.llm_provider
    extraction_engine = (f"Claude ({settings.extraction_model}, effort {x.effort})" if provider == "anthropic"
                         else "offline mock reader (understands only the test invoices)" if provider == "mock"
                         else f"LLM_PROVIDER={provider} (not supported for extraction)")
    try:
        ocr_engine = p.engine()
    except ValueError as exc:
        ocr_engine = f"invalid ({exc})"
    return {
        CORI: {
            "label": "Cori", "stage": "contact", "kind": "conversation",
            "engine": f"Claude ({settings.chat.model}, effort {settings.chat.effort})",
            "summary": "The agent you talk to. Answers questions about documents, reviews and the other agents "
                       "from the database, and proposes runs that you confirm.",
            "rules": ["Reads the database through read-only tools; never changes data on its own",
                      "Can propose “Send to Cori” or a retry; nothing runs until you click Confirm",
                      "Never approves, rejects or pays an invoice; routing decisions come only from the review run"],
        },
        "parser": {
            "label": "Parser", "stage": "upload", "kind": "ocr",
            "engine": f"LiteParse, OCR: {ocr_engine} ({settings.ocr_language})",
            "summary": "Reads the PDF's text layer and runs OCR only on pages that need it.",
            "rules": ["Exact duplicate files (same SHA-256) are rejected before parsing",
                      f"OCR only on pages flagged scanned or sparse (engine: {ocr_engine})",
                      f"A parse that takes longer than {p.parse_timeout:g} s is stopped and the document FAILS",
                      f"Text items within {p.line_y_tolerance:g} pt vertically form one numbered line"],
        },
        "extraction": {
            "label": "Extraction", "stage": "upload", "kind": "llm" if provider == "anthropic" else "mock",
            "engine": extraction_engine,
            "summary": "Reads the invoice fields from the numbered lines, with the line each came from.",
            "rules": ["Fields: vendor, invoice number, date, currency, Your Ref, subtotal, tax, total, IBAN, SWIFT, "
                      "line items",
                      f"Each field's confidence is the OCR confidence of its own text, capped at {_pct(x.confidence_cap)}",
                      "Self-checks: IBAN mod-97, lines = subtotal, subtotal + tax = total",
                      "The model only reads; it never makes the routing decision"],
        },
        SUPERVISOR: {
            "label": "Supervisor", "stage": "review", "kind": "orchestrator", "engine": "LangGraph",
            "summary": "Starts a review run for the documents sent to Cori and fans out one review per document.",
            "rules": [f"Reviews up to {settings.max_concurrent_invoices} documents at a time",
                      "Only EXTRACTED or REVIEWED documents can be sent; a re-run adds a new review"],
        },
        "load_document": {
            "label": "Load document", "stage": "review", "kind": "step", "engine": "deterministic Python",
            "summary": "Loads what upload stored (fields and numbered lines). Never re-parses or calls a model.",
            "rules": ["Refuses documents that are not EXTRACTED or REVIEWED"],
        },
        "resolve_vendor": {
            "label": "Resolve vendor", "stage": "review", "kind": "rules", "engine": "deterministic Python",
            "summary": "Matches the vendor name against the vendor master and loads its bank accounts and history.",
            "rules": [f"Fuzzy name match counts at a score of {cfg.vendor_match_threshold:g} or more",
                      "Loads bank accounts on file, paid invoice history and invoices Cori already reviewed"],
        },
        "verify": {
            "label": "Verify", "stage": "review", "kind": "rules", "engine": "deterministic Python",
            "summary": "Checks the invoice against itself: required fields, confidence, arithmetic, IBAN, dates.",
            "rules": [f"Required field missing ({', '.join(cfg.required_fields)}) → high",
                      f"A field read below {_pct(cfg.min_field_confidence)} confidence → medium",
                      "Lines do not add up, or subtotal + tax ≠ total → high",
                      "IBAN fails its checksum → high",
                      "Currency differs from the vendor's default → medium",
                      f"Dated in the future → medium; older than {cfg.max_invoice_age_days} days → low",
                      "Text addressed to AI systems in the invoice → high"],
        },
        "anomaly": {
            "label": "Anomaly", "stage": "review", "kind": "rules", "engine": "deterministic Python",
            "summary": "Compares the invoice with the vendor master and billing history.",
            "rules": ["Vendor not in the vendor master → high",
                      "IBAN not on file for the vendor → high; SWIFT/BIC changed → medium",
                      "Invoice number already paid, or already sent to Cori → high",
                      f"Same amount billed within {cfg.duplicate_amount_window_days} days → medium",
                      f"Total above {cfg.amount_spike_multiple:g}× the vendor's median → medium",
                      "The invoice announces new bank details → medium"],
        },
        "split": {
            "label": "Split", "stage": "review", "kind": "rules", "engine": "deterministic Python",
            "summary": "Allocates the invoice to matters and finds the responsible attorneys (the approvers).",
            "rules": ["1. Matter references on the lines → split by line amounts",
                      "2. Your Ref names a matter → 100% to it",
                      f"3. The vendor's most common historical split (medium flag below {_pct(cfg.min_split_confidence)})",
                      "4. Otherwise a medium flag and AP codes it",
                      "Marks lines whose matter currency differs (FX needed)"],
        },
        "decide": {
            "label": "Decide", "stage": "review", "kind": "rules", "engine": "deterministic Python",
            "summary": "Turns the flags, confidence and split into AUTO_APPROVE or AP_REVIEW.",
            "rules": [f"Risk = {w.high} per high + {w.medium} per medium + {w.low} per low flag, capped at {cfg.risk_cap}",
                      "Confidence = the lowest of the required fields' and the split's confidence",
                      f"AUTO_APPROVE only with no high or medium flag and confidence ≥ "
                      f"{_pct(cfg.auto_approve_min_confidence)}; otherwise AP_REVIEW",
                      "Approvers = the responsible attorneys of the split's matters"],
        },
        "save": {
            "label": "Save", "stage": "review", "kind": "step", "engine": "deterministic Python",
            "summary": "Writes the review, its flags and split in one transaction; the document becomes REVIEWED.",
            "rules": ["Only Cori's own tables are written; reference tables are read-only"],
        },
    }


def review_graph_topology(settings: Settings) -> tuple[list[str], list[tuple[str, str]]]:
    """Nodes and edges of the compiled per-document review graph, without START/END."""
    g = build_review_graph(settings).get_graph()
    nodes = [n for n in g.nodes if not n.startswith("__")]
    edges = [(e.source, e.target) for e in g.edges if not e.source.startswith("__") and not e.target.startswith("__")]
    return nodes, edges


def _stats_by_agent() -> dict[str, dict]:
    stats: dict[str, dict] = defaultdict(lambda: {"ok": 0, "error": 0, "last_finished_at": None, "last_id": None})
    for row in store.agent_run_stats():
        s = stats[row["agent"]]
        s["ok" if row["status"] == "OK" else "error"] += row["count"]
        if s["last_id"] is None or row["last_id"] > s["last_id"]:
            s["last_id"], s["last_finished_at"] = row["last_id"], row["last_finished_at"]
    last = {r["id"]: r for r in store.agent_runs_by_ids([s["last_id"] for s in stats.values()])}
    for s in stats.values():
        row = last.get(s.pop("last_id"))
        s["last_status"] = row["status"] if row else None
        s["last_model"] = row["model"] if row else None
        s["last_document_id"] = row["document_id"] if row else None
        s["last_run_id"] = row["run_id"] if row else None
    return stats


def agent_map(settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
    catalog = agent_catalog(settings)
    review_nodes, review_edges = review_graph_topology(settings)
    order = [CORI, *UPLOAD_STEPS, SUPERVISOR, *review_nodes]
    stats = _stats_by_agent()
    flags: dict[str, dict] = defaultdict(dict)
    for row in store.latest_flag_counts():
        flags[row["agent"]][row["severity"]] = row["count"]
    nodes = []
    for name in order:
        info = catalog.get(name) or {"label": name, "stage": "review", "kind": "step", "engine": None,
                                     "summary": "A review graph node with no description yet.", "rules": []}
        nodes.append({"id": name, **info,
                      "runs": None if name == CORI else stats.get(name, {"ok": 0, "error": 0}),
                      "flags_on_current_reviews": dict(flags.get(name, {})),
                      "ready": chat_ready() if name == CORI else None})
    edges = [
        {"source": CORI, "target": SUPERVISOR, "kind": "confirmed", "label": "proposes runs you confirm"},
        {"source": UPLOAD_STEPS[0], "target": UPLOAD_STEPS[1], "kind": "flow", "label": None},
        {"source": UPLOAD_STEPS[1], "target": SUPERVISOR, "kind": "handoff", "label": "Send to Cori"},
        {"source": SUPERVISOR, "target": review_nodes[0], "kind": "fanout", "label": "one review per document"},
        *({"source": s, "target": t, "kind": "flow", "label": None} for s, t in review_edges),
    ]
    return {"nodes": nodes, "edges": edges}


def system_status(settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
    try:
        db_ok, db_error = store.ping(), None
    except Exception as exc:  # noqa: BLE001 - report it, the console still loads
        db_ok, db_error = False, str(exc)
    out = {
        "database": {"backend": store.db_url().split("://")[0].split("+")[0], "ok": db_ok, "error": db_error},
        "extraction": {"provider": settings.llm_provider,
                       "model": settings.extraction_model if settings.llm_provider == "anthropic" else None},
        "ocr_engine": _safe_engine(settings),
        "chat": {"ready": chat_ready(), "model": settings.chat.model},
        "warnings": warnings(settings),
        "firms": [], "documents": {}, "decisions": {}, "waiting_for_review": [], "in_progress": [], "failed": [],
    }
    if not db_ok:
        return out
    out["firms"] = store.list_firms()
    out["documents"] = store.document_status_counts()
    decisions: dict[str, int] = defaultdict(int)
    for r in store.list_reviews():
        decisions[r["decision"]] += 1
    out["decisions"] = dict(decisions)
    for d in store.list_documents():
        brief = {"id": d["id"], "filename": d["filename"], "uploaded_at": d["uploaded_at"]}
        if d["status"] == store.EXTRACTED:
            out["waiting_for_review"].append(brief)
        elif d["status"] in (store.UPLOADED, store.PARSED):
            out["in_progress"].append({**brief, "status": d["status"]})
        elif d["status"] == store.FAILED:
            out["failed"].append({**brief, "error": d["error"]})
    return out


def warnings(settings: Settings) -> list[str]:
    """Settings that will make uploads or the chat fail, in plain words."""
    out = []
    if settings.llm_provider == "anthropic" and not chat_ready():
        out.append("Uploads will fail at extraction: LLM_PROVIDER=anthropic but ANTHROPIC_API_KEY is empty in .env. "
                   "Add the key, or set LLM_PROVIDER=mock for the offline reader (test invoices only).")
    elif settings.llm_provider not in ("anthropic", "mock"):
        out.append(f"Uploads will fail at extraction: LLM_PROVIDER={settings.llm_provider} is not supported.")
    if not chat_ready():
        out.append("Chat with Cori needs ANTHROPIC_API_KEY in .env (restart the server after adding it).")
    engine = _safe_engine(settings)
    if engine == "azure" and not (os.getenv("AZURE_DOCINTEL_ENDPOINT", "").strip()
                                  and os.getenv("AZURE_DOCINTEL_KEY", "").strip()):
        out.append("OCR engine is azure but AZURE_DOCINTEL_ENDPOINT or AZURE_DOCINTEL_KEY is empty.")
    elif engine.startswith("invalid"):
        out.append(f"OCR engine setting is {engine}.")
    return out


def _safe_engine(settings: Settings) -> str:
    try:
        return settings.parser.engine()
    except ValueError as exc:
        return f"invalid: {exc}"


def run_kind(run_id: str) -> str:
    return "upload" if run_id.startswith("upload-") else "review"


def activity(limit: int = 100, after_id: int | None = None) -> dict:
    rows = store.recent_agent_runs(limit=limit, after_id=after_id)
    for r in rows:
        r["run_kind"] = run_kind(r["run_id"])
    runs = store.recent_runs(limit=30)
    for r in runs:
        r["run_kind"] = run_kind(r["run_id"])
    return {"agent_runs": rows, "runs": runs, "server_time": store.now()}


def run_detail(run_id: str) -> dict | None:
    """Every agent row of one run, plus the outcome of each document it reviewed."""
    rows = store.runs_by_run_id(run_id)
    if not rows:
        return None
    for r in rows:
        r["output"] = r.pop("output_json")
    documents = {}
    for r in rows:
        if r["document_id"] is not None and r["document_id"] not in documents:
            documents[r["document_id"]] = {"document_id": r["document_id"], "filename": r["filename"]}
    for r in rows:
        if r["agent"] == "save" and r["status"] == "OK":
            review = store.get_review((r["output"] or {}).get("review_id"))
            if review:
                documents[r["document_id"]]["review"] = {k: review[k] for k in (
                    "id", "decision", "risk_score", "confidence")}
    return {"run_id": run_id, "run_kind": run_kind(run_id), "steps": rows, "documents": list(documents.values())}
