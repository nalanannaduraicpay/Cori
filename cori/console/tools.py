"""Cori's chat tools. All of them read; none of them writes.

Each tool returns plain JSON built from the database, so what Cori says can be
traced to a tool result (the console shows every call and its result). IBANs
are masked to their last four characters, as in the review agents' messages.

``propose_action`` is the only tool about changing anything, and it changes
nothing: it checks that the action is possible and hands it to the console,
where a person confirms it (``cori.console.chat.confirm``).
"""
from __future__ import annotations

import statistics
from typing import Any, Callable

from rapidfuzz import fuzz

from cori.agents.vendor import name_score
from cori.config import Settings
from cori.console import overview
from cori.db import store
from cori.rules.banking import mask_iban

STATUSES = [store.UPLOADED, store.PARSED, store.EXTRACTED, store.REVIEWED, store.FAILED]
DECISIONS = ["AUTO_APPROVE", "AP_REVIEW"]
ACTIONS = {"send_to_cori": "Send to Cori (run the review agents)", "retry_document": "Retry a FAILED document"}
FIELDS = ("vendor_name", "invoice_number", "invoice_date", "currency", "your_ref", "subtotal", "tax", "total",
          "iban", "swift")


class ToolInputError(ValueError):
    """The model's tool input does not match the tool's schema."""


def _obj(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TOOLS: list[dict] = [
    {"name": "get_status",
     "description": "Current state of the whole system: database and model settings, how many documents are in each "
                    "status, the latest decision counts, documents waiting for 'Send to Cori', documents still "
                    "being processed, and FAILED documents with their errors. Call it first for any 'what's going "
                    "on' question.",
     "input_schema": _obj({}, [])},
    {"name": "list_documents",
     "description": "Documents, newest first, with their status, vendor, invoice number, total and latest review "
                    "decision. Filter by status and/or by the latest review's decision.",
     "input_schema": _obj({
         "status": {"type": ["string", "null"], "enum": [*STATUSES, None], "description": "Only this status"},
         "decision": {"type": ["string", "null"], "enum": [*DECISIONS, None],
                      "description": "Only documents whose latest review has this decision"},
         "limit": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Maximum rows (default 25)"},
     }, [])},
    {"name": "find_documents",
     "description": "Find documents by part of the file name, the vendor name (as read or as matched) or the invoice "
                    "number (punctuation and case are ignored).",
     "input_schema": _obj({"query": {"type": "string", "minLength": 1}}, ["query"])},
    {"name": "get_document",
     "description": "One document in full: status and error, every extracted field with its confidence and source "
                    "line, line items, self-checks, and its latest review (decision, risk, confidence, every flag "
                    "with the agent that raised it, the matter split, approvers, AP corrections).",
     "input_schema": _obj({"document_id": {"type": "integer"}}, ["document_id"])},
    {"name": "get_agent_trace",
     "description": "The audit trail of one document: every agent that ran on it, in order, with run id, status, "
                    "model, times, error, and what it produced. Use it to explain how a decision was reached or "
                    "where processing failed.",
     "input_schema": _obj({"document_id": {"type": "integer"}}, ["document_id"])},
    {"name": "describe_agents",
     "description": "The agents in the system and how they connect: what each one does, the rules and thresholds it "
                    "uses right now, how many times it has run (OK / ERROR), when it last ran, and the flags it has "
                    "raised on current reviews.",
     "input_schema": _obj({}, [])},
    {"name": "lookup_vendor",
     "description": "Look up a vendor in the vendor master by name: closest matches with their score, country, "
                    "default currency, bank accounts on file (IBAN masked) and paid-invoice history.",
     "input_schema": _obj({"name": {"type": "string", "minLength": 1}}, ["name"])},
    {"name": "propose_action",
     "description": "Propose an action for the person to confirm in the console. Nothing runs until they click "
                    "Confirm. 'send_to_cori' runs the review agents on EXTRACTED or REVIEWED documents (a re-run "
                    "adds a new review). 'retry_document' processes FAILED documents again from the saved file. "
                    "Only propose when the person asks for it or agrees to it.",
     "input_schema": _obj({
         "action": {"type": "string", "enum": list(ACTIONS)},
         "document_ids": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 50},
         "reason": {"type": "string", "description": "One sentence shown to the person next to the button"},
     }, ["action", "document_ids", "reason"])},
]
TOOL_NAMES = {t["name"] for t in TOOLS}


# --- input validation (eager input streaming means the server does not validate) ----------------------------
_JSON_TYPES = {"string": str, "integer": int, "array": list, "object": dict, "null": type(None)}


def _check(value: Any, schema: dict, path: str) -> None:
    types = schema.get("type")
    types = types if isinstance(types, list) else [types]
    if not any(isinstance(value, _JSON_TYPES[t]) and not (t == "integer" and isinstance(value, bool)) for t in types):
        raise ToolInputError(f"{path} must be {' or '.join(types)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolInputError(f"{path} must be one of {schema['enum']}")
    if isinstance(value, str) and len(value.strip()) < schema.get("minLength", 0):
        raise ToolInputError(f"{path} is empty")
    if isinstance(value, int) and not isinstance(value, bool):
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            raise ToolInputError(f"{path} is out of range")
    if isinstance(value, list):
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)):
            raise ToolInputError(f"{path} has the wrong number of items")
        for i, item in enumerate(value):
            _check(item, schema["items"], f"{path}[{i}]")


def validate(name: str, args: Any) -> dict:
    schema = next(t["input_schema"] for t in TOOLS if t["name"] == name)
    if not isinstance(args, dict):
        raise ToolInputError("input must be an object")
    extra = set(args) - set(schema["properties"])
    if extra:
        raise ToolInputError(f"unknown input: {', '.join(sorted(extra))}")
    missing = [k for k in schema["required"] if k not in args]
    if missing:
        raise ToolInputError(f"missing input: {', '.join(missing)}")
    for key, value in args.items():
        _check(value, schema["properties"][key], key)
    return args


# --- helpers ---------------------------------------------------------------------------------------------------
def _field(record: dict | None, name: str):
    return ((record or {}).get(name) or {}).get("value")


def _shown_field(name: str, f: dict) -> dict:
    value = f.get("value")
    if name == "iban" and value:
        value = mask_iban(value)
    return {"value": value, "confidence": f.get("confidence"), "source_line": f.get("source_line")}


def _review_brief(r: dict | None) -> dict | None:
    if not r:
        return None
    return {"review_id": r["id"], "decision": r["decision"], "risk_score": r["risk_score"],
            "confidence": r["confidence"], "run_at": r["run_at"]}


def _doc_row(d: dict, latest: dict[int, dict]) -> dict:
    rec = d.get("extracted_json")
    return {"document_id": d["id"], "filename": d["filename"], "status": d["status"], "uploaded_at": d["uploaded_at"],
            "vendor_name": _field(rec, "vendor_name"), "invoice_number": _field(rec, "invoice_number"),
            "currency": _field(rec, "currency"), "total": _field(rec, "total"), "error": d["error"],
            "latest_review": _review_brief(latest.get(d["id"]))}


def _latest_reviews() -> dict[int, dict]:
    return {r["document_id"]: r for r in store.list_reviews()}


# --- tools ------------------------------------------------------------------------------------------------------
def get_status(settings: Settings) -> dict:
    status = overview.system_status(settings)
    status["flags_on_current_reviews"] = store.latest_flag_counts()
    return status


def list_documents(status: str | None = None, decision: str | None = None, limit: int = 25) -> dict:
    latest = _latest_reviews()
    rows = []
    for d in store.documents_with_extraction():
        if status and d["status"] != status:
            continue
        if decision and (latest.get(d["id"]) or {}).get("decision") != decision:
            continue
        rows.append(_doc_row(d, latest))
    return {"total_matching": len(rows), "documents": rows[:limit]}


def find_documents(query: str) -> dict:
    q = query.strip().lower()
    q_number = store.normalize_invoice_number(query)
    latest = _latest_reviews()
    vendor_names = {}
    out = []
    for d in store.documents_with_extraction():
        rec = d.get("extracted_json")
        review = latest.get(d["id"])
        if review and review.get("vendor_id") and review["vendor_id"] not in vendor_names:
            vendor_names[review["vendor_id"]] = (store.get_vendor(review["vendor_id"]) or {}).get("name")
        matched_vendor = vendor_names.get((review or {}).get("vendor_id"))
        haystack = [d["filename"], _field(rec, "vendor_name"), matched_vendor]
        number = store.normalize_invoice_number(_field(rec, "invoice_number"))
        if any(q in (h or "").lower() for h in haystack) or (q_number and number and q_number in number):
            out.append({**_doc_row(d, latest), "matched_vendor": matched_vendor})
    return {"query": query, "documents": out}


def get_document(document_id: int, settings: Settings) -> dict:
    doc = store.get_document(document_id)
    if doc is None:
        return {"error": f"There is no document {document_id}."}
    rec = doc.get("extracted_json") or {}
    parse = doc.get("parse_json") or {}
    out = {"document_id": doc["id"], "filename": doc["filename"], "firm_id": doc["firm_id"], "status": doc["status"],
           "uploaded_at": doc["uploaded_at"], "error": doc["error"], "ocr_used": doc["ocr_used"],
           "mean_parse_confidence": doc["mean_confidence"], "parse_engine": parse.get("engine"),
           "pages": len(parse.get("pages", [])),
           "fields": {n: _shown_field(n, rec[n]) for n in FIELDS if n in rec},
           "line_items": rec.get("line_items", []), "self_checks": rec.get("self_checks"),
           "extracted_by": {k: (rec.get("extraction") or {}).get(k) for k in ("provider", "model", "prompt_version")}
           if rec else None,
           "reviews_so_far": sum(1 for r in store.agent_runs(document_id)
                                 if r["agent"] == "save" and r["status"] == "OK")}
    review = store.latest_review(document_id)
    if review is None:
        out["latest_review"] = None
        return out
    matters = {m["id"]: m for m in store.list_matters(doc["firm_id"])}
    vendor = store.get_vendor(review["vendor_id"]) if review.get("vendor_id") else None
    out["latest_review"] = {
        **_review_brief(review), "matched_vendor": vendor["name"] if vendor else None,
        "reasons": review["reasons_json"], "approvers": review["approvers_json"],
        "flags": [{k: f[k] for k in ("agent", "code", "severity", "message")} for f in review["flags"]],
        "split": [{"matter_number": matters.get(s["matter_id"], {}).get("matter_number"),
                   "matter": matters.get(s["matter_id"], {}).get("description"),
                   "client": matters.get(s["matter_id"], {}).get("client_name"),
                   "attorney": matters.get(s["matter_id"], {}).get("attorney_name"),
                   "share": s["share"], "amount": s["amount"], "currency": s["currency"],
                   "matter_currency": s["matter_currency"], "fx_required": s["fx_required"]}
                  for s in review["splits"]],
        "ap_corrections": [{k: f[k] for k in ("field", "cori_value", "ap_value", "created_at")}
                           for f in review["feedback"]],
    }
    return out


def _trace_output(agent: str, output: Any) -> Any:
    """What an agent produced, without the bulky or sensitive parts."""
    if not isinstance(output, dict):
        return output
    if agent == "extraction":
        meta = output.get("extraction") or {}
        return {"provider": meta.get("provider"), "model": meta.get("model"), "duration_ms": meta.get("duration_ms"),
                "usage": meta.get("usage"), "fields_found": [n for n in FIELDS if _field(output, n) is not None],
                "fields_missing": [n for n in FIELDS if _field(output, n) is None],
                "self_checks": output.get("self_checks")}
    if agent == "parser":
        pages = output.get("pages") or []
        return {"ocr_used": output.get("ocr_used"), "mean_confidence": output.get("mean_confidence"),
                "pages": [{k: p.get(k) for k in ("page", "needs_ocr", "reasons")} if isinstance(p, dict) else p
                          for p in pages]}
    if agent == "split":
        return {k: output.get(k) for k in ("method", "confidence", "flags", "lines") if k in output}
    return output


def get_agent_trace(document_id: int) -> dict:
    if store.get_document(document_id) is None:
        return {"error": f"There is no document {document_id}."}
    runs = store.agent_runs(document_id)
    return {"document_id": document_id, "steps": [
        {"run_id": r["run_id"], "run_kind": overview.run_kind(r["run_id"]), "agent": r["agent"],
         "status": r["status"], "model": r["model"], "started_at": r["started_at"], "finished_at": r["finished_at"],
         "error": r["error"], "output": _trace_output(r["agent"], r["output_json"])} for r in runs]}


def describe_agents(settings: Settings) -> dict:
    return overview.agent_map(settings)


def lookup_vendor(name: str) -> dict:
    """Search score: the better of the resolver's score and a partial match (so "Achterberg" finds the firm)."""
    q = name.strip().lower()
    candidates = []
    for firm in store.list_firms():
        for v in store.list_vendors(firm["id"]):
            resolver = name_score(name, v["name"])
            partial = fuzz.partial_ratio(q, v["name"].lower()) / 100 if len(q) >= 3 else 0.0
            candidates.append((max(resolver, partial), resolver, v))
    candidates.sort(key=lambda c: c[0], reverse=True)
    out = []
    for score, resolver, v in candidates[:3]:
        if score < 0.5:
            continue
        history = store.vendor_history(v["id"])
        totals = [h["total_amount"] for h in history]
        out.append({
            "vendor_id": v["id"], "name": v["name"], "search_score": round(score, 4),
            "resolver_score": resolver, "country": v["country"],
            "default_currency": v["default_currency"], "status": v["status"],
            "bank_accounts": [{"bank": a["bank_name"], "iban": mask_iban(a["iban"]), "swift": a["swift"]}
                              for a in store.vendor_bank_accounts_for(v["id"])],
            "paid_invoices": len(history), "last_invoice_date": history[0]["invoice_date"] if history else None,
            "median_total": statistics.median(totals) if totals else None,
        })
    return {"query": name, "matches": out,
            "note": "resolver_score is what the resolve_vendor agent would compute for an invoice naming the vendor "
                    "exactly like the query; it counts as the vendor at resolver_threshold or above."}


def check_proposal(action: str, document_ids: list[int]) -> list[str]:
    """Why the action cannot run on these documents (empty when it can)."""
    problems = []
    for d in dict.fromkeys(document_ids):
        doc = store.get_document(d)
        if doc is None:
            problems.append(f"document {d} does not exist")
        elif action == "send_to_cori" and doc["status"] not in (store.EXTRACTED, store.REVIEWED):
            problems.append(f"document {d} is {doc['status']}; only EXTRACTED or REVIEWED documents can be sent")
        elif action == "retry_document" and doc["status"] != store.FAILED:
            problems.append(f"document {d} is {doc['status']}; only FAILED documents can be retried")
    return problems


def read_tool(name: str, args: dict, settings: Settings) -> dict:
    """Run one read-only tool (not propose_action, which needs the conversation)."""
    handlers: dict[str, Callable[[], dict]] = {
        "get_status": lambda: get_status(settings),
        "list_documents": lambda: list_documents(args.get("status"), args.get("decision"), args.get("limit") or 25),
        "find_documents": lambda: find_documents(args["query"]),
        "get_document": lambda: get_document(args["document_id"], settings),
        "get_agent_trace": lambda: get_agent_trace(args["document_id"]),
        "describe_agents": lambda: describe_agents(settings),
        "lookup_vendor": lambda: {**lookup_vendor(args["name"]),
                                  "resolver_threshold": settings.review.vendor_match_threshold},
    }
    return handlers[name]()
