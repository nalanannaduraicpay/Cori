"""Amount parsing, IBAN rules and the arithmetic self-checks."""
from decimal import Decimal

import pytest

from cori.currency.parsing import parse_amount
from cori.rules.banking import iban_problem, mask_iban, swift_problem
from cori.rules.checks import check_iban, check_lines_sum, check_total


@pytest.mark.parametrize("text, expected", [
    ("1,234.56", "1234.56"),       # US / UK
    ("1.234,56", "1234.56"),       # German, Spanish
    ("1 234,56", "1234.56"),       # French (space)
    ("1 234,56", "1234.56"),  # French (no-break space)
    ("1 234,56", "1234.56"),  # French (narrow no-break space)
    ("20.700,00", "20700.00"),
    ("8.395,00 EUR", "8395.00"),
    ("0,00", "0.00"),
    ("59,750.00", "59750.00"),
])
def test_parse_amount_formats(text, expected):
    assert parse_amount(text) == Decimal(expected)


@pytest.mark.parametrize("iban", ["DE67999900010412345678", "DE67 9999 0001 0412 3456 78",
                                  "GB03QYSB99112240518273", "FR0899001000420001234567806", "ES3699110042001234567890"])
def test_valid_ibans(iban):
    assert iban_problem(iban) is None


def test_iban_checksum_failure_and_length():
    assert iban_problem("DE68999900010412345678") == "fails the mod-97 checksum"
    assert "22" in iban_problem("DE6799990001041234567")
    assert "does not use IBANs" in iban_problem("US12345678901234567890")


def test_mask_iban_shows_only_ends():
    assert mask_iban("DE67 9999 0001 0412 3456 78") == "DE67…5678"
    assert mask_iban(None) == "(none)"


def test_swift():
    assert swift_problem("RWPBDEF0") is None
    assert swift_problem("NOSPSESS0") is not None  # 9 characters


def test_check_iban_messages_mask_the_account():
    bad = check_iban("DE68999900010412345678")
    assert bad["passed"] is False and "DE68…5678" in bad["message"] and "0412" not in bad["message"]
    assert check_iban(None)["passed"] is None


def test_lines_sum_and_total():
    d = Decimal
    assert check_lines_sum([d("600"), d("400")], d("1000"), d("0"), d("1000"), "EUR")["passed"] is True
    assert check_lines_sum([d("600"), d("400.01")], d("1000"), None, None, "EUR")["passed"] is True  # 1 cent
    off = check_lines_sum([d("600"), d("390")], d("1000"), None, None, "EUR")
    assert off["passed"] is False and "990.00 EUR" in off["message"]
    # no subtotal printed: compare with total less tax
    assert check_lines_sum([d("1000")], None, d("190"), d("1190"), "EUR")["passed"] is True
    assert check_total(d("1000"), d("190"), d("1190"), "EUR")["passed"] is True
    assert check_total(d("1000"), d("190"), d("1200"), "EUR")["passed"] is False
    assert check_total(None, None, d("5"), "EUR")["passed"] is None
