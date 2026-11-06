"""Measure extraction quality on real invoices.

Put invoices (PDF, JPEG, PNG or TIFF) in samples/real/ (git-ignored, so client
data is never committed) next to a hand-written ``<same name>.expected.json``:

    samples/real/Cowan Test OCR.pdf
    samples/real/Cowan Test OCR.expected.json   {"invoice_number": "250832918", ...}

then run, with the Azure keys in .env:

    python scripts/eval_extraction.py              # every invoice in samples/real/
    python scripts/eval_extraction.py --synthetic  # also the generated cover-email scan fixture
    python scripts/eval_extraction.py path/to/one.pdf

For each invoice it runs the configured extractors exactly as a batch would
(same OCR, prompts, models and consensus) and prints a per-field table.
No database is touched. Exit code 1 if any consensus field is wrong.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cori.legacy.agents.extractors import run_extractor  # noqa: E402
from cori.config import ROOT, get_settings  # noqa: E402
from cori.legacy.consensus.compare import compare  # noqa: E402
from cori.legacy.evaluation import score  # noqa: E402
from cori.legacy.pdf import image_kind, image_to_pdf, load_document  # noqa: E402

REAL_DIR = ROOT / "samples" / "real"
SUFFIXES = {".pdf", ".jpg", ".jpeg", ".png", ".tif", ".tiff"}


def _as_pdf(path: Path, tmp: Path) -> Path:
    data = path.read_bytes()
    if not image_kind(data):
        return path
    out = tmp / f"{path.stem}.pdf"
    out.write_bytes(image_to_pdf(data))
    return out


def _cases(args, tmp: Path) -> list[tuple[Path, dict]]:
    cases = []
    paths = [Path(p) for p in args.files] or sorted(p for p in REAL_DIR.glob("*") if p.suffix.lower() in SUFFIXES)
    for p in paths:
        exp_path = p.with_name(p.stem + ".expected.json")
        if not exp_path.exists():
            print(f"skip {p.name}: no {exp_path.name}")
            continue
        cases.append((p, json.loads(exp_path.read_text(encoding="utf-8"))))
    if args.synthetic:
        from cori.legacy.samples import scanned_cover
        cases.append((scanned_cover.write(tmp), scanned_cover.EXPECTED))
    return cases


def _show(v) -> str:
    if v is None:
        return "-"
    if isinstance(v, list):
        return ", ".join(str(x) for x in v) or "-"
    return str(v)


def evaluate(path: Path, expected: dict, tmp: Path) -> bool:
    settings = get_settings()
    extractors = settings.enabled_extractors()
    doc = load_document(str(_as_pdf(path, tmp)), any(c.method == "vision" for c in extractors.values()),
                        settings.pdf.render_dpi, settings.pdf.max_pages,
                        ocr=any(c.method == "ocr" for c in extractors.values()))
    print(f"\n=== {path.name}  ({doc.page_count} pages, text via {doc.text_source}, {len(doc.text)} chars)")
    for note in doc.notes:
        print(f"    note: {note}")
    results = [run_extractor(name, cfg, doc) for name, cfg in extractors.items()]
    cons = compare(sorted(results, key=lambda r: r.name), settings.consensus)

    columns = [(r.name, r.normalized if r.status == "ok" else None) for r in results]
    columns.append(("consensus", cons.agreed))
    for r in results:
        if r.status != "ok":
            print(f"    {r.name} FAILED: {r.error}")
    scored = {name: {s.field: s for s in score(n, expected)} for name, n in columns}

    fw = max(len(f) for f in expected)
    cw = 30
    print(f"{'field':<{fw}}  {'expected':<{cw}}" + "".join(f"  {name:<{cw}}" for name, _ in columns))
    for field in expected:
        if field.startswith("_"):
            continue
        row = f"{field:<{fw}}  {_show(expected[field])[:cw]:<{cw}}"
        for name, _ in columns:
            s = scored[name][field]
            row += f"  {('ok ' if s.ok else 'XX ') + _show(s.actual)[:cw - 3]:<{cw}}"
        print(row)
    totals = "  ".join(f"{name}: {sum(s.ok for s in scored[name].values())}/{len(scored[name])}" for name, _ in columns)
    print(f"correct fields -> {totals}")
    print(f"consensus {'PASSED' if cons.passed else 'FAILED'}"
          + "".join(f"\n    - {d.field}: {d.resolution} {d.values}" for d in cons.disagreements if d.critical)
          + "".join(f"\n    - {n}" for n in cons.notes))
    return all(s.ok for s in scored["consensus"].values())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", nargs="*", help="invoices to evaluate (default: everything in samples/real/)")
    ap.add_argument("--synthetic", action="store_true", help="also evaluate the generated cover-email scan")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    s = get_settings()
    print(f"LLM_PROVIDER={s.llm_provider}; extractors: "
          + ", ".join(f"{n} ({c.method}, {c.prompt})" for n, c in s.enabled_extractors().items()))
    with tempfile.TemporaryDirectory() as tmp:
        cases = _cases(args, Path(tmp))
        if not cases:
            print(f"Nothing to evaluate. Add invoices and .expected.json files to {REAL_DIR} or pass --synthetic.")
            return 1
        ok = [evaluate(p, exp, Path(tmp)) for p, exp in cases]
    print(f"\n{sum(ok)}/{len(ok)} invoices fully correct after consensus.")
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
