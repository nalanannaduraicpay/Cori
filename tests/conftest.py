"""Shared fixtures. The pre-Chrome-River tests live in tests/legacy and only
run when CORI_LEGACY_TESTS=1 (they exercise cori/legacy)."""
from __future__ import annotations

import os
from dataclasses import dataclass

import pytest

collect_ignore = [] if os.getenv("CORI_LEGACY_TESTS") == "1" else ["legacy"]


@dataclass
class Item:
    """Stand-in for a LiteParse TextItem."""
    text: str
    x: float
    y: float
    width: float = 50.0
    height: float = 8.0
    confidence: float | None = None


@pytest.fixture
def mock_db(tmp_path, monkeypatch):
    """A fresh SQLite mock database seeded with the fictional reference data, the
    mock extraction model, and uploads under tmp_path."""
    from cori.db import store
    from cori.mockdata.reference import seed

    monkeypatch.setenv("CORI_DB_URL", f"sqlite:///{(tmp_path / 'cori.db').as_posix()}")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    store.dispose()
    seed()
    yield store
    store.dispose()


@pytest.fixture(scope="session")
def parser():
    """In-process LiteParse (no worker pool) shared by the tests; always Tesseract, whatever .env says."""
    from cori.config import ParserConfig
    from cori.parsing.parser import DocumentParser

    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("CORI_OCR_ENGINE", raising=False)
        p = DocumentParser(ParserConfig(pool_size=0, ocr_pool_size=0))
    yield p
    p.close()


def field(value, confidence=0.95, line=None):
    return {"value": value, "confidence": confidence, "source_line": line, "raw": value}


def make_record(**overrides) -> dict:
    """An extracted_json record for a clean EUR invoice from the German test vendor."""
    record = {
        "vendor_name": field("Achterberg Voss Rechtsanwälte PartG mbB", line=1),
        "invoice_number": field("AV-INV-0300", line=6),
        "invoice_date": field(None),
        "currency": field("EUR", line=9),
        "your_ref": field(None, 0.0),
        "subtotal": field("1000.00", line=14),
        "tax": field("0.00", line=15),
        "total": field("1000.00", line=16),
        "iban": field("DE67999900010412345678", line=19),
        "swift": field("RWPBDEF0", line=20),
        "line_items": [{"description": "Advice", "matter_ref": None, "amount": "600.00", "confidence": 0.95,
                        "source_line": 12},
                       {"description": "Drafting", "matter_ref": None, "amount": "400.00", "confidence": 0.95,
                        "source_line": 13}],
    }
    for k, v in overrides.items():
        record[k] = v if isinstance(v, (dict, list)) else field(v)
    return record
