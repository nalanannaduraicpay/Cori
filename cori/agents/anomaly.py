"""anomaly: does the invoice look like the vendor's normal invoices?

Rules (thresholds in ``config.review``):
* vendor not in the vendor master                        -> high
* IBAN not on file for the vendor                         -> high (IBANs masked)
* SWIFT/BIC differs from the one on file                  -> medium
* invoice number already paid, or already sent to Cori    -> high
* same amount billed within duplicate_amount_window_days  -> medium
* total above amount_spike_multiple x the vendor's median  -> medium
* the invoice text announces new bank details              -> medium
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from statistics import median

from cori.agents.flags import HIGH, MEDIUM, flag, money, value
from cori.config import ReviewConfig
from cori.consensus.normalize import normalize_swift
from cori.currency.parsing import format_amount
from cori.db.store import normalize_invoice_number
from cori.rules.banking import compact, mask_iban

AGENT = "anomaly"


def new_vendor(record: dict, match: dict) -> list[dict]:
    name = value(record, "vendor_name") or "(no vendor name)"
    closest = f" The closest vendor on file is {match['closest']} ({match['score']:.0%} similar)." \
        if match.get("closest") and match.get("score") else ""
    return [flag(AGENT, "NEW_VENDOR", HIGH,
                 f"{name} is not in the vendor master.{closest} Set the vendor up and confirm its bank details "
                 f"by phone to a contact you already know before this invoice is paid.")]


def bank_details(record: dict, vendor: dict, accounts: list[dict]) -> list[dict]:
    iban = compact(value(record, "iban"))
    swift = normalize_swift(value(record, "swift"))
    out = []
    on_file = [a for a in accounts if a.get("iban")]
    matching = [a for a in on_file if compact(a["iban"]) == iban]
    if iban and not matching:
        listed = ", ".join(f"{mask_iban(a['iban'])} at {a['bank_name']}" for a in on_file) or "none"
        out.append(flag(AGENT, "IBAN_NOT_ON_FILE", HIGH,
                        f"The invoice asks for payment to IBAN {mask_iban(iban)}, which is not on file for "
                        f"{vendor['name']} (on file: {listed}). This is a common payment-fraud pattern: call the "
                        f"vendor on a number you already have to confirm the change before paying.",
                        invoice_iban=mask_iban(iban)))
    known_swifts = {normalize_swift(a["swift"]) for a in (matching or on_file) if a.get("swift")}
    if swift and known_swifts and swift not in known_swifts:
        out.append(flag(AGENT, "SWIFT_CHANGED", MEDIUM,
                        f"The SWIFT/BIC on the invoice ({swift}) differs from the one on file for {vendor['name']} "
                        f"({', '.join(sorted(known_swifts))}). Confirm the bank with the vendor before paying."))
    return out


def duplicate_number(record: dict, vendor: dict, history: list[dict], reviewed: list[dict]) -> list[dict]:
    number = value(record, "invoice_number")
    key = normalize_invoice_number(number)
    if not key:
        return []
    out = []
    paid = [h for h in history if normalize_invoice_number(h["invoice_number"]) == key]
    if paid:
        h = paid[0]
        out.append(flag(AGENT, "DUPLICATE_INVOICE_NUMBER", HIGH,
                        f"Invoice number {number} from {vendor['name']} was already paid: invoice dated "
                        f"{h['invoice_date']:%d %b %Y} for {format_amount(h['total_amount'], h['currency'])}. Do not "
                        f"pay unless the vendor confirms in writing that this is a different invoice.",
                        history_invoice_id=h["id"]))
    seen = [r for r in reviewed if normalize_invoice_number(r["invoice_number"]) == key]
    if seen:
        r = seen[0]
        out.append(flag(AGENT, "ALREADY_SUBMITTED", HIGH,
                        f"Invoice number {number} from {vendor['name']} was already sent to Cori as "
                        f"{r['filename']} (document {r['document_id']}). Check whether this is the same invoice "
                        f"submitted twice before paying.", document_id=r["document_id"]))
    return out


def duplicate_amount(record: dict, vendor: dict, history: list[dict], window_days: int) -> list[dict]:
    total, ccy, raw_date = money(record, "total"), value(record, "currency"), value(record, "invoice_date")
    if total is None or not raw_date:
        return []
    d = date.fromisoformat(raw_date)
    same = [h for h in history if h["currency"] == ccy and h["total_amount"] == total
            and abs((h["invoice_date"] - d).days) <= window_days]
    if not same:
        return []
    h = same[0]
    return [flag(AGENT, "SAME_AMOUNT_RECENTLY", MEDIUM,
                 f"{vendor['name']} billed exactly {format_amount(total, ccy)} on {h['invoice_date']:%d %b %Y} "
                 f"(invoice {h['invoice_number']}), within {window_days} days of this invoice. Check that this "
                 f"is not the same work billed twice.", history_invoice_id=h["id"])]


def amount_spike(record: dict, vendor: dict, history: list[dict], multiple: float) -> list[dict]:
    total, ccy = money(record, "total"), value(record, "currency")
    past = [h["total_amount"] for h in history if h["currency"] == ccy and h["total_amount"] is not None]
    if total is None or not past:
        return []
    mid = Decimal(median(past))
    if mid <= 0 or total <= mid * Decimal(str(multiple)):
        return []
    ratio = total / mid
    return [flag(AGENT, "AMOUNT_SPIKE", MEDIUM,
                 f"The total of {format_amount(total, ccy)} is {ratio:.1f} times {vendor['name']}'s median invoice "
                 f"({format_amount(mid, ccy)} over {len(past)} paid invoices). Ask the responsible attorney to "
                 f"confirm the work was expected before paying.", ratio=round(float(ratio), 2), median=mid)]


def bank_change_notice(lines: list[dict], patterns: list[str]) -> list[dict]:
    regexes = [re.compile(p, re.IGNORECASE) for p in patterns]
    for ln in lines:
        if any(rx.search(ln["text"]) for rx in regexes):
            quote = ln["text"] if len(ln["text"]) <= 120 else ln["text"][:117] + "..."
            return [flag(AGENT, "BANK_CHANGE_NOTICE", MEDIUM,
                         f"The invoice announces a change of bank details (line {ln['n']}: \"{quote}\"). Treat "
                         f"this as a possible payment-fraud attempt and confirm the new details by phone to a "
                         f"contact you already know.", source_line=ln["n"])]
    return []


def run_anomaly(record: dict, match: dict, accounts: list[dict], history: list[dict], reviewed: list[dict],
                lines: list[dict], cfg: ReviewConfig) -> list[dict]:
    vendor = match.get("vendor")
    flags = bank_change_notice(lines, cfg.new_bank_details_patterns)
    if vendor is None:
        return new_vendor(record, match) + flags
    return (bank_details(record, vendor, accounts) + duplicate_number(record, vendor, history, reviewed)
            + duplicate_amount(record, vendor, history, cfg.duplicate_amount_window_days)
            + amount_spike(record, vendor, history, cfg.amount_spike_multiple) + flags)
