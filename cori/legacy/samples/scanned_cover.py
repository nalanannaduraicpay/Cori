"""A real-world-shaped regression fixture (fictional data): a forwarded
cover email page with an approval note, followed by a letterhead-style
foreign-associate invoice (flat-fee lines, JPY, no tax, payment terms instead
of a due date), scanned and skewed.

Not one of the 14 demo samples - it is used by the live OCR/LLM tests and by
``scripts/eval_extraction.py --synthetic`` to measure extraction on layouts
the demo templates do not cover.
"""
from __future__ import annotations

import io
from pathlib import Path

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from cori.legacy.samples.generate import _left, _right, degrade_to_scan

FILE_NAME = "synthetic_cover_email_jpy_scan.pdf"

# Normalized values the extractors should produce (see scripts/eval_extraction.py).
EXPECTED = {
    "vendor_name": "Sakuragawa Patent & Trademark Office",
    "vendor_country": "JP",
    "bill_to_name": "Hollis, Brandt & Mercer LLP",
    "invoice_number": "260415077",
    "invoice_date": "2026-09-14",
    "due_date": "2026-11-13",
    "currency": "JPY",
    "subtotal": None,
    "tax_amount": None,
    "total_amount": "231600",
    "matter_number": "40871.203",
    "matter_number_source": "cover_note",
    "customer_reference": "Ms. Laura Pike",
    "vendor_reference": "TM/22817 KS/mt",
    "bank_name": "Kanda Trust Bank, Ltd., Otemachi Branch",
    "bank_account": "0521188420",
    "swift_bic": "KTBKJPJT",
    "line_item_amounts": ["10400", "29200", "80000", "112000"],
    "cover_note.matter_number": "40871.203",
    "invoice_pages": [2],
}


def _cover_page(c) -> None:
    _left(c, 50, 800, "Ortiz, Dana", "Helvetica-Bold", 13)
    c.line(50, 794, 545, 794)
    rows = [("From:", "Ames, Peter"), ("Sent:", "Tuesday, October 6, 2026 11:42 AM"),
            ("To:", "Ortiz, Dana; Accounts Payable"),
            ("Subject:", "FW: Statement of account - outstanding invoice 260415077 - HOLLIS, BRANDT & MERCER"),
            ("Attachments:", "Sakuragawa_260415077.pdf")]
    y = 772
    for label, value in rows:
        _left(c, 50, y, label, "Helvetica-Bold")
        _left(c, 150, y, value)
        y -= 15
    _left(c, 50, 680, "Trademark filing in Japan")
    _left(c, 50, 665, "40871.203 pqa approved")
    _left(c, 50, 625, "Peter Q. Ames", "Helvetica-Bold")
    for i, line in enumerate(["Hollis, Brandt & Mercer LLP", "200 Park Avenue South", "New York, NY 10003",
                              "t: (212) 555-0142"]):
        _left(c, 50, 611 - i * 13, line, size=9)
    c.line(50, 540, 545, 540)
    for i, (label, value) in enumerate([("From:", "Ortiz, Dana <dortiz@example.com>"),
                                        ("Sent:", "Friday, October 2, 2026 3:10 PM"),
                                        ("To:", "Ames, Peter <pames@example.com>"),
                                        ("Subject:", "RE: Statement of account - outstanding invoice 260415077")]):
        _left(c, 50, 522 - i * 14, label, "Helvetica-Bold", 9)
        _left(c, 110, 522 - i * 14, value, size=9)
    _left(c, 50, 450, "Pending approval.")
    _left(c, 50, 430, "Thank you!")
    _left(c, 50, 400, "Dana Ortiz, Accounts Payable Coordinator", "Helvetica-Oblique", 9)


def _invoice_page(c) -> None:
    c.setFont("Helvetica-Bold", 24)
    c.drawCentredString(297, 800, "SAKURAGAWA")
    for i, line in enumerate(["PATENT & TRADEMARK OFFICE", "KANDA SQUARE BLDG. 2-2-1,",
                              "KANDA-NISHIKICHO, CHIYODA-KU, TOKYO 101-0054, JAPAN"]):
        c.setFont("Helvetica-Bold" if i == 0 else "Helvetica", 12 if i == 0 else 10)
        c.drawCentredString(297, 782 - i * 14, line)
    for i, line in enumerate(["HOLLIS, BRANDT & MERCER LLP", "200 Park Avenue South", "New York, NY 10003",
                              "U.S.A."]):
        _left(c, 60, 705 - i * 14, line, "Times-Roman", 11)
    for i, (label, value) in enumerate([("Date", ": September 14, 2026"), ("Invoice No.", ": 260415077"),
                                        ("YourRef.", "Ms. Laura Pike"), ("OurRef.", "TM/22817 KS/mt")]):
        _left(c, 370, 680 - i * 13, label, "Times-Roman", 9)
        _left(c, 440, 680 - i * 13, value, "Times-Roman", 9)
    c.setFont("Times-Roman", 18)
    c.drawCentredString(297, 610, "I  N  V  O  I  C  E")
    c.line(50, 600, 545, 600)
    for i, line in enumerate(["Re:  New Trademark Application in Japan", "       BRIGHTLINE in Classes 9, 35 and 42",
                              "       in the name of Northgate Outfitters, Inc.",
                              "       Application No. 2026-084512"]):
        _left(c, 60, 565 - i * 15, line, "Times-Roman", 11)
    c.line(50, 488, 545, 488)
    _right(c, 545, 474, "Amount:JPY", "Times-Bold", 11)
    rows = [("Preparing and filing the Trademark Application for the first class", "80,000"),
            ("Additional Class(es) in the same application", "112,000"),
            ("Electronic filing of application through on-line communication", "10,400"),
            ("Official fee for filing application (3 classes)", "29,200")]
    y = 458
    for desc, amt in rows:
        _left(c, 50, y, desc, "Times-Roman", 10)
        _right(c, 545, y, amt, "Times-Roman", 10)
        y -= 14
    c.line(50, y + 8, 545, y + 8)
    _left(c, 380, y - 6, "Total      JPY", "Times-Bold", 10)
    _right(c, 545, y - 6, "231,600", "Times-Roman", 10)
    c.line(50, 120, 545, 120)
    _left(c, 50, 106, "* Please remit the payment by telegraphic transfer to our bank A/C No. 052-1188420, "
                      "A/C Name Sakuragawa Patent & Trademark Office", "Times-Roman", 8)
    _left(c, 50, 95, "Kanda Trust Bank, Ltd., Otemachi Branch, Tokyo, Japan. (SWIFT CODE:KTBKJPJT)", "Times-Roman", 8)
    _left(c, 50, 70, "Please quote our Invoice Number as indicated above in your payments which should be made "
                     "within 60 days", "Times-Roman", 8)


def render() -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4, invariant=1)
    _cover_page(c)
    c.showPage()
    _invoice_page(c)
    c.showPage()
    c.save()
    # 150 dpi, slight skew: a typical office scan rather than the worst case of sample 14
    return degrade_to_scan(buf.getvalue(), FILE_NAME, dpi=150, angle=1.2, noise_divisor=400)


def write(out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / FILE_NAME
    path.write_bytes(render())
    return path
