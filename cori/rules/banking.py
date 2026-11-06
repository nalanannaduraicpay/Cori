"""Bank identifier rules: IBAN (ISO 13616 mod-97 and per-country length), SWIFT/BIC (ISO 9362), masking."""
from __future__ import annotations

import re

# IBAN length by country (SWIFT IBAN registry).
IBAN_LENGTHS = {
    "AD": 24, "AE": 23, "AL": 28, "AT": 20, "AZ": 28, "BA": 20, "BE": 16, "BG": 22, "BH": 22, "BR": 29, "BY": 28,
    "CH": 21, "CR": 22, "CY": 28, "CZ": 24, "DE": 22, "DK": 18, "DO": 28, "EE": 20, "EG": 29, "ES": 24, "FI": 18,
    "FO": 18, "FR": 27, "GB": 22, "GE": 22, "GI": 23, "GL": 18, "GR": 27, "GT": 28, "HR": 21, "HU": 28, "IE": 22,
    "IL": 23, "IQ": 23, "IS": 26, "IT": 27, "JO": 30, "KW": 30, "KZ": 20, "LB": 28, "LC": 32, "LI": 21, "LT": 20,
    "LU": 20, "LV": 21, "MC": 27, "MD": 24, "ME": 22, "MK": 19, "MR": 27, "MT": 31, "MU": 30, "NL": 18, "NO": 15,
    "PK": 24, "PL": 28, "PS": 29, "PT": 25, "QA": 29, "RO": 24, "RS": 22, "SA": 24, "SC": 31, "SE": 24, "SI": 19,
    "SK": 24, "SM": 27, "ST": 25, "SV": 28, "TL": 23, "TN": 24, "TR": 26, "UA": 29, "VA": 22, "VG": 24, "XK": 20,
}
# Countries where a cross-border payment needs an IBAN (SEPA plus others that mandate it). Other
# IBAN countries (e.g. BR, PK) also accept domestic account numbers.
IBAN_REQUIRED = {
    "AD", "AT", "BE", "BG", "CH", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GB", "GI", "GR", "HR", "HU",
    "IE", "IS", "IT", "LI", "LT", "LU", "LV", "MC", "MT", "NL", "NO", "PL", "PT", "RO", "SE", "SI", "SK", "SM",
    "VA", "AE", "BH", "IL", "JO", "KW", "LB", "QA", "SA", "TR",
}
_SWIFT = re.compile(r"^[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}([A-Z0-9]{3})?$")
_IBAN_SHAPE = re.compile(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]+$")
_LOCAL_ACCOUNT = re.compile(r"^[A-Z0-9]{4,34}$")


def compact(value: str | None) -> str:
    return re.sub(r"[\s.-]", "", value or "").upper()


def looks_like_iban(value: str | None) -> bool:
    return bool(_IBAN_SHAPE.match(compact(value)))


def iban_problem(value: str) -> str | None:
    """None if the IBAN is valid, else what is wrong with it."""
    iban = compact(value)
    if not _IBAN_SHAPE.match(iban):
        return "is not shaped like an IBAN"
    country = iban[:2]
    expected = IBAN_LENGTHS.get(country)
    if expected is None:
        return f"has country code {country}, which does not use IBANs"
    if len(iban) != expected:
        return f"has {len(iban)} characters; {country} IBANs have {expected}"
    digits = "".join(str(int(ch, 36)) for ch in iban[4:] + iban[:4])
    if int(digits) % 97 != 1:
        return "fails the mod-97 checksum"
    return None


def swift_problem(value: str) -> str | None:
    if not _SWIFT.match(compact(value)):
        return "is not a valid SWIFT/BIC (4 letters bank, 2 letters country, 2 location, optional 3 branch)"
    return None


def swift_country(value: str | None) -> str | None:
    s = compact(value)
    return s[4:6] if _SWIFT.match(s) else None


def account_problem(value: str, country: str | None) -> str | None:
    """Format check for the bank's country: a valid IBAN where one is required, else a plausible account number."""
    if looks_like_iban(value):
        return iban_problem(value)
    if country and country in IBAN_REQUIRED:
        return f"is not an IBAN, but the bank is in {country}, where payments need one"
    if not _LOCAL_ACCOUNT.match(compact(value)):
        return "is not a plausible account number (4-34 letters and digits)"
    return None


def mask_iban(value: str | None) -> str:
    """Show only the country/check digits and the last four characters: DE67…5678."""
    s = compact(value)
    if not s:
        return "(none)"
    return f"{s[:4]}…{s[-4:]}" if len(s) > 8 else s
