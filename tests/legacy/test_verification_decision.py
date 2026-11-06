"""LLM reviewer merge, prompt, routing and the mock reviewer (no DB, no network)."""
from __future__ import annotations

from cori.legacy.agents.cori import route_verified
from cori.llm.mock import MockProvider
from cori.llm.provider import SchemaValidationError
from cori.models.schemas import CheckResult, DecisionStatus, Reason, Severity
from cori.legacy.verification import reviewer
from cori.legacy.verification.checks import run_checks
from cori.legacy.verification.schemas import Flag, VerificationReport
from tests.legacy.test_verification_checks import bundle, settings


def report(decision="APPROVED", flags=(), **checks) -> VerificationReport:
    status = {k: "pass" for k in ("readiness", "completeness", "pipeline_fidelity", "source_accuracy",
                                  "internal_consistency", "beneficiary_resolution", "duplicates_and_history")}
    status.update(checks)
    return VerificationReport(prep_key="70001", decision=decision, summary="s", checks=status, flags=list(flags))


FLAG = Flag(severity="medium", check="duplicates_and_history", detail="First invoice", code="FIRST_INVOICE_FOR_BENEFICIARY")


def test_both_approve():
    merged = reviewer.merge(report(), report())
    assert merged.decision == "APPROVED" and merged.flags == []


def test_llm_unavailable_means_review():
    merged = reviewer.merge(report(), None, "timeout")
    assert merged.decision == "NEEDS_REVIEW" and merged.flags[0].code == "LLM_REVIEW_UNAVAILABLE"
    assert "timeout" in merged.flags[0].detail


def test_llm_can_only_add_flags():
    llm_flag = Flag(severity="high", check="source_accuracy", detail="Total 1,500.00 reads 1,580.00 on page 2")
    merged = reviewer.merge(report(), report("NEEDS_REVIEW", [llm_flag], source_accuracy="fail"))
    assert merged.decision == "NEEDS_REVIEW" and merged.checks.source_accuracy == "fail"
    assert merged.flags[0].check == "llm_reviewer:source_accuracy"

    # the code's flags survive an LLM approval
    merged = reviewer.merge(report("NEEDS_REVIEW", [FLAG], duplicates_and_history="fail"), report())
    assert merged.decision == "NEEDS_REVIEW" and merged.flags == [FLAG]


def test_llm_review_without_a_reason_still_blocks():
    merged = reviewer.merge(report(), report("NEEDS_REVIEW"))
    assert merged.decision == "NEEDS_REVIEW" and merged.flags[0].code == "LLM_REVIEW_DISAGREED"


def test_same_finding_is_not_reported_twice():
    code = report("NEEDS_REVIEW", [FLAG])
    merged = reviewer.merge(code, report("NEEDS_REVIEW", [FLAG.model_copy(update={"code": None})]))
    assert merged.flags == [FLAG]


def test_account_change_leads_even_after_merge():
    fraud = Flag(severity="high", check="beneficiary_resolution", detail="x", code="BENE_ACCOUNT_CHANGED")
    other = Flag(severity="high", check="readiness", detail="y", code="EXTRACTION_NOT_READY")
    merged = reviewer.merge(report("NEEDS_REVIEW", [other, fraud]), None, "down")
    assert [f.code for f in merged.flags][:2] == ["BENE_ACCOUNT_CHANGED", "EXTRACTION_NOT_READY"]


def test_prompt_has_every_threshold_filled():
    text, prompt = reviewer.system_prompt(settings())
    assert "{{" not in text and prompt.version_id == "cori_verifier.v1"
    assert "50,000 USD" in text and "at least 5 previously approved" in text
    assert "1 minor unit of the invoice currency" in text and "older than 365 days" in text


def test_review_turns_errors_into_no_answer(monkeypatch):
    class Broken(MockProvider):
        def extract_structured(self, *a, **k):
            raise SchemaValidationError("bad json", raw_text="{oops")
    monkeypatch.setattr(reviewer, "get_provider", lambda *a, **k: Broken())
    rep, audit = reviewer.review(bundle(), settings())
    assert rep is None and "bad json" in audit["error"] and audit["raw"] == "{oops"


def test_mock_reviewer_agrees_with_the_code():
    b = bundle()
    rep, raw = MockProvider().extract_structured("system", reviewer.user_message(b), VerificationReport)
    assert rep == run_checks(b, settings()) and rep.decision == "APPROVED" and raw


def test_route_verified():
    decision, reasons = route_verified(report())
    assert decision == DecisionStatus.ADVANCED_TO_APPROVAL and reasons == []

    note = Reason(code="PIPELINE_LINE_ITEM_SUM", source="pipeline", severity=Severity.LOW, message="n", blocking=False)
    guard = CheckResult(name="content_safety", passed=False, code="PROMPT_INJECTION_SUSPECTED",
                        severity=Severity.HIGH, message="hidden text")
    decision, reasons = route_verified(report("NEEDS_REVIEW", [FLAG]), guard, ["page 11 not read"], [note])
    assert decision == DecisionStatus.NEEDS_REVIEW
    assert [r.code for r in reasons] == ["PROMPT_INJECTION_SUSPECTED", "FIRST_INVOICE_FOR_BENEFICIARY",
                                         "DOCUMENT_NOTE", "PIPELINE_LINE_ITEM_SUM"]
    assert reasons[1].source == "verification" and reasons[1].severity == Severity.MEDIUM and reasons[1].blocking
