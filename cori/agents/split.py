"""split: which matters is this invoice billed to, and in what shares?

Tried in order:
1. matter references printed on the line items  -> allocate by line amounts
2. the Your Ref field names an open matter       -> 100% to that matter
3. the vendor's most common historical split      -> confidence = share of past invoices
                                                     that used it; medium flag if below
                                                     ``min_split_confidence``
4. none of the above                              -> medium flag, AP codes the invoice

Each split line carries the matter's currency, whether FX is needed, and the
responsible attorney (who becomes an approver).
"""
from __future__ import annotations

import re
from collections import Counter
from decimal import ROUND_HALF_UP, Decimal

from cori.agents.flags import MEDIUM, flag, money, value
from cori.config import ReviewConfig

AGENT = "split"
SHARE_PLACES = Decimal("0.0001")
MATTER_PATTERN = re.compile(r"\b\d{4}-\d{4}\b")


def _cents(amount: Decimal) -> Decimal:
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def allocate(shares: list[tuple[dict, Decimal]], total: Decimal | None, currency: str | None) -> list[dict]:
    """Split lines for (matter, share) pairs; amounts add up to the total exactly (last line takes the rounding)."""
    out, allocated = [], Decimal(0)
    for i, (matter, share) in enumerate(shares):
        amount = None
        if total is not None:
            amount = total - allocated if i == len(shares) - 1 else _cents(total * share)
            allocated += amount
        out.append({"matter_id": matter["id"], "matter_number": matter["matter_number"],
                    "matter_description": matter.get("description"), "client_name": matter.get("client_name"),
                    "share": share.quantize(SHARE_PLACES), "amount": amount, "currency": currency,
                    "matter_currency": matter["matter_currency"],
                    "fx_required": bool(currency) and currency != matter["matter_currency"],
                    "attorney_id": matter["responsible_attorney_id"], "attorney_name": matter.get("attorney_name"),
                    "attorney_email": matter.get("attorney_email")})
    return out


def from_line_refs(record: dict, by_number: dict[str, dict]) -> tuple[list[tuple[dict, Decimal]] | None, float, list[dict]]:
    items = record.get("line_items") or []
    referenced = [li for li in items if li.get("matter_ref")]
    if not referenced:
        return None, 0.0, []
    flags, per_matter = [], {}
    for li in items:
        ref = (li.get("matter_ref") or "").strip()
        matter = by_number.get(ref)
        if matter is None or li.get("amount") is None:
            where = f"line {li['source_line']}" if li.get("source_line") else f"\"{li['description'][:40]}\""
            what = f"cites matter {ref}, which is not an open matter for this firm" if ref \
                else "has no matter reference while other lines do"
            flags.append(flag(AGENT, "LINE_MATTER_UNKNOWN", MEDIUM,
                              f"Invoice {where} {what}. Code that line to the right matter.", matter_ref=ref or None))
            continue
        per_matter[matter["id"]] = per_matter.get(matter["id"], (matter, Decimal(0)))
        per_matter[matter["id"]] = (matter, per_matter[matter["id"]][1] + Decimal(li["amount"]))
    if flags or not per_matter:
        return None, 0.0, flags
    base = sum(amount for _, amount in per_matter.values())
    if base <= 0:
        return None, 0.0, flags
    shares = [(m, amount / base) for m, amount in per_matter.values()]
    confidence = min(li["confidence"] for li in referenced)
    return shares, confidence, []


def from_your_ref(record: dict, by_number: dict[str, dict]) -> tuple[list[tuple[dict, Decimal]] | None, float]:
    ref = value(record, "your_ref") or ""
    for candidate in MATTER_PATTERN.findall(ref):
        if candidate in by_number:
            return [(by_number[candidate], Decimal(1))], (record.get("your_ref") or {}).get("confidence", 0.0)
    return None, 0.0


def signature(invoice: dict) -> tuple:
    """(matter_id, share) pairs of a paid invoice, rounded so 60.00/40.00 and 59.99/40.01 compare equal."""
    total = invoice["total_amount"] or sum((ln["amount"] for ln in invoice["lines"]), Decimal(0))
    if not total:
        return ()
    shares: dict[int, Decimal] = {}
    for ln in invoice["lines"]:
        shares[ln["matter_id"]] = shares.get(ln["matter_id"], Decimal(0)) + ln["amount"]
    return tuple(sorted((mid, (amt / total).quantize(Decimal("0.01"))) for mid, amt in shares.items()))


def from_history(history: list[dict], by_id: dict[int, dict]) -> tuple[list[tuple[dict, Decimal]] | None, float, int]:
    sigs = [s for s in (signature(h) for h in history) if s]
    if not sigs:
        return None, 0.0, 0
    (sig, count), = Counter(sigs).most_common(1)
    if any(mid not in by_id for mid, _ in sig):
        return None, 0.0, len(sigs)
    shares = sorted(((by_id[mid], share) for mid, share in sig), key=lambda p: -p[1])
    return shares, round(count / len(sigs), 4), len(sigs)


def describe(shares: list[tuple[dict, Decimal]]) -> str:
    return " / ".join(f"{share:.0%} {m['matter_number']}" for m, share in shares)


def run_split(record: dict, vendor: dict | None, history: list[dict], matters: list[dict],
              cfg: ReviewConfig) -> dict:
    """``{"lines", "method", "confidence", "flags"}``."""
    open_matters = [m for m in matters if m.get("status", "OPEN") == "OPEN"]
    by_number = {m["matter_number"]: m for m in open_matters}
    by_id = {m["id"]: m for m in open_matters}
    total, ccy = money(record, "total"), value(record, "currency")

    shares, confidence, flags = from_line_refs(record, by_number)
    if shares:
        return {"lines": allocate(shares, total, ccy), "method": "line_matter_refs",
                "confidence": round(confidence, 4), "flags": flags}

    ref_shares, ref_conf = from_your_ref(record, by_number)
    if ref_shares:
        return {"lines": allocate(ref_shares, total, ccy), "method": "your_ref", "confidence": round(ref_conf, 4),
                "flags": flags}

    if vendor is not None:
        hist_shares, hist_conf, n = from_history(history, by_id)
        if hist_shares:
            if hist_conf < cfg.min_split_confidence:
                flags.append(flag(AGENT, "SPLIT_PATTERN_WEAK", MEDIUM,
                                  f"No matter is printed on the invoice, so Cori used {vendor['name']}'s most common "
                                  f"split ({describe(hist_shares)}), but only {hist_conf:.0%} of its {n} past "
                                  f"invoices were split that way. Confirm the matters with the responsible attorney.",
                                  split_confidence=hist_conf))
            return {"lines": allocate(hist_shares, total, ccy), "method": "history", "confidence": hist_conf,
                    "flags": flags}

    flags.append(flag(AGENT, "NO_MATTER", MEDIUM,
                      "Cori could not tell which matter this invoice belongs to: no matter number is printed on the "
                      "lines or in Your Ref, and there is no billing history for this vendor. Code the invoice to "
                      "the right matter."))
    return {"lines": [], "method": "none", "confidence": 0.0, "flags": flags}
