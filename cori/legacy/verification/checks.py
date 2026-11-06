"""The 7 verification checks, run in code on a ``VerificationBundle``.

Each step adds field results and flags to a shared ``_Run``. Every step runs
for every invoice, except that a readiness failure stops the run (there is
nothing reliable to check). Any flag means NEEDS_REVIEW; ``decide`` then
applies the approval gates (amount cap, prior invoices).

Pure functions over the bundle: no database, no LLM. The mock LLM reviewer
re-runs this same code on the bundle it is sent.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation

from rapidfuzz import fuzz

from cori.legacy.agents.anomaly import build_baseline, check_total
from cori.agents.injection import scan_for_injection
from cori.legacy.agents.validation import check_arithmetic, check_dates
from cori.config import Settings
from cori.legacy.consensus.compare import compare
from cori.consensus.normalize import normalize_extraction, normalize_swift, normalize_vendor_name
from cori.currency.parsing import format_amount, minor_unit_value
from cori.currency.reference import get_currency
from cori.models.schemas import ExtractorResult, Severity
from cori.legacy.pipeline.adapter import parse_extraction, pipeline_reasons, to_extracted_invoice
from cori.legacy.pipeline.schemas import PipelineExtraction, PipelineInput, loads_exact
from cori.legacy.verification import banking
from cori.legacy.verification.schemas import (
    CHECK_NAMES, Checks, FieldResult, Flag, VerificationBundle, VerificationReport,
)

REQUIRED_FIELDS = ["invoice_number", "invoice_date", "entry_fx_amount", "currency", "beneficiary_name",
                   "beneficiary_address"]
ACCOUNT_FIELDS = ["fx_iban", "fx_account_number"]  # at least one is required
RESOLVER_FIELDS = {"beneficiary_key", "address_key", "entry_fx_account_key", "entry_usd_account_key", "account_key"}
AMOUNT_FIELDS = {"entry_fx_amount", "entry_usd_amount"}
# buffer field -> prep column, as update_field_value writes it. Description is left out:
# GEX rewrites it per client service flags, so it is not expected to match.
BUFFER_TO_PREP = {"invoice_number": "invoice_number", "invoice_date": "invoice_date", "currency": "currency_key",
                  "entry_fx_amount": "entry_fx_amount", "entry_usd_amount": "entry_usd_amount",
                  "beneficiary_key": "beneficiary_key", "address_key": "address_key",
                  "entry_fx_account_key": "entry_fx_account_key", "project_code": "project_code",
                  **{f"custom_data_{i}": f"custom_data_{i}" for i in range(1, 5)}}
_TYPOGRAPHIC = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-",
                              "—": "-", " ": " "})
_SEV = {Severity.HIGH: "high", Severity.MEDIUM: "medium", Severity.LOW: "low", Severity.INFO: "low"}
JSON, PREP, PDF, MASTER = "json_response", "invoice_batch_prep", "source PDF", "master record"


def json_to_buffer(extraction: dict) -> dict[str, str | None]:
    """The buffer rows ``pipeline_field_writer.write_pipeline_results`` writes for a Stage 3
    extraction (field_name -> value; None = no row), with the parameter mapping of
    InvoicePipeline ``Stage4Worker/DocumentRepository.cs`` CallFieldWriter."""
    amounts = extraction.get("amounts") or []
    vendor = next((a for a in amounts if (a or {}).get("role") == "vendor_currency"), None) or {}
    client = next((a for a in amounts if (a or {}).get("role") == "client_equivalent"), None) or {}
    bank = vendor.get("bank_details") or {}

    def text(v):  # NormalizeText on the name and address
        return v.translate(_TYPOGRAPHIC) if isinstance(v, str) else v

    def s(v):
        return None if v is None else str(v)

    desc = extraction.get("description")
    return {
        "beneficiary_name": text(extraction.get("vendor_name")),
        "beneficiary_address": text(extraction.get("vendor_address")),
        "address_postal_code": s(extraction.get("vendor_postal_code")),
        "country_code": s(extraction.get("vendor_country")),
        "invoice_number": s(extraction.get("invoice_number")),
        "invoice_date": s(extraction.get("invoice_date")),
        "description": desc[:500] if isinstance(desc, str) and desc else None,
        "project_code": s(extraction.get("client_reference")),
        "currency": s(vendor.get("currency")),
        "entry_fx_amount": s(vendor.get("amount")),
        "entry_usd_amount": s(client.get("amount")),
        "fx_account_number": s(bank.get("account_number")),
        "fx_swift_code": s(bank.get("bic")),
        "fx_sort_code": s(bank.get("sort_code")),
        "fx_branch_code": s(bank.get("routing_number")),
        "fx_iban": s(bank.get("iban")),
    }


def dual_norm_equal(a: str | None, b: str | None) -> bool:
    """The GEX resolver's account rule: equal letters+digits, or (10+ digits) equal digits."""
    an, bn = re.sub(r"[^A-Z0-9]", "", (a or "").upper()), re.sub(r"[^A-Z0-9]", "", (b or "").upper())
    if not an or not bn:
        return False
    if an == bn:
        return True
    ad, bd = re.sub(r"\D", "", an), re.sub(r"\D", "", bn)
    return len(ad) >= 10 and ad == bd


def _dec(v) -> Decimal | None:
    try:
        return Decimal(str(v).replace(",", "")) if v not in (None, "") else None
    except InvalidOperation:
        return None


def _date(v) -> date | None:
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def mask(v: str | None) -> str:
    a = re.sub(r"\s", "", v or "")
    return f"{a[:4]}...{a[-4:]}" if len(a) > 8 else (a or "n/a")


class _Run:
    def __init__(self, bundle: VerificationBundle, settings: Settings):
        self.b, self.s = bundle, settings
        self.flags: list[Flag] = []
        self.fields: list[FieldResult] = []
        self.failed: set[str] = set()
        self.buffer = {r.field_name.lower(): r for r in bundle.infrrd_field_buffer}
        self.extraction: dict | None = None
        self.pipeline: PipelineExtraction | None = None

    def flag(self, check: str, severity: str, code: str, detail: str) -> None:
        self.flags.append(Flag(severity=severity, check=check, detail=detail, code=code))
        self.failed.add(check)

    def field(self, name: str, value, status: str, against: str, note: str = "") -> None:
        self.fields.append(FieldResult(field_name=name, extracted_value=None if value is None else str(value),
                                       status=status, compared_against=against, note=note))

    def raw(self, name: str) -> str | None:
        r = self.buffer.get(name)
        v = r.raw_value if r else None
        return v.strip() if isinstance(v, str) and v.strip() else None


# ----------------------------------------------------------------------------
# 1. readiness
# ----------------------------------------------------------------------------
def readiness(r: _Run) -> bool:
    c, b = "readiness", r.b
    if b.invoice_batch_prep is None:
        r.flag(c, "high", "PREP_NOT_FOUND", f"invoice_batch_prep {b.prep_key} was not found in GEX.")
    done = [e for e in b.ai_field_buffer if e.status == "Processed"]
    if len(done) != 1:
        ids = ", ".join(str(e.object_key) for e in done) or "none"
        r.flag(c, "high", "EXTRACTION_NOT_READY",
               f"Expected exactly one processed extraction for prep_key {b.prep_key}; found {len(done)} ({ids}).")
    if done:
        try:
            r.extraction = loads_exact(done[-1].json_response)
            r.pipeline = parse_extraction(r.extraction)
        except (ValueError, TypeError) as exc:
            r.extraction = r.pipeline = None
            r.flag(c, "high", "EXTRACTION_JSON_INVALID", f"json_response is not a valid extraction: {exc}"[:500])
    if not b.infrrd_field_buffer:
        r.flag(c, "high", "BUFFER_ROWS_MISSING",
               f"No infrrd_field_buffer rows with reference_id PL-{b.prep_key} for this prep record.")
    return c not in r.failed


# ----------------------------------------------------------------------------
# 2. completeness
# ----------------------------------------------------------------------------
def completeness(r: _Run) -> None:
    c = "completeness"
    for f in REQUIRED_FIELDS:
        if r.raw(f) is None:
            r.field(f, None, "missing", "infrrd_field_buffer", "required field")
            r.flag(c, "high", "REQUIRED_FIELD_MISSING", f"Required field {f} has no value in infrrd_field_buffer.")
    if all(r.raw(f) is None for f in ACCOUNT_FIELDS):
        r.field("fx_iban / fx_account_number", None, "missing", "infrrd_field_buffer", "required field")
        r.flag(c, "high", "REQUIRED_FIELD_MISSING",
               "No beneficiary account details: neither fx_iban nor fx_account_number has a value.")
    optional = {f.lower() for f in r.s.verification.optional_fields} | RESOLVER_FIELDS | set(REQUIRED_FIELDS)
    expected = sorted({(m.get("database_field_name") or "").lower() for m in r.b.expected_fields} - optional - {""})
    for f in expected:
        if r.raw(f) is None:
            r.field(f, None, "missing", "infrrd_field_buffer", "expected by the client's ai_field_mapping")
            r.flag(c, "medium", "EXPECTED_FIELD_MISSING",
                   f"Field {f} is in this client's ai_field_mapping but has no value in infrrd_field_buffer.")


# ----------------------------------------------------------------------------
# 3. pipeline fidelity (json_response -> buffer -> prep)
# ----------------------------------------------------------------------------
def _same(field: str, a: str | None, b: str | None) -> bool:
    if field in AMOUNT_FIELDS:
        return _dec(a) is not None and _dec(a) == _dec(b)
    return (a or "").strip() == (b or "").strip()


def pipeline_fidelity(r: _Run) -> None:
    c = "pipeline_fidelity"
    expected = json_to_buffer(r.extraction or {})
    for label, value in ((r.extraction or {}).get("custom_fields") or {}).items():  # WriteCustomFields
        target = r.b.field_labels.get(label)
        if target and value not in (None, ""):
            expected[target.lower()] = str(value)
    for f, want in expected.items():
        row = r.buffer.get(f)
        if want is None:
            if row is not None and row.raw_value not in (None, ""):
                r.field(f, row.raw_value, "mismatch", JSON, "value in buffer but not in json_response")
                r.flag(c, "high", "PIPELINE_FIELD_MISMATCH",
                       f"{f}: infrrd_field_buffer has '{row.raw_value}' but json_response has no value for it.")
            continue
        if row is None:
            if f not in REQUIRED_FIELDS:  # required ones are already reported by completeness
                r.field(f, None, "missing", JSON, f"json_response has '{want}'")
                r.flag(c, "high", "PIPELINE_FIELD_LOST",
                       f"{f}: json_response has '{want}' but no infrrd_field_buffer row was written.")
            continue
        if not _same(f, want, row.raw_value):
            r.field(f, row.raw_value, "mismatch", JSON, f"json_response has '{want}'")
            r.flag(c, "high", "PIPELINE_FIELD_MISMATCH",
                   f"{f}: infrrd_field_buffer raw_value '{row.raw_value}' differs from json_response '{want}'.")
        elif row.field_value is not None and not _same(f, row.raw_value, row.field_value):
            r.field(f, row.raw_value, "mismatch", JSON, f"field_value is '{row.field_value}'")
            r.flag(c, "high", "PIPELINE_FIELD_MISMATCH",
                   f"{f}: infrrd_field_buffer field_value '{row.field_value}' differs from raw_value '{row.raw_value}'.")
        else:
            r.field(f, row.raw_value, "verified", JSON)
    known = set(expected) | RESOLVER_FIELDS
    for f, row in r.buffer.items():
        if f not in known and row.raw_value not in (None, ""):
            r.field(f, row.raw_value, "unverified", JSON, "not produced from json_response by the field writer")
            r.flag(c, "medium", "PIPELINE_FIELD_UNEXPLAINED",
                   f"{f}: infrrd_field_buffer has '{row.raw_value}', which does not come from json_response.")
    _prep_fidelity(r)


def _prep_value(r: _Run, column: str):
    prep = r.b.invoice_batch_prep or {}
    if column == "currency_key":
        return r.b.prep_currency_code if prep.get("currency_key") is not None else None
    return prep.get(column)


def _prep_matches(field: str, buffer_value: str, prep_value) -> bool:
    if field == "invoice_date":
        return _date(buffer_value) is not None and _date(buffer_value) == _date(prep_value)
    if field in AMOUNT_FIELDS:
        return _dec(buffer_value) is not None and _dec(buffer_value) == _dec(prep_value)
    if field == "currency":
        return buffer_value.strip().upper() == str(prep_value).strip().upper()
    if field in RESOLVER_FIELDS:
        return str(buffer_value).strip() == str(prep_value).strip()
    return buffer_value.strip() == str(prep_value).strip()


def _prep_fidelity(r: _Run) -> None:
    c = "pipeline_fidelity"
    pairs = [(f, col, r.raw(f)) for f, col in BUFFER_TO_PREP.items() if r.raw(f) is not None]
    if not pairs:
        return
    if all(_prep_value(r, col) is None for _, col, _v in pairs):
        for f, _col, v in pairs:
            r.field(f, v, "unverified", PREP, "prep record not written yet")
        r.flag(c, "medium", "PREP_NOT_WRITTEN",
               f"invoice_batch_prep {r.b.prep_key} has none of the extracted values yet "
               f"(update_field_value has not run), so the write-back cannot be verified.")
        return
    for f, col, v in pairs:
        pv = _prep_value(r, col)
        if pv is None:
            r.field(f, v, "unverified", PREP, f"{col.upper()} is empty")
            r.flag(c, "medium", "PREP_FIELD_UNVERIFIED",
                   f"{f}: buffer has '{v}' but invoice_batch_prep.{col.upper()} is empty (GEX may skip it, "
                   f"e.g. inactive account or address); not verified.")
        elif not _prep_matches(f, v, pv):
            r.field(f, v, "mismatch", PREP, f"{col.upper()} is '{pv}'")
            r.flag(c, "high", "PREP_FIELD_MISMATCH",
                   f"{f}: infrrd_field_buffer '{v}' differs from invoice_batch_prep.{col.upper()} '{pv}'.")
        else:
            r.field(f, v, "verified", PREP)


# ----------------------------------------------------------------------------
# 4. source accuracy (Cori's own read of the PDF) + content safety
# ----------------------------------------------------------------------------
def pipeline_result(r: _Run) -> ExtractorResult | None:
    if r.pipeline is None:
        return None
    raw, not_provided, _ = to_extracted_invoice(r.pipeline, r.s.pipeline)
    return ExtractorResult(name="pipeline", method="pipeline", provider="invoice_pipeline", model_name="stage3",
                           prompt_version="stage3", status="ok", raw=raw, normalized=normalize_extraction(raw),
                           fields_not_provided=not_provided)


def source_accuracy(r: _Run) -> str:
    c, doc = "source_accuracy", r.b.source_document
    hits = scan_for_injection("\n".join([doc.text, *(e.json_response for e in r.b.ai_field_buffer),
                                         *(row.raw_value or "" for row in r.b.infrrd_field_buffer)]))
    if hits:
        r.flag("content_safety", "high", "PROMPT_INJECTION_SUSPECTED",
               f"Invoice content contains {len(hits)} instruction-like passage(s) aimed at AI systems, "
               f"e.g. '{hits[0]}'. Treated as data only; suspicious.")
    if not doc.available:
        r.flag(c, "medium", "SOURCE_NOT_AVAILABLE", "The source PDF was not available, so values could not "
                                                    "be checked against the document.")
        return "not_available"
    if doc.page_count > doc.pages_read:
        r.flag(c, "medium", "SOURCE_PAGES_NOT_READ",
               f"The PDF has {doc.page_count} pages; only the first {doc.pages_read} were read.")
    cross, ours = r.b.cross_read, pipeline_result(r)
    if cross is None or cross.status != "ok" or cross.normalized is None:
        why = cross.error if cross is not None else "no cross-check read"
        r.flag(c, "high", "SOURCE_UNREADABLE", f"Cori's own read of the PDF failed ({why}); the extracted "
                                               f"values could not be checked against the document.")
        return "fail"
    if ours is None:
        return "fail"  # readiness already failed
    cons = compare([ours, cross], r.s.consensus)
    for d in cons.disagreements:
        if d.critical:
            vals = "; ".join(f"{'pipeline' if k == 'pipeline' else 'source PDF (' + k + ')'}={v}"
                             for k, v in d.values.items())
            r.field(d.field, d.values.get("pipeline"), "mismatch", PDF, vals)
            r.flag(c, "high", "SOURCE_MISMATCH", f"{d.field}: extracted value differs from the PDF: {vals}.")
    for note in cons.notes:
        r.flag(c, "high", "SOURCE_INCOMPLETE", note)
    for f in r.s.consensus.critical_fields:
        if cons.field_status.get(f) in ("unanimous", "majority"):
            r.field(f, getattr(cons.agreed, f, None) if cons.agreed else None, "verified", PDF)
    return "fail" if c in r.failed else "pass"


# ----------------------------------------------------------------------------
# 5. internal consistency
# ----------------------------------------------------------------------------
def internal_consistency(r: _Run) -> None:
    c = "internal_consistency"
    ours = pipeline_result(r)
    inv = ours.normalized if ours else None
    if inv is not None:
        cross = r.b.cross_read.normalized if r.b.cross_read and r.b.cross_read.status == "ok" else None
        if cross is not None:  # Stage 3 has no subtotal/tax slot; take them from Cori's read of the PDF
            inv = inv.model_copy(update={"subtotal": inv.subtotal if inv.subtotal is not None else cross.subtotal,
                                         "tax_amount": inv.tax_amount if inv.tax_amount is not None else cross.tax_amount})
        tol_units = r.s.validation.amount_tolerance_minor_units
        lines = [li.amount for li in inv.line_items]
        if inv.subtotal is None and inv.tax_amount is None and lines and inv.total_amount is not None \
                and None not in lines and abs(sum(lines, Decimal(0)) - inv.total_amount) > \
                minor_unit_value(inv.currency) * tol_units:
            # lines differ from the total, and without subtotal / tax nobody can say whether tax explains it
            r.flag(c, "medium", "ARITHMETIC_NOT_VERIFIABLE",
                   f"Line items sum to {format_amount(sum(lines, Decimal(0)), inv.currency)} and the total is "
                   f"{format_amount(inv.total_amount, inv.currency)}; subtotal and tax are not available (the "
                   f"pipeline has no slot for them and Cori's read of the PDF gave none), so this cannot be reconciled.")
        else:
            for chk in check_arithmetic(inv, inv.currency, tol_units):
                if not chk.passed:
                    r.flag(c, _SEV[chk.severity], chk.code, chk.message)
        date_chk = check_dates(inv.invoice_date, r.b.as_of, r.s.validation.max_invoice_age_days)
        if not date_chk.passed:
            r.flag(c, _SEV[date_chk.severity], date_chk.code, date_chk.message)

    ccy = (r.raw("currency") or "").upper()
    if ccy and not get_currency(ccy):
        r.flag(c, "high", "CURRENCY_INVALID", f"currency '{ccy}' is not a valid ISO 4217 code.")
    if r.pipeline is not None and ccy:
        others = sorted({(li.currency or "").strip().upper() for li in r.pipeline.line_items or []} - {"", ccy})
        if others:
            r.flag(c, "high", "CURRENCY_INCONSISTENT",
                   f"Line items are in {', '.join(others)} but the invoice amount is in {ccy}.")

    iban, acct, swift = r.raw("fx_iban"), r.raw("fx_account_number"), r.raw("fx_swift_code")
    if swift and (p := banking.swift_problem(swift)):
        r.flag(c, "high", "SWIFT_INVALID", f"fx_swift_code '{swift}' {p}.")
    if iban and (p := banking.iban_problem(iban)):
        r.flag(c, "high", "IBAN_INVALID", f"fx_iban {mask(iban)} {p}.")
    if acct and (p := banking.account_problem(acct, banking.swift_country(swift))):
        r.flag(c, "medium", "ACCOUNT_FORMAT_INVALID", f"fx_account_number {mask(acct)} {p}.")
    ib = iban if iban and banking.looks_like_iban(iban) else (acct if acct and banking.looks_like_iban(acct) else None)
    sc = banking.swift_country(swift)
    if ib and sc and banking.compact(ib)[:2] != sc:
        r.flag(c, "medium", "SWIFT_IBAN_COUNTRY_MISMATCH",
               f"IBAN country {banking.compact(ib)[:2]} differs from the SWIFT/BIC country {sc} ({swift}).")

    stage4 = PipelineInput(invoice_id=0, doc_id=0, extraction_json="{}", validation_status=r.b.stage4_validation_status,
                           checks=r.b.stage4_checks)
    for reason in pipeline_reasons(stage4, r.s.pipeline):
        if reason.blocking:
            r.flag(c, _SEV[reason.severity], reason.code, f"Pipeline Stage 4: {reason.message}")


# ----------------------------------------------------------------------------
# 6. beneficiary resolution
# ----------------------------------------------------------------------------
def _name_score(raw: str | None, names: list[str]) -> float:
    key = normalize_vendor_name(raw) or ""
    return max((fuzz.token_sort_ratio(key, normalize_vendor_name(n) or "") for n in names if n), default=0.0)


def _address_text(a: dict) -> str:
    return a.get("address_one_line") or " ".join(str(a.get(k) or "") for k in (
        "address_line1", "address_line2", "address_line3", "address_city", "address_state", "address_postal_code"))


def _account_on_file(raw: str, accounts: list[dict]) -> dict | None:
    return next((a for a in accounts if a.get("active") == -1 and
                 (dual_norm_equal(raw, a.get("wire_account_number")) or dual_norm_equal(raw, a.get("std_acct_number")))),
                None)


def beneficiary_resolution(r: _Run) -> None:
    c, b = "beneficiary_resolution", r.b
    threshold = r.s.consensus.fuzzy_threshold
    raw_name, raw_addr = r.raw("beneficiary_name"), r.raw("beneficiary_address")
    raw_postal, raw_swift = r.raw("address_postal_code"), r.raw("fx_swift_code")
    raw_acct = r.raw("fx_iban") or r.raw("fx_account_number")

    # The fraud pattern: a known payee's name with an account that is not theirs. Similar names
    # are common, so it fires only when no like-named beneficiary has this account on file.
    if raw_acct and b.name_matches and not any(_account_on_file(raw_acct, m.get("accounts", []))
                                               for m in b.name_matches):
        m = b.name_matches[0]
        on_file = ", ".join(f"{mask(a.get('wire_account_number'))} ({a.get('bank_name') or 'bank ?'})"
                            for a in m.get("accounts", []) if a.get("active") == -1) or "none"
        r.flag(c, "high", "BENE_ACCOUNT_CHANGED",
               f"beneficiary_name '{raw_name}' matches known beneficiary '{m['name']}' (key {m['object_key']}, "
               f"score {m.get('match_score')}), but the invoice account {mask(raw_acct)} "
               f"(SWIFT {raw_swift or 'n/a'}) is not one of its active accounts on file: {on_file}. "
               f"Possible payment fraud; confirm with the payee through a known contact.")

    bene_key = b.resolved_beneficiary_key
    unknown = bene_key is None or bene_key in b.unresolved_bene_keys
    if unknown:
        r.field("beneficiary_key", bene_key, "missing", MASTER, "resolver found no beneficiary")
        r.flag(c, "high", "BENE_UNRESOLVED", f"No beneficiary resolved for '{raw_name}'"
               + (f" (key {bene_key} is GEX's 'not found' beneficiary)" if bene_key is not None else "")
               + ": new or unknown beneficiary.")
    elif b.beneficiary is None:
        r.flag(c, "high", "BENE_NOT_FOUND", f"Resolved beneficiary key {bene_key} has no beneficiary record.")
    else:
        names = [b.beneficiary.get("name"), b.beneficiary.get("company_name"), *b.beneficiary.get("aliases", [])]
        score = _name_score(raw_name, names)
        if score >= threshold:
            r.field("beneficiary_name", raw_name, "verified", MASTER, f"beneficiary {bene_key} '{names[0]}'")
        else:
            r.field("beneficiary_name", raw_name, "mismatch", MASTER, f"beneficiary {bene_key} is '{names[0]}'")
            r.flag(c, "high", "BENE_NAME_MISMATCH",
                   f"beneficiary_name '{raw_name}' does not match resolved beneficiary {bene_key} '{names[0]}' "
                   f"(score {score:.0f} < {threshold}).")

    addr = b.beneficiary_address
    if b.resolved_beneficiary_address_key is None:
        r.field("address_key", None, "missing", MASTER, "resolver found no address")
        r.flag(c, "high", "ADDRESS_UNRESOLVED", f"No beneficiary address resolved for '{raw_addr}'.")
    elif addr is None:
        r.flag(c, "high", "ADDRESS_NOT_FOUND",
               f"Resolved address key {b.resolved_beneficiary_address_key} has no address record.")
    else:
        if not unknown and addr.get("beneficiary_key") != bene_key:
            r.flag(c, "high", "ADDRESS_NOT_OF_BENEFICIARY",
                   f"Address {addr['object_key']} belongs to beneficiary {addr.get('beneficiary_key')}, "
                   f"not the resolved beneficiary {bene_key}.")
        if addr.get("address_active") != -1:
            r.flag(c, "high", "ADDRESS_INACTIVE", f"Resolved address {addr['object_key']} is inactive.")
        on_file = _address_text(addr)
        postal_ok = bool(raw_postal and addr.get("address_postal_code") and
                         re.sub(r"\s", "", raw_postal).upper() == re.sub(r"\s", "", addr["address_postal_code"]).upper())
        score = fuzz.token_set_ratio((raw_addr or "").lower(), on_file.lower())
        if postal_ok or score >= 80:
            r.field("beneficiary_address", raw_addr, "verified", MASTER, f"address {addr['object_key']} '{on_file}'")
        else:
            r.field("beneficiary_address", raw_addr, "mismatch", MASTER, f"address {addr['object_key']} is '{on_file}'")
            r.flag(c, "medium", "ADDRESS_MISMATCH",
                   f"beneficiary_address '{raw_addr}' does not match address {addr['object_key']} on file "
                   f"'{on_file}' (score {score:.0f}).")

    acct = b.beneficiary_account
    if b.resolved_beneficiary_account_key is None:
        r.field("entry_fx_account_key", None, "missing", MASTER, "resolver found no account")
        r.flag(c, "high", "ACCOUNT_UNRESOLVED", f"No beneficiary account resolved for {mask(raw_acct)}.")
    elif acct is None:
        r.flag(c, "high", "ACCOUNT_NOT_FOUND",
               f"Resolved account key {b.resolved_beneficiary_account_key} has no account record.")
    else:
        if not unknown and acct.get("beneficiary_key") != bene_key:
            r.flag(c, "high", "ACCOUNT_NOT_OF_BENEFICIARY",
                   f"Account {acct['object_key']} belongs to beneficiary {acct.get('beneficiary_key')}, "
                   f"not the resolved beneficiary {bene_key}.")
        if acct.get("active") != -1:
            r.flag(c, "high", "ACCOUNT_INACTIVE", f"Resolved account {acct['object_key']} is inactive.")
        on_file = acct.get("wire_account_number")
        if raw_acct and (dual_norm_equal(raw_acct, on_file) or dual_norm_equal(raw_acct, acct.get("std_acct_number"))):
            r.field("account", mask(raw_acct), "verified", MASTER, f"account {acct['object_key']}")
        else:
            r.field("account", mask(raw_acct), "mismatch", MASTER, f"account {acct['object_key']} is {mask(on_file)}")
            r.flag(c, "high", "ACCOUNT_MISMATCH",
                   f"Invoice account {mask(raw_acct)} does not match resolved account {acct['object_key']} "
                   f"({mask(on_file)}).")
        master_swift = acct.get("swift_code") or acct.get("bic_code")
        if raw_swift and master_swift:
            if normalize_swift(raw_swift) == normalize_swift(master_swift):
                r.field("fx_swift_code", raw_swift, "verified", MASTER, f"bank of account {acct['object_key']}")
            else:
                r.field("fx_swift_code", raw_swift, "mismatch", MASTER, f"bank SWIFT is {master_swift}")
                r.flag(c, "high", "SWIFT_MISMATCH",
                       f"fx_swift_code {raw_swift} differs from {master_swift} of the bank on account {acct['object_key']}.")


# ----------------------------------------------------------------------------
# 7. duplicates and history
# ----------------------------------------------------------------------------
def base_amount(bundle: VerificationBundle) -> Decimal | None:
    """entry_fx_amount from the buffer in the base currency, or None without an amount or rate."""
    raw = next((row.raw_value for row in bundle.infrrd_field_buffer if row.field_name.lower() == "entry_fx_amount"),
               None)
    amount, fx = _dec(raw), bundle.fx_to_base
    if amount is None or fx is None:
        return None
    return (amount * fx.rate).quantize(Decimal("0.01"))


def amount_in_base(r: _Run) -> Decimal | None:
    return base_amount(r.b)


def duplicates_and_history(r: _Run) -> None:
    c, b = "duplicates_and_history", r.b
    amount, ccy = _dec(r.raw("entry_fx_amount")), (r.raw("currency") or "").upper()
    for d in b.same_invoice_number:
        same_amount = amount is not None and d.amount == amount and (not d.currency or d.currency == ccy)
        where = f"prep {d.prep_key} dated {d.invoice_date}, {format_amount(d.amount, d.currency)}"
        if same_amount:
            r.flag(c, "high", "DUPLICATE_INVOICE", f"Same beneficiary, invoice number "
                                                   f"{r.raw('invoice_number')} and amount as {where}.")
        else:
            r.flag(c, "medium", "POSSIBLE_DUPLICATE_NUMBER",
                   f"Invoice number {r.raw('invoice_number')} already used by this beneficiary on {where}.")
    if b.resolved_beneficiary_key is None or b.resolved_beneficiary_key in b.unresolved_bene_keys:
        return  # no beneficiary, no history to compare with (already flagged)
    if not b.approved_history:
        r.flag(c, "medium", "FIRST_INVOICE_FOR_BENEFICIARY",
               f"No approved invoices from beneficiary {b.resolved_beneficiary_key} for client {b.client_key}: "
               f"first invoice from this beneficiary.")
        return
    base = amount_in_base(r)
    if base is None:
        r.flag(c, "medium", "FX_RATE_MISSING", f"No {ccy or '?'}->{b.base_currency} rate, so the amount cannot "
                                               f"be compared with history.")
        return
    rows = [{"total_usd": h.usd_amount, "total": h.amount, "currency": h.currency}
            for h in b.approved_history if h.usd_amount is not None]
    if len(rows) < 2:
        return
    baseline = build_baseline("client_beneficiary", b.resolved_beneficiary_key, rows, r.s.anomaly, b.base_currency,
                              ccy or None, [])
    flags, _z = check_total(base, baseline, r.s.anomaly, "client + beneficiary")
    for f in flags:
        r.flag(c, _SEV[f.severity], f.code, f.message)


# ----------------------------------------------------------------------------
# decision
# ----------------------------------------------------------------------------
def decision_gates(r: _Run) -> None:
    """Approval needs more than clean checks: an amount at or below the cap and enough history."""
    c, cfg = "decision_rules", r.s.verification
    base = amount_in_base(r)
    cap = Decimal(str(cfg.auto_approve_max_amount))
    if base is not None and base > cap:
        r.flag(c, "medium", "AMOUNT_ABOVE_AUTO_APPROVE_LIMIT",
               f"Total {format_amount(base, r.b.base_currency)} is above the auto-approve limit of "
               f"{format_amount(cap, r.b.base_currency)}.")
    n = len(r.b.approved_history)
    if 0 < n < cfg.min_prior_invoices:
        r.flag(c, "medium", "INSUFFICIENT_HISTORY",
               f"Only {n} approved invoice(s) from this beneficiary for this client; at least "
               f"{cfg.min_prior_invoices} are needed to approve automatically.")
    if not r.flags and any(f.status != "verified" for f in r.fields):
        r.flag(c, "medium", "FIELD_NOT_VERIFIED", "At least one field could not be verified.")


def run_checks(bundle: VerificationBundle, settings: Settings) -> VerificationReport:
    r = _Run(bundle, settings)
    status: dict[str, str] = {}
    if readiness(r):
        completeness(r)
        pipeline_fidelity(r)
        status["source_accuracy"] = source_accuracy(r)
        internal_consistency(r)
        beneficiary_resolution(r)
        duplicates_and_history(r)
        decision_gates(r)
        for name in CHECK_NAMES:
            status.setdefault(name, "fail" if name in r.failed else "pass")
    else:  # stop: nothing downstream can be trusted
        status = {name: "fail" for name in CHECK_NAMES}
        status["source_accuracy"] = "not_available" if not bundle.source_document.available else "fail"
    decision = "NEEDS_REVIEW" if r.flags else "APPROVED"
    report = VerificationReport(prep_key=str(bundle.prep_key), decision=decision, summary="",
                                checks=Checks(**status), field_results=r.fields, flags=r.flags).sort_flags()
    report.summary = template_summary(report)
    return report


def template_summary(report: VerificationReport) -> str:
    if report.decision == "APPROVED":
        return "Approved: all 7 verification checks passed."
    lead = report.flags[0].detail if report.flags else "verification incomplete."
    more = f" (+{len(report.flags) - 1} more flag{'s' if len(report.flags) > 2 else ''})" if len(report.flags) > 1 else ""
    return f"Needs review: {lead}{more}"
