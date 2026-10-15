"""Field normalization before comparison (plain Python, no LLM)."""
from __future__ import annotations

import re
import string
from datetime import date, timedelta

from cori.currency.parsing import AmountParseError, currency_from_evidence, parse_amount, quantize
from cori.currency.reference import country_to_iso2, minor_units
from cori.models.schemas import ExtractedInvoice, NormalizedInvoice, NormalizedLineItem

LEGAL_SUFFIXES = {
    "llp", "llc", "ltd", "limited", "inc", "incorporated", "corp", "corporation", "co", "company", "plc",
    "gmbh", "mbh", "ag", "kg", "sa", "sas", "sarl", "srl", "spa", "sl", "bv", "nv", "pty", "pte", "kk",
    "sc", "oy", "ab", "as", "aps", "lp", "pc", "pllc", "partg", "partnerschaft",
}
_PUNCT = str.maketrans({ch: " " for ch in string.punctuation if ch not in ".&"})
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
     "november", "december"], start=1)}
MONTHS.update({k[:3]: v for k, v in list(MONTHS.items())})


def normalize_vendor_name(name: str | None) -> str | None:
    """'Dubois Avocats S.A.' -> 'dubois avocats'; 'Harrington & Cole, LLP' -> 'harrington and cole'."""
    if not name:
        return None
    s = name.lower().replace("&", " and ")
    s = s.replace(".", "")  # S.A. -> sa, K.K. -> kk
    s = s.translate(_PUNCT)
    tokens = [t for t in s.split() if t]
    while tokens and tokens[-1] in LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens) or None


# Countries that write numeric dates month-first (03/09/2026 = March 9).
MONTH_FIRST_COUNTRIES = {"US", "PH", "FM", "MH", "PW"}
# Japanese era name -> Gregorian year of era year 1 minus 1 (令和7年 = 2025)
JP_ERAS = {"令和": 2018, "平成": 1988, "昭和": 1925}


def _month(name: str) -> int | None:
    n = name.lower().rstrip(".")
    return MONTHS.get(n) or (MONTHS.get(n[:3]) if len(n) >= 3 else None)


def normalize_date(value: str | None, country: str | None = None) -> date | None:
    """Parse the date formats seen on invoices. ``country`` (ISO alpha-2 of the
    vendor) only breaks ties for ambiguous slash dates such as 03/09/2026."""
    if not value:
        return None
    s = re.sub(r"\s+", " ", value.strip())
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", s, flags=re.IGNORECASE)  # 18th -> 18
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", s)
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = re.fullmatch(r"(\d{4}) ?年 ?(\d{1,2}) ?月 ?(\d{1,2}) ?日?", s)  # 2025年11月18日
    if m:
        return date(int(m[1]), int(m[2]), int(m[3]))
    m = re.fullmatch(r"(令和|平成|昭和) ?(\d{1,2}|元) ?年 ?(\d{1,2}) ?月 ?(\d{1,2}) ?日?", s)  # 令和7年11月18日
    if m:
        year = 1 if m[2] == "元" else int(m[2])
        return date(JP_ERAS[m[1]] + year, int(m[3]), int(m[4]))
    m = re.fullmatch(r"(\d{1,2})([./-])(\d{1,2})\2(\d{4})", s)
    if m:
        a, sep, b, y = int(m[1]), m[2], int(m[3]), int(m[4])
        if b > 12:
            day, month = b, a
        elif a > 12:
            day, month = a, b
        elif sep == "/" and country in MONTH_FIRST_COUNTRIES:
            day, month = b, a
        else:  # day-first (international default)
            day, month = a, b
        return date(y, month, day)
    m = re.fullmatch(r"([A-Za-z]+\.?)[ -](\d{1,2}),?[ -](\d{4})", s)  # October 10, 2026 / Nov. 18, 2025
    if m and _month(m[1]):
        return date(int(m[3]), _month(m[1]), int(m[2]))
    m = re.fullmatch(r"(\d{1,2})[ -]([A-Za-z]+\.?),?[ -](\d{4})", s)  # 10 October 2026 / 18-Nov-2025
    if m and _month(m[2]):
        return date(int(m[3]), _month(m[2]), int(m[1]))
    raise ValueError(f"unrecognised date: {value!r}")


_TERMS_DAYS = re.compile(r"\bnet\s*(\d{1,3})\b|\b(\d{1,3})\s*(?:calendar\s+|business\s+)?days?\b", re.IGNORECASE)


def derive_due_date(invoice_date: date | None, payment_terms: str | None) -> date | None:
    """'within 90 days' / 'Net 30' -> invoice_date + N days. Business-day or
    end-of-month terms are not derived (left for a human)."""
    if not invoice_date or not payment_terms:
        return None
    if re.search(r"business\s+days?|end\s+of\s+(the\s+)?month|\beom\b", payment_terms, re.IGNORECASE):
        return None
    m = _TERMS_DAYS.search(payment_terms)
    if not m:
        return None
    return invoice_date + timedelta(days=int(m[1] or m[2]))


def normalize_account(value: str | None) -> str | None:
    if not value:
        return None
    return re.sub(r"[\s\-./]", "", value).upper() or None


def normalize_swift(value: str | None) -> str | None:
    if not value:
        return None
    s = re.sub(r"\s", "", value).upper()
    return s[:8] if len(s) == 11 and s.endswith("XXX") else s  # primary office equivalence


def normalize_invoice_number(value: str | None) -> str | None:
    if not value:
        return None
    s = re.sub(r"^(no\.?|nr\.?|#)\s*", "", value.strip(), flags=re.IGNORECASE)
    return re.sub(r"\s+", "", s).upper() or None


def normalize_reference(value: str | None) -> str | None:
    """Client / matter numbers: first token only, e.g. 'C1001 (Northwind)' -> 'C1001'."""
    if not value:
        return None
    token = value.strip().split()[0].strip(",;()")
    return token.upper() or None


def _amount(value, ccy, errors, label):
    try:
        v = parse_amount(value, ccy)
    except AmountParseError as exc:
        errors.append(f"{label}: {exc}")
        return None
    return quantize(v, ccy) if (v is not None and ccy) else v


def normalize_extraction(raw: ExtractedInvoice) -> NormalizedInvoice:
    errors: list[str] = []
    iso, candidates = currency_from_evidence(raw.currency_evidence, raw.currency)
    # quantize by the resolved currency, or by the candidates' shared minor units
    q_ccy = iso
    if not q_ccy and candidates and len({minor_units(c) for c in candidates}) == 1:
        q_ccy = candidates[0]

    country = country_to_iso2(raw.vendor_country)

    def d(v, label):
        try:
            return normalize_date(v, country)
        except ValueError as exc:
            errors.append(f"{label}: {exc}")
            return None

    invoice_date = d(raw.invoice_date, "invoice_date")
    due_date = d(raw.due_date, "due_date")
    due_derived = False
    if due_date is None and not raw.due_date:
        due_date = derive_due_date(invoice_date, raw.payment_terms)
        due_derived = due_date is not None

    matter, matter_source = raw.matter_number, raw.matter_number_source
    if not matter and raw.cover_note and raw.cover_note.matter_number:
        matter, matter_source = raw.cover_note.matter_number, "cover_note"
    elif matter and not matter_source:
        matter_source = "invoice"

    items = []
    for i, li in enumerate(raw.line_items):
        items.append(NormalizedLineItem(
            description=(li.description or "").strip() or None,
            timekeeper=(li.timekeeper or "").strip() or None,
            quantity=_amount(li.quantity, None, errors, f"line {i + 1} quantity"),
            unit_price=_amount(li.unit_price, q_ccy, errors, f"line {i + 1} unit_price"),
            amount=_amount(li.amount, q_ccy, errors, f"line {i + 1} amount"),
        ))
    return NormalizedInvoice(
        vendor_name=(raw.vendor_name or "").strip() or None,
        vendor_name_key=normalize_vendor_name(raw.vendor_name),
        vendor_id=(raw.vendor_id or "").strip().upper() or None,
        vendor_country=country,
        invoice_number=normalize_invoice_number(raw.invoice_number),
        invoice_date=invoice_date,
        due_date=due_date,
        currency=iso,
        currency_candidates=candidates,
        currency_evidence=raw.currency_evidence,
        subtotal=_amount(raw.subtotal, q_ccy, errors, "subtotal"),
        tax_amount=_amount(raw.tax_amount, q_ccy, errors, "tax_amount"),
        total_amount=_amount(raw.total_amount, q_ccy, errors, "total_amount"),
        client_number=normalize_reference(raw.client_number),
        matter_number=normalize_reference(matter),
        bank_name=(raw.bank_name or "").strip() or None,
        bank_account=normalize_account(raw.bank_account),
        swift_bic=normalize_swift(raw.swift_bic),
        line_items=items,
        bill_to_name=_text(raw.bill_to_name),
        vendor_reference=_text(raw.vendor_reference),
        customer_reference=_text(raw.customer_reference),
        payment_terms=_text(raw.payment_terms),
        due_date_derived=due_derived,
        invoice_pages=sorted({p for p in raw.invoice_pages if p > 0}),
        matter_number_source=_text(matter_source) if matter else None,
        cover_note=raw.cover_note,
        parse_errors=errors,
    )


def _text(value: str | None) -> str | None:
    return (value or "").strip() or None
