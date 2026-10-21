"""Demo setup helpers used by scripts/setup_demo.py and scripts/run_demo.py."""
from __future__ import annotations

import json
import logging
import re

from cori.config import ROOT, get_settings
from cori.db.migrate import migrate
from cori.db.seed import seed
from cori.samples.generate import generate
from cori.service import register_pipeline_submission, register_upload

log = logging.getLogger(__name__)
SAMPLES_DIR = ROOT / "sample_invoices"
_UPLOAD_NAME = re.compile(r"^[0-9a-f]{12}_[A-Za-z0-9._-]+\.pdf$")
MODES = ("upload", "pipeline")
# Where sending the samples with InvoicePipeline output changes the expected reasons.
# 09: Stage 3 must return an ISO code, so it reports USD for a bare "$"; Cori's own read
# sees only "$", so the cross-check also flags the guess as a critical currency disagreement.
PIPELINE_EXPECTED_OVERRIDES = {
    "09_ambiguous_dollar_symbol.pdf": {"expected_reasons": ["CONSENSUS_CRITICAL_DISAGREEMENT", "CURRENCY_AMBIGUOUS"]},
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
    from cori.pipeline.schemas import PipelineSubmission
    from cori.samples.pipeline_payloads import payloads
    by_file = payloads()
    return {e["file"]: register_pipeline_submission(SAMPLES_DIR / e["file"],
                                                    PipelineSubmission.model_validate(by_file[e["file"]]), e["file"])
            for e in expected}


def setup(register: bool = True, mode: str = "upload") -> dict:
    """Reset DB, seed history, regenerate sample PDFs, register them as PENDING."""
    migrate(reset=True)
    _clear_uploads()
    stats = seed()
    expected = generate(SAMPLES_DIR)
    registered = register_samples(expected, mode) if register else {}
    return {"seed": stats, "samples": len(expected), "mode": mode, "registered": registered}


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
