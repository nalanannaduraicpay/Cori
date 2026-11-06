"""The six test invoices, one per decision path (reportlab PDFs).

=====  ===========================================================  ======================
case   what it is                                                   expected
=====  ===========================================================  ======================
1      clean invoice from a known vendor, no matter references      AUTO_APPROVE
2      known vendor, IBAN changed + "new bank details" note         AP_REVIEW (high)
3      invoice number already in the vendor's history               AP_REVIEW (high)
4      total over 3x the vendor median, matter refs on the lines    AP_REVIEW (medium)
5      vendor not in the database                                   AP_REVIEW (high)
6      clean invoice rasterized to an image-only PDF (needs OCR)    AUTO_APPROVE, or AP_REVIEW
                                                                    with only low-confidence
                                                                    reasons
=====  ===========================================================  ======================

Values come from ``reference.py`` so each PDF matches the seeded vendor
master and history. Dates are relative to today; regenerate after seeding.
"""
from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from cori.mockdata import reference as R
from cori.mockdata.scan import degrade_to_scan

AUTO_APPROVE, AP_REVIEW = "AUTO_APPROVE", "AP_REVIEW"


@dataclass(frozen=True)
class Line:
    description: str
    amount: Decimal
    matter_ref: str | None = None


@dataclass(frozen=True)
class Payee:
    """A vendor as printed on an invoice (a seeded vendor, or one Cori has never seen)."""
    name: str
    country: str
    currency: str
    address: tuple[str, ...]
    tax_id: str
    bank_name: str
    iban: str
    swift: str
    number_style: str
    date_style: str

    @classmethod
    def of(cls, v: R.MockVendor, **changes) -> "Payee":
        base = {k: getattr(v, k) for k in cls.__dataclass_fields__}
        return cls(**{**base, **changes})


@dataclass(frozen=True)
class MockInvoice:
    case: int
    file: str
    title: str
    payee: Payee
    invoice_number: str
    invoice_date: date
    lines: tuple[Line, ...]
    expected_decision: str
    expected_severity: str | None  # highest flag severity expected: high | medium | None
    your_ref: str | None = None
    tax: Decimal = Decimal("0.00")
    tax_label: str = "VAT (reverse charge)"
    note: str | None = None
    scanned: bool = False
    vendor_id: int | None = None  # seeded vendor, None for an unknown one
    expected_matters: tuple[str, ...] = field(default_factory=tuple)

    @property
    def subtotal(self) -> Decimal:
        return sum((l.amount for l in self.lines), Decimal("0.00"))

    @property
    def total(self) -> Decimal:
        return self.subtotal + self.tax


# A vendor Cori has never seen, and the "new" bank a known vendor switches to.
UNKNOWN_VENDOR = Payee(
    name="Lindholm Ekberg Advokatbyrå KB", country="SE", currency="SEK",
    address=("Skeppargatan 66", "114 59 Stockholm", "Sweden"), tax_id="SE999912345601",
    bank_name="Norrström Sparbank AB", iban=R.make_iban("SE", "99990000012345678901"), swift="NSSBSES0",
    number_style="fr", date_style="%Y-%m-%d")
NEW_BANK = {"bank_name": "Harrowgate Trust Bank Ltd", "iban": R.make_iban("GB", "HRWT99007712003456"),
            "swift": "HRWTGB20"}


def _matter(matter_id: int) -> str:
    return R.MATTER_BY_ID[matter_id]["matter_number"]


def mock_invoices(today: date | None = None) -> list[MockInvoice]:
    today = today or date.today()
    de, gb, fr, es = (R.VENDOR_BY_ID[i] for i in (1, 2, 3, 4))
    history, _ = R.build_history(today)
    fr_history = [h for h in history if h["vendor_id"] == fr.id]
    reused = fr_history[-4]  # an invoice FR billed (and was paid for) about four months ago

    def matters(v: R.MockVendor) -> tuple[str, ...]:
        return tuple(_matter(m) for m in v.split)

    return [
        MockInvoice(
            1, "01_clean_known_vendor.pdf", "Clean invoice, known vendor, no matter references",
            Payee.of(de), "AV-INV-0201", today - timedelta(days=12),
            (Line("Review of arbitration file and expert report", Decimal("4120.00")),
             Line("Conference with opposing counsel; follow-up memorandum", Decimal("2860.00")),
             Line("Preparation of written submission", Decimal("1395.50"))),
            AUTO_APPROVE, None, your_ref="Brackwater Lowe / Q3 fees", vendor_id=de.id,
            expected_matters=matters(de)),
        MockInvoice(
            2, "02_changed_bank_details.pdf", "Known vendor, IBAN changed, 'new bank details' note",
            Payee.of(gb, **NEW_BANK), "PQ-INV-0201", today - timedelta(days=9),
            (Line("Advice on charter-party termination", Decimal("3650.00")),
             Line("Drafting of letter before action", Decimal("2410.00"))),
            AP_REVIEW, "high", your_ref="Brackwater Lowe", vendor_id=gb.id, tax_label="VAT (outside scope)",
            note="Please note our new bank details below. Kindly update your records and remit "
                 "this and all future payments to the new account.", expected_matters=matters(gb)),
        MockInvoice(
            3, "03_duplicate_invoice_number.pdf", "Invoice number already in history",
            Payee.of(fr), reused["invoice_number"], today - timedelta(days=8),
            (Line("Hearing preparation before the Tribunal de commerce", Decimal("6240.00")),
             Line("Attendance at hearing", Decimal("3315.00"))),
            AP_REVIEW, "high", your_ref="Brackwater Lowe", vendor_id=fr.id, tax_label="TVA (autoliquidation)",
            expected_matters=matters(fr)),
        MockInvoice(
            4, "04_amount_spike_matter_refs.pdf", "Total over 3x vendor median, matter refs on lines",
            Payee.of(es), "ISA-INV-0201", today - timedelta(days=6),
            (Line("Negotiation of distribution agreement (Spain, Portugal)", Decimal("12850.00"), _matter(4)),
             Line("Regulatory review of distribution network", Decimal("2980.00"), _matter(4)),
             Line("Opposition proceedings: Spanish counsel input", Decimal("4870.00"), _matter(3))),
            AP_REVIEW, "medium", your_ref="Brackwater Lowe", vendor_id=es.id, tax_label="IVA (inversión del sujeto pasivo)",
            expected_matters=(_matter(4), _matter(3))),
        MockInvoice(
            5, "05_unknown_vendor.pdf", "Vendor not in the database",
            UNKNOWN_VENDOR, "LE-2026-0057", today - timedelta(days=7),
            (Line("Advice on Swedish supplier contract", Decimal("41500.00")),
             Line("Review of security agreement", Decimal("18250.00"))),
            AP_REVIEW, "high", your_ref=_matter(5), tax_label="Moms (omvänd skattskyldighet)",
            expected_matters=(_matter(5),)),
        MockInvoice(
            6, "06_scanned_clean_invoice.pdf", "Clean invoice rasterized to an image-only PDF",
            Payee.of(de), "AV-INV-0202", today - timedelta(days=5),
            (Line("Procedural order review and client update", Decimal("3980.00")),
             Line("Drafting of rejoinder", Decimal("4415.00"))),
            AUTO_APPROVE, None, your_ref="Brackwater Lowe / Q3 fees", vendor_id=de.id, scanned=True,
            expected_matters=matters(de)),
    ]


# ----------------------------------------------------------------------------
# rendering
# ----------------------------------------------------------------------------
def fmt_amount(value: Decimal, style: str) -> str:
    s = f"{value:,.2f}"  # 1,234.56
    if style == "eu":
        return s.replace(",", "_").replace(".", ",").replace("_", ".")  # 1.234,56
    if style == "fr":
        return s.replace(",", " ").replace(".", ",")  # 1 234,56
    return s


def render_pdf(inv: MockInvoice) -> bytes:
    p = inv.payee
    amt = lambda v: f"{fmt_amount(v, p.number_style)} {p.currency}"  # noqa: E731
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, invariant=1)
    c.setTitle(f"Invoice {inv.invoice_number}")
    w, h = A4
    left, right = 50, w - 50

    y = h - 60
    c.setFont("Helvetica-Bold", 15)
    c.drawString(left, y, p.name)
    c.setFont("Helvetica-Bold", 20)
    c.drawRightString(right, y, "INVOICE")
    c.setFont("Helvetica", 10)
    for text in (*p.address, f"VAT ID: {p.tax_id}"):
        y -= 14
        c.drawString(left, y, text)

    y -= 34
    fields = [("Invoice No:", inv.invoice_number), ("Invoice Date:", inv.invoice_date.strftime(p.date_style)),
              ("Your Ref:", inv.your_ref or ""), ("Currency:", p.currency)]
    bill_to = ["Bill to:", R.FIRM["name"], *R.FIRM_ADDRESS]
    for i in range(max(len(fields), len(bill_to))):
        if i < len(fields) and fields[i][1]:
            c.setFont("Helvetica-Bold", 10)
            c.drawString(left, y, fields[i][0])
            c.setFont("Helvetica", 10)
            c.drawString(left + 85, y, fields[i][1])
        if i < len(bill_to):
            c.setFont("Helvetica-Bold" if i == 0 else "Helvetica", 10)
            c.drawString(330, y, bill_to[i])
        y -= 15

    y -= 22
    with_matters = any(l.matter_ref for l in inv.lines)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(left, y, "Description")
    if with_matters:
        c.drawString(350, y, "Matter")
    c.drawRightString(right, y, "Amount")
    y -= 6
    c.line(left, y, right, y)
    c.setFont("Helvetica", 10)
    for line in inv.lines:
        y -= 17
        c.drawString(left, y, line.description)
        if line.matter_ref:
            c.drawString(350, y, line.matter_ref)
        c.drawRightString(right, y, fmt_amount(line.amount, p.number_style))
    y -= 8
    c.line(left, y, right, y)

    for label, value, bold in (("Subtotal:", inv.subtotal, False), (f"{inv.tax_label}:", inv.tax, False),
                               ("Total due:", inv.total, True)):
        y -= 17
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10)
        c.drawRightString(right - 130, y, label)
        c.drawRightString(right, y, amt(value))

    y -= 40
    c.setFont("Helvetica-Bold", 11)
    c.drawString(left, y, "Payment details")
    c.setFont("Helvetica", 10)
    for label, value in (("Bank:", p.bank_name), ("IBAN:", R.pretty_iban(p.iban)), ("SWIFT/BIC:", p.swift)):
        y -= 15
        c.drawString(left, y, label)
        c.drawString(left + 85, y, value)
    y -= 15
    c.drawString(left, y, f"Please quote invoice number {inv.invoice_number} with your payment.")

    if inv.note:
        y -= 32
        c.setFont("Helvetica-Bold", 10)
        words, row = inv.note.split(), ""
        for word in words:  # wrap to the page width
            if c.stringWidth(f"{row} {word}".strip(), "Helvetica-Bold", 10) > right - left:
                c.drawString(left, y, row)
                y, row = y - 14, word
            else:
                row = f"{row} {word}".strip()
        c.drawString(left, y, row)

    c.setFont("Helvetica", 8)
    c.drawString(left, 40, f"{p.name} · {p.address[-2]} · Fictional test document for Cori")
    c.showPage()
    c.save()
    pdf = buf.getvalue()
    # 200 dpi, unrotated and lightly speckled: a clean office scan that OCR should read well
    return degrade_to_scan(pdf, seed=inv.file, dpi=200, angle=0.0, noise_divisor=600) if inv.scanned else pdf


def expected_row(inv: MockInvoice) -> dict:
    return {"case": inv.case, "file": inv.file, "title": inv.title, "vendor": inv.payee.name,
            "vendor_id": inv.vendor_id, "invoice_number": inv.invoice_number,
            "invoice_date": inv.invoice_date.isoformat(), "currency": inv.payee.currency,
            "total": str(inv.total), "expected_decision": inv.expected_decision,
            "expected_severity": inv.expected_severity, "expects_ocr": inv.scanned,
            "expected_matters": list(inv.expected_matters)}


def generate(out_dir: Path, today: date | None = None) -> list[dict]:
    """Write the six PDFs and expected.json to ``out_dir``; return the expected rows."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    for inv in mock_invoices(today):
        (out_dir / inv.file).write_bytes(render_pdf(inv))
        rows.append(expected_row(inv))
    (out_dir / "expected.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return rows
