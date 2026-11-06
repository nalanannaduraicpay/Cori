"""Create the mock database (data/cori_mock.db, or CORI_DB_URL) and load the
fictional reference data: 1 firm, 3 attorneys, 3 clients, 5 matters,
4 foreign-counsel vendors and 18 paid invoices per vendor.

Drops and recreates every table, including Cori's own cori_* tables.

    python scripts/seed_mock_db.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cori.db import store  # noqa: E402
from cori.mockdata.reference import seed  # noqa: E402

if __name__ == "__main__":
    counts = seed()
    print(json.dumps(counts, indent=2))
    print(f"\nSeeded {store.db_url()}")
