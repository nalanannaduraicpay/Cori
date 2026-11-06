"""Generate the six test invoice PDFs (one per decision path) and expected.json.
Dates are relative to today, so regenerate them after seeding.

    python scripts/make_test_invoices.py                  # -> data/test_invoices/
    python scripts/make_test_invoices.py --out some/dir
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cori.mockdata.invoices import generate  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "test_invoices")
    args = ap.parse_args()
    for row in generate(args.out):
        print(f"{row['case']}  {row['file']:<36} {row['expected_decision']:<13} {row['expected_severity'] or ''}")
    print(f"\nWrote {args.out}")
