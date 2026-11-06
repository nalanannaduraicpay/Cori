"""Reset the database, seed history, generate sample PDFs and register them
as PENDING invoices so they appear in the demo UI.

    python scripts/setup_demo.py
    python scripts/setup_demo.py --pipeline   # register them with InvoicePipeline output
"""
from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cori.legacy.demo import setup  # noqa: E402

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    result = setup(register=True, mode="pipeline" if "--pipeline" in sys.argv[1:] else "upload")
    print(json.dumps(result, indent=2))
    print("\nStart the API with:  uvicorn cori.legacy.api.main:app --port 8000   then open http://localhost:8000")
