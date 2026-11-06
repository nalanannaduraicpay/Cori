"""resolve_vendor: match the invoice's vendor name against the firm's vendor master."""
from __future__ import annotations

from rapidfuzz import fuzz

from cori.consensus.normalize import normalize_vendor_name


def name_score(a: str | None, b: str | None) -> float:
    """0-1 similarity of two vendor names, ignoring case, punctuation and legal suffixes."""
    na, nb = normalize_vendor_name(a), normalize_vendor_name(b)
    if not na or not nb:
        return 0.0
    return round(fuzz.token_sort_ratio(na, nb) / 100, 4)


def resolve_vendor(vendor_name: str | None, vendors: list[dict], threshold: float) -> dict:
    """``{"vendor": row | None, "score", "closest": name of the best candidate}``."""
    best, best_score = None, 0.0
    for v in vendors:
        score = name_score(vendor_name, v["name"])
        if score > best_score:
            best, best_score = v, score
    matched = best if best is not None and best_score >= threshold and best.get("status", "ACTIVE") == "ACTIVE" \
        else None
    return {"vendor": matched, "score": best_score, "closest": best["name"] if best else None}
