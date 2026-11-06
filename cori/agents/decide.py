"""decide: turn the agents' flags, the extraction confidence and the split into a routing decision.

* risk score = sum of severity weights, capped (``review.severity_weights``, ``review.risk_cap``)
* confidence = the lowest of the required fields' extraction confidence and the split confidence
* AUTO_APPROVE only with no high or medium flag and confidence >= ``auto_approve_min_confidence``;
  otherwise AP_REVIEW with the reasons ordered high -> medium -> low
* approvers = the responsible attorneys of the split's matters (unique, in split order)

AUTO_APPROVE means the invoice goes straight to the attorney approvers; AP_REVIEW
means an AP clerk looks at it first. Cori never releases a payment itself.
"""
from __future__ import annotations

from cori.agents.flags import HIGH, MEDIUM, by_severity
from cori.config import ReviewConfig

AUTO_APPROVE, AP_REVIEW = "AUTO_APPROVE", "AP_REVIEW"


def risk_score(flags: list[dict], cfg: ReviewConfig) -> int:
    weights = cfg.severity_weights.model_dump()
    return min(cfg.risk_cap, sum(weights.get(f["severity"], 0) for f in flags))


def overall_confidence(record: dict, split: dict, cfg: ReviewConfig) -> float:
    field_conf = [(record.get(name) or {}).get("confidence") or 0.0 for name in cfg.required_fields]
    return round(min(field_conf + [split.get("confidence") or 0.0]), 4)


def approvers(split_lines: list[dict]) -> list[dict]:
    seen, out = set(), []
    for ln in split_lines:
        if ln.get("attorney_id") is None or ln["attorney_id"] in seen:
            continue
        seen.add(ln["attorney_id"])
        out.append({"attorney_id": ln["attorney_id"], "name": ln.get("attorney_name"),
                    "email": ln.get("attorney_email"), "matter_number": ln.get("matter_number")})
    return out


def decide(record: dict, flags: list[dict], split: dict, cfg: ReviewConfig) -> dict:
    ordered = by_severity(flags)
    confidence = overall_confidence(record, split, cfg)
    blocking = [f for f in ordered if f["severity"] in (HIGH, MEDIUM)]
    reasons = [{"severity": f["severity"], "code": f["code"], "agent": f["agent"], "message": f["message"]}
               for f in ordered]
    if not blocking and confidence < cfg.auto_approve_min_confidence:
        reasons.insert(0, {"severity": MEDIUM, "code": "LOW_CONFIDENCE", "agent": "decide",
                           "message": f"Cori's overall confidence is {confidence:.0%}, below the "
                                      f"{cfg.auto_approve_min_confidence:.0%} needed to approve automatically. "
                                      f"Check the fields and the matter split against the PDF."})
    decision = AUTO_APPROVE if not blocking and confidence >= cfg.auto_approve_min_confidence else AP_REVIEW
    return {"decision": decision, "risk_score": risk_score(flags, cfg), "confidence": confidence,
            "reasons": reasons, "approvers": approvers(split.get("lines", []))}
