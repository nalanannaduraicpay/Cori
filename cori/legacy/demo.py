"""Demo setup helpers used by scripts/setup_demo.py and scripts/run_demo.py."""
from __future__ import annotations

import json
import logging
import re

from cori.config import ROOT, get_settings
from cori.legacy.db.migrate import migrate
from cori.legacy.db.seed import seed
from cori.legacy.samples.generate import generate
from cori.legacy.service import register_pipeline_submission, register_upload

log = logging.getLogger(__name__)
SAMPLES_DIR = ROOT / "sample_invoices"
_UPLOAD_NAME = re.compile(r"^[0-9a-f]{12}_[A-Za-z0-9._-]+\.pdf$")
MODES = ("upload", "pipeline")
# Where sending the samples with InvoicePipeline output changes the expected outcome. Every
# sample has a GEX prep record, so GEX verification decides it (cori/verification):
# 06/07/09/14: the same problems, reported by the verification checks under their own codes.
#   09: Stage 3 must return an ISO code, so it reports USD for a bare "$"; Cori's read of the
#   PDF sees only "$", so source accuracy flags the guess.
# 11: the beneficiary has never billed this client: the spec's first-invoice flag.
# 12: rate per timekeeper is not one of the verification checks (GEX prep has no line items),
#   and the total is in the normal range, so it is approved.
PIPELINE_EXPECTED_OVERRIDES = {
    "06_duplicate_of_historical.pdf": {"expected_reasons": ["DUPLICATE_INVOICE"]},
    "07_bank_details_mismatch.pdf": {"expected_reasons": ["BENE_ACCOUNT_CHANGED", "ACCOUNT_UNRESOLVED"]},
    "09_ambiguous_dollar_symbol.pdf": {"expected_reasons": ["SOURCE_MISMATCH"]},
    "11_cold_start_new_matter.pdf": {"expected_decision": "NEEDS_REVIEW",
                                     "expected_reasons": ["FIRST_INVOICE_FOR_BENEFICIARY"]},
    "12_rate_spike_timekeeper.pdf": {"expected_decision": "ADVANCED_TO_APPROVAL", "expected_reasons": []},
    "14_low_quality_skewed_scan.pdf": {"expected_reasons": ["SOURCE_UNREADABLE"]},
}


def _clear_uploads() -> int:
    """The reset drops every invoice row, so earlier uploads are orphaned.
    Only files named by register_upload (<12 hex>_<name>.pdf) are removed."""
    upload_dir = get_settings().upload_dir
    if not upload_dir.is_dir():
        return 0
    stale = [p for p in upload_dir.iterdir() if p.is_file() and _UPLOAD_NAME.match(p.name)]
    for p in stale:
        p.unlink()
    return len(stale)


def register_samples(expected: list[dict], mode: str = "upload") -> dict[str, int]:
    """Register the generated samples as PENDING invoices: as plain uploads, or
    with InvoicePipeline output (``mode="pipeline"``)."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    if mode == "upload":
        return {e["file"]: register_upload(SAMPLES_DIR / e["file"], e["file"]) for e in expected}
    from cori.legacy.pipeline.schemas import PipelineSubmission
    from cori.legacy.samples.pipeline_payloads import payloads
    by_file = payloads()
    return {e["file"]: register_pipeline_submission(SAMPLES_DIR / e["file"],
                                                    PipelineSubmission.model_validate(by_file[e["file"]]), e["file"])
            for e in expected}


def simulate_gex_writes() -> dict[str, dict | None]:
    """What InvoicePipeline Stage 4 writes to GEX for each sample before it is sent
    to Cori (buffer rows, resolver keys, prep write-back), in the simulated tables."""
    from cori.legacy.db.gex.simulate import write_pipeline_results
    from cori.legacy.samples.pipeline_payloads import payloads
    return {f: write_pipeline_results(p, f) for f, p in payloads().items()}


def setup(register: bool = True, mode: str = "upload") -> dict:
    """Reset DB, seed history and the simulated GEX tables, regenerate sample PDFs,
    register them as PENDING."""
    from cori.legacy.db.gex.simulate import seed_gex
    migrate(reset=True)
    _clear_uploads()
    stats = seed()
    gex = seed_gex()
    gex["resolver"] = {f: (r or {}).get("decision") for f, r in simulate_gex_writes().items()}
    expected = generate(SAMPLES_DIR)
    registered = register_samples(expected, mode) if register else {}
    return {"seed": stats, "gex": gex, "samples": len(expected), "mode": mode, "registered": registered}


def load_expected(mode: str = "upload") -> list[dict]:
    expected = json.loads((SAMPLES_DIR / "expected_outcomes.json").read_text(encoding="utf-8"))
    if mode == "pipeline":
        expected = [{**e, **PIPELINE_EXPECTED_OVERRIDES.get(e["file"], {})} for e in expected]
    return expected


def compare_outcomes(expected: list[dict], actual_by_file: dict[str, dict]) -> list[dict]:
    rows = []
    for e in expected:
        act = actual_by_file.get(e["file"]) or {}
        codes = [r["code"] for r in act.get("reasons", [])]
        decision_ok = act.get("decision") == e["expected_decision"]
        reasons_ok = set(e["expected_reasons"]).issubset(codes)
        rows.append({"file": e["file"], "expected": e["expected_decision"], "actual": act.get("decision"),
                     "expected_reasons": e["expected_reasons"], "actual_reasons": codes,
                     "match": decision_ok and reasons_ok, "summary": act.get("summary")})
    return rows
