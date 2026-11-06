"""Invoice self-checks shared by extraction (stored with the fields) and the
verification agent (turned into flags). Amounts are Decimals; ``None`` means
the value was not read. Each check returns ``{"passed": bool | None, "message": str}``
where ``passed`` is None when there was nothing to check."""
from __future__ import annotations

from decimal import Decimal

from cori.currency.parsing import format_amount, minor_unit_value
from cori.rules.banking import iban_problem, mask_iban


def _result(passed: bool | None, message: str, **details) -> dict:
    return {"passed": passed, "message": message, **{k: str(v) if isinstance(v, Decimal) else v
                                                      for k, v in details.items()}}


def check_iban(iban: str | None) -> dict:
    if not iban:
        return _result(None, "No IBAN was read from the invoice.")
    problem = iban_problem(iban)
    if problem:
        return _result(False, f"The IBAN on the invoice ({mask_iban(iban)}) {problem}.")
    return _result(True, f"The IBAN {mask_iban(iban)} passes the mod-97 checksum.")


def check_lines_sum(line_amounts: list[Decimal | None], subtotal: Decimal | None, tax: Decimal | None,
                    total: Decimal | None, currency: str | None, tolerance_units: int = 1) -> dict:
    """The line items add up to the subtotal (or, with no subtotal printed, to the total less tax)."""
    if not line_amounts:
        return _result(None, "No line items were read, so they cannot be added up.")
    if any(a is None for a in line_amounts):
        return _result(False, "At least one line item amount could not be read, so the lines cannot be added up.")
    target, label = subtotal, "subtotal"
    if target is None and total is not None:
        target, label = total - (tax or Decimal(0)), "total less tax"
    if target is None:
        return _result(None, "Neither a subtotal nor a total was read to compare the line items with.")
    line_sum = sum(line_amounts, Decimal(0))
    diff = target - line_sum
    if abs(diff) > minor_unit_value(currency) * tolerance_units:
        return _result(False, f"The line items add up to {format_amount(line_sum, currency)} but the {label} is "
                              f"{format_amount(target, currency)} (difference {format_amount(diff, currency)}).",
                       line_sum=line_sum, expected=target)
    return _result(True, f"The line items add up to the {label} ({format_amount(line_sum, currency)}).")


def check_total(subtotal: Decimal | None, tax: Decimal | None, total: Decimal | None, currency: str | None,
                tolerance_units: int = 1) -> dict:
    """Subtotal + tax = total."""
    if total is None:
        return _result(False, "No total amount was read from the invoice.")
    if subtotal is None:
        return _result(None, "No subtotal is printed, so the total is taken as stated.")
    expected = subtotal + (tax or Decimal(0))
    diff = total - expected
    if abs(diff) > minor_unit_value(currency) * tolerance_units:
        return _result(False, f"Subtotal {format_amount(subtotal, currency)} plus tax "
                              f"{format_amount(tax or Decimal(0), currency)} is {format_amount(expected, currency)}, "
                              f"but the invoice total is {format_amount(total, currency)}.", expected=expected)
    return _result(True, f"Subtotal plus tax equals the total ({format_amount(total, currency)}).")
