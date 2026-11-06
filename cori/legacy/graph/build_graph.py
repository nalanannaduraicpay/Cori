"""LangGraph orchestration.

Batch graph (Cori supervisor):
    START -> intake -> [Send(process_invoice) per invoice] -> finalize -> END
    (bounded by ``max_concurrency`` = config max_concurrent_invoices)

Per-invoice subgraph:
    START -> load_document -> extractor_a | extractor_b | extractor_c | pipeline_extraction (parallel)
          -> content_guardrail -> consensus -> validation -> anomaly -> verification -> decide -> END

An invoice sent with InvoicePipeline output runs ``pipeline_extraction`` plus
only the configured cross-check extractor; the other extractors skip
themselves. Any other invoice runs the extractors and skips the pipeline node.

A pipeline invoice with a GEX prep record (``prep_key``) is decided by
``verification`` instead (when enabled): the 7 GEX checks in code plus the
LLM reviewer. ``validation`` and ``anomaly`` skip themselves for it, because
they check Cori's own vendor tables rather than GEX master data.

Every node writes an AGENT_RUNS row (agent, model, prompt version, output)
so any decision can be reconstructed.
"""
from __future__ import annotations

import functools
import logging
from pathlib import Path
from typing import Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from cori.legacy.agents import anomaly as anomaly_agent
from cori.legacy.agents import cori as cori_agent
from cori.legacy.agents import validation as validation_agent
from cori.legacy.agents.extractors import run_extractor
from cori.agents.injection import injection_check
from cori.config import Settings, get_settings
from cori.legacy.consensus.compare import compare
from cori.currency.parsing import format_amount
from cori.legacy.db import mapping as M
from cori.legacy.db import repository as repo
from cori.legacy.graph.state import BatchState, InvoiceState
from cori.models.schemas import DecisionStatus, Reason, Severity
from cori.legacy.pdf import load_document
from cori.legacy.pipeline.adapter import pipeline_extractor_result, pipeline_reasons
from cori.legacy.pipeline.schemas import PipelineInput
from cori.legacy.verification import reviewer as verification_reviewer
from cori.legacy.verification.checks import base_amount, run_checks
from cori.legacy.verification.gather import build_bundle
from cori.legacy.verification.schemas import VerificationReport

log = logging.getLogger(__name__)
DETERMINISTIC = "deterministic-python"


def audited(agent_name: str, model: str | None = DETERMINISTIC, prompt: str | None = None):
    """Log the node's output to AGENT_RUNS and track the batch item step."""
    def deco(fn: Callable[[InvoiceState], dict]):
        @functools.wraps(fn)
        def wrapper(state: InvoiceState) -> dict:
            started = repo.now()
            repo.update_batch_item(state["batch_id"], state["invoice_id"], status="RUNNING", step=agent_name)
            try:
                out = fn(state)
            except Exception as exc:
                repo.log_agent_run(batch_id=state["batch_id"], invoice_id=state["invoice_id"], agent_name=agent_name,
                                   model_name=model, prompt_version=prompt, raw_output={}, started_at=started,
                                   finished_at=repo.now(), status="ERROR", error=f"{type(exc).__name__}: {exc}")
                raise
            meta = out.pop("_audit", {}) if isinstance(out, dict) else {}
            repo.log_agent_run(batch_id=state["batch_id"], invoice_id=state["invoice_id"], agent_name=agent_name,
                               model_name=meta.get("model", model), prompt_version=meta.get("prompt", prompt),
                               raw_output=meta.get("output", out), started_at=started, finished_at=repo.now(),
                               status=meta.get("status", "OK"), error=meta.get("error"))
            return out
        return wrapper
    return deco


def build_invoice_graph(settings: Settings):
    extractors = settings.enabled_extractors()
    pcfg = settings.pipeline
    if pcfg.enabled and pcfg.cross_check_extractor not in extractors:
        raise ValueError(f"pipeline.cross_check_extractor {pcfg.cross_check_extractor!r} is not an enabled "
                         f"extractor (enabled: {', '.join(extractors) or 'none'})")

    def runs(name: str, pipeline: PipelineInput | None) -> bool:
        """Pipeline invoices get one Cori read (the cross-check); others get every extractor."""
        return pipeline is None or name == pcfg.cross_check_extractor

    def verifies(state: InvoiceState) -> bool:
        """Pipeline invoices with a GEX prep record are decided by GEX verification."""
        pipeline = state.get("pipeline")
        return settings.verification.enabled and pipeline is not None and pipeline.prep_key is not None

    @audited("document_loader")
    def load(state: InvoiceState) -> dict:
        inv = repo.get_invoice(state["invoice_id"])
        if not inv or not inv.get("file_path"):
            raise FileNotFoundError(f"invoice {state['invoice_id']} has no file")
        repo.update_invoice_status(state["invoice_id"], M.STATUS_IN_PROGRESS)
        row = repo.get_pipeline_input(state["invoice_id"]) if pcfg.enabled else None
        pipeline = PipelineInput.model_validate(row) if row else None
        active = [c for n, c in extractors.items() if runs(n, pipeline)]
        doc = load_document(inv["file_path"], any(c.method == "vision" for c in active), settings.pdf.render_dpi,
                            settings.pdf.max_pages, ocr=any(c.method == "ocr" for c in active))
        return {"document": doc, "pipeline": pipeline, "extractions": [],
                "_audit": {"output": {"file_path": inv["file_path"], "pages": doc.page_count,
                                      "text_chars": len(doc.text), "text_source": doc.text_source,
                                      "images": len(doc.images), "notes": doc.notes,
                                      "pipeline": pipeline.keys() if pipeline else None}}}

    def make_extractor_node(name: str):
        cfg = extractors[name]

        @audited(name)
        def node(state: InvoiceState) -> dict:
            if not runs(name, state.get("pipeline")):
                return {"extractions": [], "_audit": {"status": "SKIPPED", "output": {
                    "skipped": f"invoice has InvoicePipeline output; {pcfg.cross_check_extractor} is the cross-check"}}}
            res = run_extractor(name, cfg, state["document"])
            return {"extractions": [res],
                    "_audit": {"model": f"{res.provider}:{res.model_name}", "prompt": res.prompt_version,
                               "status": "OK" if res.status == "ok" else "FAILED", "error": res.error,
                               "output": {"status": res.status, "attempts": res.attempts,
                                          "duration_ms": res.duration_ms, "raw_model_output": res.raw_text,
                                          "extracted": res.raw.model_dump(mode="json") if res.raw else None,
                                          "normalized": res.normalized.model_dump(mode="json") if res.normalized else None}}}
        return node

    @audited("pipeline_extraction")
    def pipeline_node(state: InvoiceState) -> dict:
        inp = state.get("pipeline")
        if inp is None:
            return {"extractions": [], "_audit": {"status": "SKIPPED", "output": {"skipped": "no pipeline input"}}}
        res, mapping = pipeline_extractor_result(inp, pcfg)
        return {"extractions": [res],
                "_audit": {"model": f"{res.provider}:{res.model_name}", "prompt": res.prompt_version,
                           "status": "OK" if res.status == "ok" else "FAILED", "error": res.error,
                           "output": {"status": res.status, "pipeline": inp.keys(), "mapping": mapping,
                                      "fields_not_provided": res.fields_not_provided,
                                      "extracted": res.raw.model_dump(mode="json") if res.raw else None,
                                      "normalized": res.normalized.model_dump(mode="json") if res.normalized else None}}}

    @audited("content_guardrail")
    def guardrail(state: InvoiceState) -> dict:
        res = injection_check(state["document"].guardrail_text, [e.raw_text for e in state.get("extractions", [])])
        return {"guardrail": res, "_audit": {"output": res.model_dump(mode="json"),
                                             "status": "OK" if res.passed else "FAILED"}}

    @audited("consensus_engine")
    def consensus(state: InvoiceState) -> dict:
        results = sorted(state.get("extractions", []), key=lambda r: r.name)
        res = compare(results, settings.consensus)
        return {"consensus": res, "_audit": {"output": res.model_dump(mode="json"),
                                             "status": "OK" if res.passed else "FAILED"}}

    @audited("validation_agent")
    def validation(state: InvoiceState) -> dict:
        if verifies(state):
            return {"validation": None, "_audit": {"output": {"skipped": "decided by GEX verification"},
                                                   "status": "SKIPPED"}}
        cons = state.get("consensus")
        if not cons or not cons.agreed:
            return {"validation": None, "_audit": {"output": {"skipped": "no agreed record"}, "status": "SKIPPED"}}
        res = validation_agent.run_validation(state["invoice_id"], cons.agreed, settings)
        return {"validation": res, "_audit": {"output": res.model_dump(mode="json"),
                                              "status": "OK" if res.passed else "FAILED"}}

    @audited("anomaly_agent")
    def anomaly(state: InvoiceState) -> dict:
        if verifies(state):
            return {"anomaly": None, "_audit": {"output": {"skipped": "decided by GEX verification"},
                                                "status": "SKIPPED"}}
        cons, val = state.get("consensus"), state.get("validation")
        if not cons or not cons.agreed or val is None:
            return {"anomaly": None, "_audit": {"output": {"skipped": "no agreed record"}, "status": "SKIPPED"}}
        res = anomaly_agent.run_anomaly(state["invoice_id"], cons.agreed, val, settings)
        return {"anomaly": res, "_audit": {"output": res.model_dump(mode="json")}}

    @audited("verification_agent")
    def verification(state: InvoiceState) -> dict:
        if not verifies(state):
            return {"verification": None, "_audit": {"output": {"skipped": "no GEX prep record"},
                                                     "status": "SKIPPED"}}
        doc, pipeline = state.get("document"), state["pipeline"]
        cross = next((e for e in state.get("extractions", []) if e.name == pcfg.cross_check_extractor), None)
        bundle = build_bundle(pipeline, doc, cross, settings, file_name=Path(doc.path).name if doc else None)
        code = run_checks(bundle, settings)
        rcfg = settings.verification.llm_reviewer
        if rcfg.enabled:
            r_started = repo.now()
            llm, meta = verification_reviewer.review(bundle, settings)
            repo.log_agent_run(batch_id=state["batch_id"], invoice_id=state["invoice_id"], agent_name="llm_reviewer",
                               model_name=meta["model"], prompt_version=meta["prompt"],
                               raw_output={"report": llm.model_dump(mode="json") if llm else None,
                                           "raw_model_output": meta["raw"]},
                               started_at=r_started, finished_at=repo.now(), status="OK" if llm else "FAILED",
                               error=meta["error"])
            merged = verification_reviewer.merge(code, llm, meta["error"])
        else:  # reviewer turned off in config: the code checks decide alone
            llm, merged = None, code
        base = base_amount(bundle)
        context = {"beneficiary": (bundle.beneficiary or {}).get("name"),
                   "prior_invoices": len(bundle.approved_history),
                   "total_base": format_amount(base, settings.base_currency) if base is not None else None,
                   "llm_reviewer": rcfg.enabled}
        resolved = ("resolved_beneficiary_key", "resolved_beneficiary_address_key", "resolved_beneficiary_account_key")
        return {"verification": merged, "verification_context": context,
                "_audit": {"status": "OK" if merged.decision == "APPROVED" else "FAILED",
                           "output": {"code": code.model_dump(mode="json"),
                                      "llm": llm.model_dump(mode="json") if llm else None,
                                      "merged": merged.model_dump(mode="json"),
                                      "gex": {"prep_found": bundle.invoice_batch_prep is not None,
                                              "buffer_rows": len(bundle.infrrd_field_buffer),
                                              "extractions": len(bundle.ai_field_buffer),
                                              "resolved": {k: getattr(bundle, k) for k in resolved},
                                              "approved_history": len(bundle.approved_history)}}}}

    def decide(state: InvoiceState) -> dict:
        started = repo.now()
        extractions = sorted(state.get("extractions", []), key=lambda r: r.name)
        cons, val, anom = state.get("consensus"), state.get("validation"), state.get("anomaly")
        guard = state.get("guardrail")
        doc = state.get("document")
        pipeline = state.get("pipeline")
        report = state.get("verification")
        if report is not None:
            decision, reasons = cori_agent.route_verified(report, guard, document_notes=doc.notes if doc else None,
                                                          pipeline_notes=pipeline_reasons(pipeline, pcfg))
            rules = "verification-rules.v1"
        else:
            decision, reasons = cori_agent.route(extractions, cons, val, anom, guard,
                                                 document_notes=doc.notes if doc else None,
                                                 pipeline_reasons=pipeline_reasons(pipeline, pcfg))
            rules = "routing-rules.v1"
        repo.log_agent_run(batch_id=state["batch_id"], invoice_id=state["invoice_id"], agent_name="cori_router",
                           model_name=DETERMINISTIC, prompt_version=rules,
                           raw_output={"decision": decision.value,
                                       "reasons": [r.model_dump(mode="json") for r in reasons]},
                           started_at=started, finished_at=repo.now(), status="OK")
        if report is not None:
            facts = cori_agent.verification_summary_facts(decision, reasons, report, cons,
                                                          state.get("verification_context") or {})
        else:
            facts = cori_agent.summary_facts(decision, reasons, cons, val, anom)
        s_started = repo.now()
        summary, model, prompt = cori_agent.summarize(facts, settings.summary.use_llm)
        repo.log_agent_run(batch_id=state["batch_id"], invoice_id=state["invoice_id"], agent_name="cori_summary",
                           model_name=model, prompt_version=prompt, raw_output={"facts": facts, "summary": summary},
                           started_at=s_started, finished_at=repo.now(), status="OK")
        if report is not None:
            report = report.model_copy(update={"summary": summary})
        persist_decision(state["batch_id"], state["invoice_id"], decision, reasons, summary, extractions, cons, val,
                         anom, guard, pipeline, report)
        return {"decision": decision, "reasons": reasons, "summary": summary, "verification": report}

    g = StateGraph(InvoiceState)
    g.add_node("load_document", load)
    for name in extractors:
        g.add_node(name, make_extractor_node(name))
    sources = list(extractors)
    if pcfg.enabled:
        g.add_node("pipeline_extraction", pipeline_node)
        sources.append("pipeline_extraction")
    g.add_node("content_guardrail", guardrail)
    g.add_node("consensus", consensus)
    g.add_node("validation", validation)
    g.add_node("anomaly", anomaly)
    g.add_node("verification", verification)
    g.add_node("decide", decide)
    g.add_edge(START, "load_document")
    for name in sources:
        g.add_edge("load_document", name)
    g.add_edge(sources, "content_guardrail")  # join: wait for every extractor and the pipeline node
    g.add_edge("content_guardrail", "consensus")
    g.add_edge("consensus", "validation")
    g.add_edge("validation", "anomaly")
    g.add_edge("anomaly", "verification")
    g.add_edge("verification", "decide")
    g.add_edge("decide", END)
    return g.compile()


def _document_context(agreed) -> dict | None:
    """Supporting context from the agreed record (bill-to, references, cover note)."""
    if agreed is None:
        return None
    return agreed.model_dump(mode="json", include={
        "bill_to_name", "vendor_reference", "customer_reference", "payment_terms", "due_date_derived",
        "invoice_pages", "matter_number_source", "cover_note"})


def persist_decision(batch_id, invoice_id, decision, reasons, summary, extractions, cons, val, anom, guard=None,
                     pipeline: PipelineInput | None = None, verification: VerificationReport | None = None):
    flags = ([guard.model_dump(mode="json")] if guard and not guard.passed else []) + \
            ([c.model_dump(mode="json") for c in val.checks if not c.passed] if val else []) + \
            ([f.model_dump(mode="json") for f in anom.flags] if anom else []) + \
            ([f.model_dump(mode="json") for f in verification.flags] if verification else [])
    detail = {
        "guardrail": guard.model_dump(mode="json") if guard else None,
        "document": _document_context(cons.agreed if cons else None),
        "extractions": [{"name": e.name, "method": e.method, "provider": e.provider, "model": e.model_name,
                         "prompt_version": e.prompt_version, "status": e.status, "error": e.error,
                         "fields_not_provided": e.fields_not_provided,
                         "normalized": e.normalized.model_dump(mode="json") if e.normalized else None}
                        for e in extractions],
        "pipeline": {**pipeline.keys(), "validation_status": pipeline.validation_status,
                     "checks": [c.model_dump(mode="json") for c in pipeline.checks]} if pipeline else None,
        "validation": val.model_dump(mode="json") if val else None,
        "anomaly": anom.model_dump(mode="json") if anom else None,
        "verification": verification.model_dump(mode="json") if verification else None,
    }
    repo.insert_decision(invoice_id=invoice_id, batch_id=batch_id, decision=decision.value, summary=summary,
                         reasons=[r.model_dump(mode="json") for r in reasons],
                         consensus=cons.model_dump(mode="json") if cons else None, flags=flags, detail=detail,
                         fx_rate_used=val.fx.rate if val and val.fx else None,
                         fx_rate_date=val.fx.rate_date if val and val.fx else None)
    agreed = cons.agreed if cons else None
    if agreed is not None:  # lets later duplicate checks see this submission
        repo.upsert_invoice_extract(
            invoice_id=invoice_id, batch_id=batch_id, vendor_id=(val.vendor or {}).get("vendor_id") if val else None,
            matter_id=(val.matter or {}).get("matter_id") if val else None, invoice_number=agreed.invoice_number,
            invoice_date=agreed.invoice_date, currency=val.currency.currency if val and val.currency else None,
            total=agreed.total_amount, total_usd=val.total_base if val else None, decision=decision.value)
    repo.update_invoice_status(invoice_id, M.STATUS_ADVANCED if decision == DecisionStatus.ADVANCED_TO_APPROVAL
                               else M.STATUS_NEEDS_REVIEW)
    repo.update_batch_item(batch_id, invoice_id, status="DONE", step="decided")


def build_batch_graph(settings: Settings | None = None):
    settings = settings or get_settings()
    invoice_graph = build_invoice_graph(settings)

    def intake(state: BatchState) -> dict:
        repo.set_batch_status(state["batch_id"], "RUNNING")
        repo.log_agent_run(batch_id=state["batch_id"], invoice_id=None, agent_name="cori_supervisor",
                           model_name=DETERMINISTIC, prompt_version=None,
                           raw_output={"invoice_ids": state["invoice_ids"],
                                       "extractors": list(settings.enabled_extractors()),
                                       "max_concurrency": settings.max_concurrent_invoices},
                           started_at=repo.now(), finished_at=repo.now(), status="OK")
        return {}

    def fan_out(state: BatchState):
        return [Send("process_invoice", {"batch_id": state["batch_id"], "invoice_id": i})
                for i in state["invoice_ids"]]

    def process_invoice(payload: dict) -> dict:
        batch_id, invoice_id = payload["batch_id"], payload["invoice_id"]
        try:
            out = invoice_graph.invoke({"batch_id": batch_id, "invoice_id": invoice_id, "extractions": []})
            return {"results": [{"invoice_id": invoice_id, "decision": out["decision"].value}]}
        except Exception as exc:
            log.exception("invoice %s failed", invoice_id)
            reason = Reason(code="PROCESSING_ERROR", source="system", severity=Severity.HIGH,
                            message=f"Cori could not finish processing: {type(exc).__name__}: {exc}")
            try:
                row = repo.get_pipeline_input(invoice_id)  # keep the pipeline keys on the error decision too
                persist_decision(batch_id, invoice_id, DecisionStatus.NEEDS_REVIEW, [reason],
                                 f"Needs review: {reason.message}", [], None, None, None,
                                 pipeline=PipelineInput.model_validate(row) if row else None)
            except Exception:
                log.exception("could not persist error decision for %s", invoice_id)
                repo.update_batch_item(batch_id, invoice_id, status="ERROR", step="error")
            return {"results": [{"invoice_id": invoice_id, "decision": DecisionStatus.NEEDS_REVIEW.value,
                                 "error": str(exc)}]}

    def finalize(state: BatchState) -> dict:
        repo.set_batch_status(state["batch_id"], "COMPLETED", finished=True)
        return {}

    g = StateGraph(BatchState)
    g.add_node("intake", intake)
    g.add_node("process_invoice", process_invoice)
    g.add_node("finalize", finalize)
    g.add_edge(START, "intake")
    g.add_conditional_edges("intake", fan_out, ["process_invoice"])
    g.add_edge("process_invoice", "finalize")
    g.add_edge("finalize", END)
    return g.compile()


def run_batch_graph(batch_id: str, invoice_ids: list[int], settings: Settings | None = None) -> list[dict]:
    settings = settings or get_settings()
    graph = build_batch_graph(settings)
    out = graph.invoke({"batch_id": batch_id, "invoice_ids": invoice_ids, "results": []},
                       config={"max_concurrency": settings.max_concurrent_invoices})
    return out.get("results", [])
