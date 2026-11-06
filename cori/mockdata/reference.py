"""Fictional reference data for the mock database: one US law firm, its
attorneys, clients and matters, four foreign-counsel vendors, and 18 paid
invoices per vendor.

Every name, address, bank, IBAN and e-mail address here is invented. IBANs
have valid mod-97 check digits so the checksum rule can pass. The BICs use
'0' as the second location character, which SWIFT reserves for test BICs,
so none of them is a live bank.

The test-invoice generator (``invoices.py``) reads the same values, so the
PDFs always agree with what is seeded. Dates are relative to today.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from cori.db import store

FIRM_ID = 1
FIRM = {"id": FIRM_ID, "name": "Brackwater Lowe LLP"}
FIRM_ADDRESS = ("1200 Larkspur Plaza, Suite 900", "Hartwell, MA 02199", "United States")

ATTORNEYS = [
    {"id": 1, "firm_id": FIRM_ID, "name": "Miriam Okafor", "email": "m.okafor@brackwater-lowe.example"},
    {"id": 2, "firm_id": FIRM_ID, "name": "Daniel Reyes-Hart", "email": "d.reyeshart@brackwater-lowe.example"},
    {"id": 3, "firm_id": FIRM_ID, "name": "Priya Lindqvist", "email": "p.lindqvist@brackwater-lowe.example"},
]

CLIENTS = [
    {"id": 1, "firm_id": FIRM_ID, "client_number": "1001", "name": "Corvane Shipping Ltd"},
    {"id": 2, "firm_id": FIRM_ID, "client_number": "1002", "name": "Elmstead Pharma Inc"},
    {"id": 3, "firm_id": FIRM_ID, "client_number": "1003", "name": "Tallis Aerospace Corp"},
]

MATTERS = [
    {"id": 1, "client_id": 1, "matter_number": "1001-0001", "description": "Rotterdam cargo arbitration",
     "matter_currency": "EUR", "responsible_attorney_id": 1},
    {"id": 2, "client_id": 1, "matter_number": "1001-0002", "description": "London charter-party dispute",
     "matter_currency": "USD", "responsible_attorney_id": 1},
    {"id": 3, "client_id": 2, "matter_number": "1002-0001", "description": "EPO patent opposition",
     "matter_currency": "EUR", "responsible_attorney_id": 2},
    {"id": 4, "client_id": 2, "matter_number": "1002-0002", "description": "Iberian distribution agreement",
     "matter_currency": "USD", "responsible_attorney_id": 3},
    {"id": 5, "client_id": 3, "matter_number": "1003-0001", "description": "Lyon supplier litigation",
     "matter_currency": "USD", "responsible_attorney_id": 3},
]
MATTER_BY_ID = {m["id"]: m for m in MATTERS}

HISTORY_PER_VENDOR = 18
HISTORY_SPACING_DAYS = 30  # one invoice a month; the newest is a month old
MAIN_SHARE = Decimal("0.60")  # 17 of 18 historical invoices split 60/40


def make_iban(country: str, bban: str) -> str:
    """IBAN with valid ISO 13616 mod-97 check digits for a fictional BBAN."""
    digits = "".join(str(int(ch, 36)) for ch in bban + country + "00")
    return f"{country}{98 - int(digits) % 97:02d}{bban}"


def pretty_iban(iban: str) -> str:
    return " ".join(iban[i:i + 4] for i in range(0, len(iban), 4))


@dataclass(frozen=True)
class MockVendor:
    id: int
    name: str
    country: str
    currency: str
    address: tuple[str, ...]
    tax_id: str
    bank_name: str
    iban: str
    swift: str
    number_prefix: str
    typical_total: Decimal  # historical totals vary around this
    split: tuple[int, int]  # (60% matter, 40% matter) for 17 of 18 invoices
    number_style: str  # how amounts are printed: us 1,234.56 | eu 1.234,56 | fr 1 234,56
    date_style: str


VENDORS = [
    MockVendor(1, "Achterberg Voss Rechtsanwälte PartG mbB", "DE", "EUR",
               ("Lindenhofstraße 41", "60311 Frankfurt am Main", "Germany"), "DE 999 412 377",
               "Rheinwald Privatbank AG", make_iban("DE", "999900010412345678"), "RWPBDEF0",
               "AV", Decimal("8400.00"), (3, 1), "eu", "%d.%m.%Y"),
    MockVendor(2, "Pemberton Quayle LLP", "GB", "GBP",
               ("17 Carrow Yard", "London EC4A 9QX", "United Kingdom"), "GB 999 1234 56",
               "Quayside Bank plc", make_iban("GB", "QYSB99112240518273"), "QYSBGBL0",
               "PQ", Decimal("6200.00"), (2, 5), "us", "%d %B %Y"),
    MockVendor(3, "Cabinet Delorme-Arnaud", "FR", "EUR",
               ("28 rue des Tanneurs", "69002 Lyon", "France"), "FR 99 999123456",
               "Banque Lavande SA", make_iban("FR", "99001000420001234567806"), "BLAVFRP0",
               "CDA", Decimal("9800.00"), (5, 1), "fr", "%d/%m/%Y"),
    MockVendor(4, "Ibarra Soler Abogados S.L.P.", "ES", "EUR",
               ("Calle de Almagro 112, 4º", "28010 Madrid", "Spain"), "ESB99887766",
               "Banco Merindad S.A.", make_iban("ES", "99110042001234567890"), "BMRDESM0",
               "ISA", Decimal("5600.00"), (4, 3), "eu", "%d/%m/%Y"),
]
VENDOR_BY_ID = {v.id: v for v in VENDORS}


def _money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def history_number(vendor: MockVendor, invoice_date: date, seq: int) -> str:
    return f"{vendor.number_prefix}-{invoice_date.year}-{seq:04d}"


def build_history(today: date | None = None) -> tuple[list[dict], list[dict]]:
    """(invoice_history rows, invoice_history_lines rows). Deterministic for a given today."""
    today = today or date.today()
    invoices, lines = [], []
    invoice_id = line_id = 0
    for vendor in VENDORS:
        rng = random.Random(f"history-{vendor.id}")
        odd_one = rng.randrange(HISTORY_PER_VENDOR)  # the one invoice billed to a single matter
        for i in range(HISTORY_PER_VENDOR):  # oldest first, so invoice numbers increase with the date
            invoice_date = today - timedelta(days=HISTORY_SPACING_DAYS * (HISTORY_PER_VENDOR - i))
            total = _money(vendor.typical_total * Decimal(str(round(rng.uniform(0.82, 1.22), 4))))
            invoice_id += 1
            invoices.append({"id": invoice_id, "vendor_id": vendor.id,
                             "invoice_number": history_number(vendor, invoice_date, 101 + i),
                             "invoice_date": invoice_date, "currency": vendor.currency, "total_amount": total,
                             "iban": vendor.iban, "status": "PAID"})
            main, other = vendor.split
            parts = [(other, total)] if i == odd_one else [(main, _money(total * MAIN_SHARE)),
                                                           (other, total - _money(total * MAIN_SHARE))]
            for matter_id, amount in parts:
                line_id += 1
                lines.append({"id": line_id, "invoice_id": invoice_id, "matter_id": matter_id, "amount": amount})
    return invoices, lines


def reference_rows(today: date | None = None) -> dict[str, list[dict]]:
    invoices, lines = build_history(today)
    return {
        "firms": [FIRM],
        "attorneys": ATTORNEYS,
        "clients": CLIENTS,
        "matters": [{**m, "status": "OPEN"} for m in MATTERS],
        "vendors": [{"id": v.id, "firm_id": FIRM_ID, "name": v.name, "country": v.country,
                     "default_currency": v.currency, "status": "ACTIVE"} for v in VENDORS],
        "vendor_bank_accounts": [{"id": v.id, "vendor_id": v.id, "bank_name": v.bank_name, "iban": v.iban,
                                  "swift": v.swift, "status": "ACTIVE"} for v in VENDORS],
        "invoice_history": invoices,
        "invoice_history_lines": lines,
    }


def seed(today: date | None = None) -> dict[str, int]:
    """Recreate every table (reference and cori_*) and load the reference data."""
    store.create_schema(reset=True)
    return store.seed_reference(reference_rows(today))
