"""Cori's database: the only module that reads or writes it (SQLAlchemy 2 Core).

``CORI_DB_URL`` picks the database; the default is the SQLite mock at
``data/cori_mock.db``. The same tables run on PostgreSQL through psycopg 3
(``postgresql://user:pwd@host/cori?sslmode=require``, as Neon or Supabase
hand it out) and on Oracle through the oracledb dialect
(``oracle+oracledb://user:pwd@host:1521/?service_name=FREEPDB1``).

Two kinds of tables:

* reference tables (firms ... invoice_history_lines) stand in for IAS data.
  Cori only reads them; ``seed_reference`` is the one writer and is used by
  the seed script, never at runtime.
* ``cori_*`` tables are Cori's own output. Every runtime write goes through
  ``_insert`` / ``_update``, which refuse any other table.

Money is exact ``Decimal`` on every backend (TEXT in SQLite, NUMERIC in
PostgreSQL, NUMBER in Oracle). JSON columns are text (CLOB in Oracle) holding JSON.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Iterable

import sqlalchemy as sa
from sqlalchemy.engine import Engine
from sqlalchemy.types import TypeDecorator

from cori.config import ROOT

# Document lifecycle: UPLOADED -> PARSED -> EXTRACTED -> REVIEWED, or FAILED with an error.
# A FAILED document can be retried (FAILED -> UPLOADED) from its saved original.
UPLOADED, PARSED, EXTRACTED, REVIEWED, FAILED = "UPLOADED", "PARSED", "EXTRACTED", "REVIEWED", "FAILED"
_NEXT_STATUS = {
    UPLOADED: {PARSED, FAILED},
    PARSED: {EXTRACTED, FAILED},
    EXTRACTED: {REVIEWED, FAILED},
    REVIEWED: {REVIEWED, FAILED},  # Cori can be run again on a reviewed document
    FAILED: {UPLOADED},  # retry: the saved original is parsed again (reopen_document)
}


class StatusError(ValueError):
    """A document status change that the lifecycle does not allow."""


# ----------------------------------------------------------------------------
# column types
# ----------------------------------------------------------------------------
class Money(TypeDecorator):
    """Exact decimal: NUMBER on Oracle, TEXT on SQLite (which has no decimal type)."""
    impl = sa.Numeric(18, 4)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(sa.String(40))
        return dialect.type_descriptor(sa.Numeric(18, 4, asdecimal=True))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        value = value if isinstance(value, Decimal) else Decimal(str(value))
        return str(value) if dialect.name == "sqlite" else value

    def process_result_value(self, value, dialect):
        return None if value is None else Decimal(str(value))


def json_default(o: Any):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if hasattr(o, "model_dump"):
        return o.model_dump(mode="json")
    raise TypeError(f"not JSON serializable: {type(o)}")


class JsonText(TypeDecorator):
    """JSON stored as text (CLOB on Oracle)."""
    impl = sa.Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return None if value is None else json.dumps(value, default=json_default, ensure_ascii=False)

    def process_result_value(self, value, dialect):
        return None if value is None else json.loads(value)


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


# ----------------------------------------------------------------------------
# tables
# ----------------------------------------------------------------------------
metadata = sa.MetaData()


def _fk(column: str, target: str, **kw) -> sa.Column:
    return sa.Column(column, sa.Integer, sa.ForeignKey(target), **kw)


# --- reference tables (read-only to Cori) -----------------------------------
firms = sa.Table(
    "firms", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    sa.Column("name", sa.String(200), nullable=False))

attorneys = sa.Table(
    "attorneys", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _fk("firm_id", "firms.id", nullable=False),
    sa.Column("name", sa.String(200), nullable=False),
    sa.Column("email", sa.String(200), nullable=False))

clients = sa.Table(
    "clients", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _fk("firm_id", "firms.id", nullable=False),
    sa.Column("client_number", sa.String(40), nullable=False, unique=True),
    sa.Column("name", sa.String(200), nullable=False))

matters = sa.Table(
    "matters", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _fk("client_id", "clients.id", nullable=False),
    sa.Column("matter_number", sa.String(40), nullable=False, unique=True),
    sa.Column("description", sa.String(400)),
    sa.Column("matter_currency", sa.String(3), nullable=False),
    _fk("responsible_attorney_id", "attorneys.id", nullable=False),
    sa.Column("status", sa.String(20), nullable=False, server_default="OPEN"))

vendors = sa.Table(
    "vendors", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _fk("firm_id", "firms.id", nullable=False),
    sa.Column("name", sa.String(200), nullable=False),
    sa.Column("country", sa.String(2), nullable=False),
    sa.Column("default_currency", sa.String(3), nullable=False),
    sa.Column("status", sa.String(20), nullable=False, server_default="ACTIVE"))

vendor_bank_accounts = sa.Table(
    "vendor_bank_accounts", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _fk("vendor_id", "vendors.id", nullable=False),
    sa.Column("bank_name", sa.String(200)),
    sa.Column("iban", sa.String(34), nullable=False),
    sa.Column("swift", sa.String(11)),
    sa.Column("status", sa.String(20), nullable=False, server_default="ACTIVE"))

invoice_history = sa.Table(
    "invoice_history", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _fk("vendor_id", "vendors.id", nullable=False),
    sa.Column("invoice_number", sa.String(60), nullable=False),
    sa.Column("invoice_date", sa.Date, nullable=False),
    sa.Column("currency", sa.String(3), nullable=False),
    sa.Column("total_amount", Money, nullable=False),
    sa.Column("iban", sa.String(34)),
    sa.Column("status", sa.String(20), nullable=False, server_default="PAID"),
    sa.Index("ix_invoice_history_vendor", "vendor_id", "invoice_number"))

invoice_history_lines = sa.Table(
    "invoice_history_lines", metadata,
    sa.Column("id", sa.Integer, primary_key=True),
    _fk("invoice_id", "invoice_history.id", nullable=False, index=True),
    _fk("matter_id", "matters.id", nullable=False),
    sa.Column("amount", Money, nullable=False))

# --- Cori tables (the only tables Cori writes) ------------------------------
cori_documents = sa.Table(
    "cori_documents", metadata,
    sa.Column("id", sa.Integer, sa.Identity(), primary_key=True),
    _fk("firm_id", "firms.id", nullable=False),
    sa.Column("filename", sa.String(255), nullable=False),
    sa.Column("sha256", sa.String(64), nullable=False, unique=True),
    sa.Column("file_path", sa.String(500)),
    sa.Column("uploaded_at", sa.DateTime, nullable=False),
    sa.Column("status", sa.String(20), nullable=False),
    sa.Column("ocr_used", sa.Boolean),
    sa.Column("mean_confidence", sa.Float),
    sa.Column("parse_json", JsonText),
    sa.Column("extracted_json", JsonText),
    sa.Column("error", sa.Text))

cori_reviews = sa.Table(
    "cori_reviews", metadata,
    sa.Column("id", sa.Integer, sa.Identity(), primary_key=True),
    _fk("document_id", "cori_documents.id", nullable=False, index=True),
    sa.Column("run_at", sa.DateTime, nullable=False),
    _fk("vendor_id", "vendors.id"),
    sa.Column("decision", sa.String(20), nullable=False, index=True),
    sa.Column("risk_score", sa.Integer, nullable=False),
    sa.Column("confidence", sa.Float),
    sa.Column("reasons_json", JsonText),
    sa.Column("approvers_json", JsonText))

cori_flags = sa.Table(
    "cori_flags", metadata,
    sa.Column("id", sa.Integer, sa.Identity(), primary_key=True),
    _fk("review_id", "cori_reviews.id", nullable=False, index=True),
    sa.Column("agent", sa.String(40), nullable=False),
    sa.Column("code", sa.String(60), nullable=False),
    sa.Column("severity", sa.String(10), nullable=False),
    sa.Column("message", sa.Text, nullable=False))

cori_splits = sa.Table(
    "cori_splits", metadata,
    sa.Column("id", sa.Integer, sa.Identity(), primary_key=True),
    _fk("review_id", "cori_reviews.id", nullable=False, index=True),
    _fk("matter_id", "matters.id", nullable=False),
    sa.Column("share", Money, nullable=False),
    sa.Column("amount", Money),
    sa.Column("currency", sa.String(3)),
    sa.Column("matter_currency", sa.String(3)),
    sa.Column("fx_required", sa.Boolean),
    _fk("attorney_id", "attorneys.id"))

cori_feedback = sa.Table(
    "cori_feedback", metadata,
    sa.Column("id", sa.Integer, sa.Identity(), primary_key=True),
    _fk("review_id", "cori_reviews.id", nullable=False, index=True),
    sa.Column("field", sa.String(60), nullable=False),
    sa.Column("cori_value", sa.Text),
    sa.Column("ap_value", sa.Text),
    sa.Column("created_at", sa.DateTime, nullable=False))

cori_agent_runs = sa.Table(  # audit trail: one row per graph node per run
    "cori_agent_runs", metadata,
    sa.Column("id", sa.Integer, sa.Identity(), primary_key=True),
    sa.Column("run_id", sa.String(36), nullable=False, index=True),
    _fk("document_id", "cori_documents.id", index=True),
    sa.Column("agent", sa.String(40), nullable=False),
    sa.Column("model", sa.String(100)),
    sa.Column("prompt_version", sa.String(60)),
    sa.Column("status", sa.String(20), nullable=False),
    sa.Column("output_json", JsonText),
    sa.Column("error", sa.Text),
    sa.Column("started_at", sa.DateTime, nullable=False),
    sa.Column("finished_at", sa.DateTime))

REFERENCE_TABLES = (firms, attorneys, clients, matters, vendors, vendor_bank_accounts, invoice_history,
                    invoice_history_lines)  # insert order (parents first)
CORI_TABLES = frozenset(t.name for t in (cori_documents, cori_reviews, cori_flags, cori_splits, cori_feedback,
                                         cori_agent_runs))


# ----------------------------------------------------------------------------
# engine
# ----------------------------------------------------------------------------
_engine: Engine | None = None
_lock = threading.Lock()


def db_url() -> str:
    url = os.getenv("CORI_DB_URL", "").strip()
    for bare in ("postgres://", "postgresql://"):  # hosted Postgres URLs name no driver; use psycopg 3
        if url.startswith(bare):
            url = "postgresql+psycopg://" + url[len(bare):]
    return url or f"sqlite:///{(ROOT / 'data' / 'cori_mock.db').as_posix()}"


def _sqlite_pragmas(dbapi_conn, _record) -> None:
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.execute("PRAGMA journal_mode=WAL")
    cur.close()


def engine() -> Engine:
    global _engine
    with _lock:
        if _engine is None:
            url = sa.make_url(db_url())
            if url.get_backend_name() == "sqlite":
                if url.database and url.database != ":memory:":
                    os.makedirs(os.path.dirname(os.path.abspath(url.database)), exist_ok=True)
                _engine = sa.create_engine(url, connect_args={"check_same_thread": False, "timeout": 60})
                sa.event.listen(_engine, "connect", _sqlite_pragmas)
            elif url.get_backend_name() == "postgresql":
                # Hosted Postgres drops idle connections (Neon suspends its compute), and a transaction
                # pooler such as Supabase's port 6543 cannot hold prepared statements.
                _engine = sa.create_engine(url, pool_pre_ping=True, pool_recycle=300,
                                           connect_args={"prepare_threshold": None})
            else:
                _engine = sa.create_engine(url, pool_pre_ping=True)
        return _engine


def dispose() -> None:
    """Close pooled connections; the next call reconnects (and re-reads CORI_DB_URL)."""
    global _engine
    with _lock:
        if _engine is not None:
            _engine.dispose()
            _engine = None


def create_schema(reset: bool = False) -> None:
    if reset:
        metadata.drop_all(engine())
    metadata.create_all(engine())


def ping() -> bool:
    with engine().connect() as conn:
        conn.execute(sa.text("SELECT 1 FROM DUAL" if engine().dialect.name == "oracle" else "SELECT 1"))
    return True


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def _rows(result) -> list[dict]:
    return [dict(r._mapping) for r in result]


def _one(result) -> dict | None:
    row = result.first()
    return dict(row._mapping) if row else None


def _guard(table: sa.Table) -> None:
    if table.name not in CORI_TABLES:
        raise PermissionError(f"Cori does not write to reference table {table.name}")


def _insert(conn, table: sa.Table, row: dict) -> int:
    _guard(table)
    return conn.execute(sa.insert(table).values(**row).returning(table.c.id)).scalar_one()


def _update(conn, table: sa.Table, row_id: int, values: dict) -> None:
    _guard(table)
    conn.execute(sa.update(table).where(table.c.id == row_id).values(**values))


def normalize_invoice_number(value: str | None) -> str:
    """Compare invoice numbers without case, spaces or punctuation (AV-2026/0142 == av 2026 0142)."""
    return "".join(ch for ch in (value or "").upper() if ch.isalnum())


# ----------------------------------------------------------------------------
# reference data (read-only)
# ----------------------------------------------------------------------------
def get_firm(firm_id: int) -> dict | None:
    with engine().connect() as conn:
        return _one(conn.execute(sa.select(firms).where(firms.c.id == firm_id)))


def list_vendors(firm_id: int) -> list[dict]:
    with engine().connect() as conn:
        return _rows(conn.execute(sa.select(vendors).where(vendors.c.firm_id == firm_id).order_by(vendors.c.id)))


def get_vendor(vendor_id: int) -> dict | None:
    with engine().connect() as conn:
        return _one(conn.execute(sa.select(vendors).where(vendors.c.id == vendor_id)))


def vendor_bank_accounts_for(vendor_id: int, active_only: bool = True) -> list[dict]:
    q = sa.select(vendor_bank_accounts).where(vendor_bank_accounts.c.vendor_id == vendor_id)
    if active_only:
        q = q.where(vendor_bank_accounts.c.status == "ACTIVE")
    with engine().connect() as conn:
        return _rows(conn.execute(q.order_by(vendor_bank_accounts.c.id)))


def list_matters(firm_id: int) -> list[dict]:
    """The firm's matters with their client and responsible attorney."""
    q = (sa.select(matters, clients.c.client_number, clients.c.name.label("client_name"),
                   attorneys.c.name.label("attorney_name"), attorneys.c.email.label("attorney_email"))
         .join(clients, clients.c.id == matters.c.client_id)
         .join(attorneys, attorneys.c.id == matters.c.responsible_attorney_id)
         .where(clients.c.firm_id == firm_id).order_by(matters.c.id))
    with engine().connect() as conn:
        return _rows(conn.execute(q))


def get_attorneys(attorney_ids: Iterable[int]) -> list[dict]:
    ids = sorted(set(attorney_ids))
    if not ids:
        return []
    with engine().connect() as conn:
        return _rows(conn.execute(sa.select(attorneys).where(attorneys.c.id.in_(ids)).order_by(attorneys.c.id)))


def vendor_history(vendor_id: int) -> list[dict]:
    """The vendor's historical invoices, newest first, each with its matter lines."""
    with engine().connect() as conn:
        invoices = _rows(conn.execute(sa.select(invoice_history).where(invoice_history.c.vendor_id == vendor_id)
                                      .order_by(invoice_history.c.invoice_date.desc(), invoice_history.c.id)))
        lines = _rows(conn.execute(
            sa.select(invoice_history_lines)
            .join(invoice_history, invoice_history.c.id == invoice_history_lines.c.invoice_id)
            .where(invoice_history.c.vendor_id == vendor_id).order_by(invoice_history_lines.c.id)))
    by_invoice: dict[int, list[dict]] = {}
    for line in lines:
        by_invoice.setdefault(line["invoice_id"], []).append(line)
    for inv in invoices:
        inv["lines"] = by_invoice.get(inv["id"], [])
    return invoices


def seed_reference(rows_by_table: dict[str, list[dict]]) -> dict[str, int]:
    """Load reference data. Seed script only: the runtime never writes these tables."""
    by_name = {t.name: t for t in REFERENCE_TABLES}
    unknown = set(rows_by_table) - set(by_name)
    if unknown:
        raise ValueError(f"not reference tables: {', '.join(sorted(unknown))}")
    counts = {}
    with engine().begin() as conn:
        for table in REFERENCE_TABLES:
            rows = rows_by_table.get(table.name) or []
            if rows:
                conn.execute(sa.insert(table), rows)
            counts[table.name] = len(rows)
    return counts


# ----------------------------------------------------------------------------
# documents
# ----------------------------------------------------------------------------
def find_document_by_sha256(sha256: str) -> dict | None:
    with engine().connect() as conn:
        return _one(conn.execute(sa.select(cori_documents).where(cori_documents.c.sha256 == sha256)))


def insert_document(*, firm_id: int, filename: str, sha256: str, file_path: str | None = None) -> int:
    with engine().begin() as conn:
        return _insert(conn, cori_documents, {"firm_id": firm_id, "filename": filename, "sha256": sha256,
                                              "file_path": file_path, "uploaded_at": now(), "status": UPLOADED})


_DOCUMENT_FIELDS = {"file_path", "ocr_used", "mean_confidence", "parse_json", "extracted_json", "error"}


def update_document(document_id: int, *, status: str | None = None, **fields) -> None:
    """Set document fields and, optionally, move it to the next lifecycle status."""
    bad = set(fields) - _DOCUMENT_FIELDS
    if bad:
        raise ValueError(f"cannot update document fields: {', '.join(sorted(bad))}")
    with engine().begin() as conn:
        if status is not None:
            current = conn.execute(sa.select(cori_documents.c.status)
                                   .where(cori_documents.c.id == document_id)).scalar_one_or_none()
            if current is None:
                raise LookupError(f"document {document_id} not found")
            if status not in _NEXT_STATUS[current]:
                raise StatusError(f"document {document_id} cannot go from {current} to {status}")
            fields["status"] = status
        if fields:
            _update(conn, cori_documents, document_id, fields)


def fail_document(document_id: int, error: str) -> None:
    update_document(document_id, status=FAILED, error=error[:4000])


def reopen_document(document_id: int) -> None:
    """Send a FAILED document back to UPLOADED so it can be processed again; its error is cleared."""
    update_document(document_id, status=UPLOADED, error=None)


def get_document(document_id: int) -> dict | None:
    with engine().connect() as conn:
        return _one(conn.execute(sa.select(cori_documents).where(cori_documents.c.id == document_id)))


def list_documents(firm_id: int | None = None, status: str | None = None) -> list[dict]:
    """Documents without the bulky parse/extraction JSON, newest first."""
    cols = [c for c in cori_documents.c if c.name not in ("parse_json", "extracted_json")]
    q = sa.select(*cols).order_by(cori_documents.c.id.desc())
    if firm_id is not None:
        q = q.where(cori_documents.c.firm_id == firm_id)
    if status is not None:
        q = q.where(cori_documents.c.status == status)
    with engine().connect() as conn:
        return _rows(conn.execute(q))


# ----------------------------------------------------------------------------
# reviews
# ----------------------------------------------------------------------------
def save_review(*, document_id: int, vendor_id: int | None, decision: str, risk_score: int,
                confidence: float | None, reasons: list, approvers: list, flags: list[dict],
                splits: list[dict]) -> int:
    """Write the review, its flags and split lines, and mark the document REVIEWED, in one transaction."""
    with engine().begin() as conn:
        current = conn.execute(sa.select(cori_documents.c.status)
                               .where(cori_documents.c.id == document_id)).scalar_one_or_none()
        if current is None:
            raise LookupError(f"document {document_id} not found")
        if REVIEWED not in _NEXT_STATUS[current]:
            raise StatusError(f"document {document_id} is {current}; only extracted documents can be reviewed")
        review_id = _insert(conn, cori_reviews, {
            "document_id": document_id, "run_at": now(), "vendor_id": vendor_id, "decision": decision,
            "risk_score": risk_score, "confidence": confidence, "reasons_json": reasons,
            "approvers_json": approvers})
        for f in flags:
            _insert(conn, cori_flags, {"review_id": review_id, "agent": f["agent"], "code": f["code"],
                                       "severity": f["severity"], "message": f["message"]})
        for s in splits:
            _insert(conn, cori_splits, {"review_id": review_id, **{k: s.get(k) for k in (
                "matter_id", "share", "amount", "currency", "matter_currency", "fx_required", "attorney_id")}})
        _update(conn, cori_documents, document_id, {"status": REVIEWED})
    return review_id


def _review_children(conn, review: dict) -> dict:
    rid = review["id"]
    review["flags"] = _rows(conn.execute(sa.select(cori_flags).where(cori_flags.c.review_id == rid)
                                         .order_by(cori_flags.c.id)))
    review["splits"] = _rows(conn.execute(sa.select(cori_splits).where(cori_splits.c.review_id == rid)
                                          .order_by(cori_splits.c.id)))
    review["feedback"] = _rows(conn.execute(sa.select(cori_feedback).where(cori_feedback.c.review_id == rid)
                                            .order_by(cori_feedback.c.id)))
    return review


def get_review(review_id: int) -> dict | None:
    with engine().connect() as conn:
        review = _one(conn.execute(sa.select(cori_reviews).where(cori_reviews.c.id == review_id)))
        return _review_children(conn, review) if review else None


def latest_review(document_id: int) -> dict | None:
    with engine().connect() as conn:
        review = _one(conn.execute(sa.select(cori_reviews).where(cori_reviews.c.document_id == document_id)
                                   .order_by(cori_reviews.c.id.desc()).limit(1)))
        return _review_children(conn, review) if review else None


def list_reviews(decision: str | None = None) -> list[dict]:
    """The latest review per document (the review queue), newest first, with the file name."""
    latest = (sa.select(sa.func.max(cori_reviews.c.id)).group_by(cori_reviews.c.document_id)).scalar_subquery()
    q = (sa.select(cori_reviews, cori_documents.c.filename, cori_documents.c.firm_id, cori_documents.c.ocr_used)
         .join(cori_documents, cori_documents.c.id == cori_reviews.c.document_id)
         .where(cori_reviews.c.id.in_(latest)).order_by(cori_reviews.c.id.desc()))
    if decision is not None:
        q = q.where(cori_reviews.c.decision == decision)
    with engine().connect() as conn:
        return _rows(conn.execute(q))


def reviewed_invoice_numbers(vendor_id: int, exclude_document_id: int | None = None) -> list[dict]:
    """Invoice numbers Cori already reviewed for this vendor (latest review per document).
    Lets the duplicate check catch an invoice sent to Cori twice as two different files."""
    latest = (sa.select(sa.func.max(cori_reviews.c.id)).group_by(cori_reviews.c.document_id)).scalar_subquery()
    q = (sa.select(cori_reviews.c.id.label("review_id"), cori_reviews.c.run_at, cori_documents.c.id.label("document_id"),
                   cori_documents.c.filename, cori_documents.c.extracted_json)
         .join(cori_documents, cori_documents.c.id == cori_reviews.c.document_id)
         .where(cori_reviews.c.id.in_(latest), cori_reviews.c.vendor_id == vendor_id))
    if exclude_document_id is not None:
        q = q.where(cori_documents.c.id != exclude_document_id)
    with engine().connect() as conn:
        rows = _rows(conn.execute(q))
    out = []
    for r in rows:
        number = ((r.pop("extracted_json") or {}).get("invoice_number") or {}).get("value")
        if number:
            out.append({**r, "invoice_number": number})
    return out


def insert_feedback(review_id: int, corrections: list[dict]) -> list[int]:
    """AP corrections: each {field, cori_value, ap_value}."""
    with engine().begin() as conn:
        if conn.execute(sa.select(cori_reviews.c.id).where(cori_reviews.c.id == review_id)).first() is None:
            raise LookupError(f"review {review_id} not found")
        created = now()
        return [_insert(conn, cori_feedback, {"review_id": review_id, "field": c["field"],
                                              "cori_value": c.get("cori_value"), "ap_value": c.get("ap_value"),
                                              "created_at": created})
                for c in corrections]


# ----------------------------------------------------------------------------
# audit trail
# ----------------------------------------------------------------------------
def log_agent_run(*, run_id: str, document_id: int | None, agent: str, status: str, started_at: datetime,
                  finished_at: datetime | None = None, model: str | None = None,
                  prompt_version: str | None = None, output: Any = None, error: str | None = None) -> int:
    with engine().begin() as conn:
        return _insert(conn, cori_agent_runs, {
            "run_id": run_id, "document_id": document_id, "agent": agent, "model": model,
            "prompt_version": prompt_version, "status": status, "output_json": output,
            "error": error[:4000] if error else None, "started_at": started_at,
            "finished_at": finished_at or now()})


def agent_runs(document_id: int, run_id: str | None = None) -> list[dict]:
    q = sa.select(cori_agent_runs).where(cori_agent_runs.c.document_id == document_id)
    if run_id is not None:
        q = q.where(cori_agent_runs.c.run_id == run_id)
    with engine().connect() as conn:
        return _rows(conn.execute(q.order_by(cori_agent_runs.c.id)))


# ----------------------------------------------------------------------------
# console (read-only overviews for the React console and Cori's chat tools)
# ----------------------------------------------------------------------------
def list_firms() -> list[dict]:
    with engine().connect() as conn:
        return _rows(conn.execute(sa.select(firms).order_by(firms.c.id)))


def document_status_counts() -> dict[str, int]:
    q = sa.select(cori_documents.c.status, sa.func.count()).group_by(cori_documents.c.status)
    with engine().connect() as conn:
        return {status: n for status, n in conn.execute(q)}


def latest_flag_counts() -> list[dict]:
    """Flags on the latest review of each document, counted by agent and severity."""
    latest = (sa.select(sa.func.max(cori_reviews.c.id)).group_by(cori_reviews.c.document_id)).scalar_subquery()
    q = (sa.select(cori_flags.c.agent, cori_flags.c.severity, sa.func.count().label("count"))
         .where(cori_flags.c.review_id.in_(latest)).group_by(cori_flags.c.agent, cori_flags.c.severity))
    with engine().connect() as conn:
        return _rows(conn.execute(q))


_RUN_SUMMARY_COLS = [c for c in cori_agent_runs.c if c.name != "output_json"]


def recent_agent_runs(limit: int = 100, after_id: int | None = None) -> list[dict]:
    """Agent runs across all documents, newest first, without their output, with the document's file name."""
    q = (sa.select(*_RUN_SUMMARY_COLS, cori_documents.c.filename)
         .select_from(cori_agent_runs.outerjoin(cori_documents, cori_documents.c.id == cori_agent_runs.c.document_id))
         .order_by(cori_agent_runs.c.id.desc()).limit(limit))
    if after_id is not None:
        q = q.where(cori_agent_runs.c.id > after_id)
    with engine().connect() as conn:
        return _rows(conn.execute(q))


def agent_run_stats() -> list[dict]:
    """Per agent: how many runs ended OK or ERROR, and when it last ran."""
    q = (sa.select(cori_agent_runs.c.agent, cori_agent_runs.c.status, sa.func.count().label("count"),
                   sa.func.max(cori_agent_runs.c.finished_at).label("last_finished_at"),
                   sa.func.max(cori_agent_runs.c.id).label("last_id"))
         .group_by(cori_agent_runs.c.agent, cori_agent_runs.c.status))
    with engine().connect() as conn:
        return _rows(conn.execute(q))


def runs_by_run_id(run_id: str) -> list[dict]:
    """Every agent row of one run (an upload, or one "Send to Cori" batch), in the order they finished."""
    q = (sa.select(cori_agent_runs, cori_documents.c.filename)
         .select_from(cori_agent_runs.outerjoin(cori_documents, cori_documents.c.id == cori_agent_runs.c.document_id))
         .where(cori_agent_runs.c.run_id == run_id).order_by(cori_agent_runs.c.id))
    with engine().connect() as conn:
        return _rows(conn.execute(q))


def recent_runs(limit: int = 30) -> list[dict]:
    """Runs (grouped by run_id), newest first: when, how many documents, how many agent errors."""
    r = cori_agent_runs
    q = (sa.select(r.c.run_id, sa.func.min(r.c.started_at).label("started_at"),
                   sa.func.max(r.c.finished_at).label("finished_at"), sa.func.max(r.c.id).label("last_id"),
                   sa.func.count(sa.distinct(r.c.document_id)).label("documents"),
                   sa.func.count().label("steps"),
                   sa.func.sum(sa.case((r.c.status == "ERROR", 1), else_=0)).label("errors"))
         .group_by(r.c.run_id).order_by(sa.func.max(r.c.id).desc()).limit(limit))
    with engine().connect() as conn:
        return _rows(conn.execute(q))


def documents_with_extraction(firm_id: int | None = None) -> list[dict]:
    """Documents with their extracted fields (no parse output), newest first; for searching."""
    cols = [c for c in cori_documents.c if c.name != "parse_json"]
    q = sa.select(*cols).order_by(cori_documents.c.id.desc())
    if firm_id is not None:
        q = q.where(cori_documents.c.firm_id == firm_id)
    with engine().connect() as conn:
        return _rows(conn.execute(q))


def agent_runs_by_ids(ids: Iterable[int]) -> list[dict]:
    ids = sorted({i for i in ids if i is not None})
    if not ids:
        return []
    with engine().connect() as conn:
        return _rows(conn.execute(sa.select(*_RUN_SUMMARY_COLS).where(cori_agent_runs.c.id.in_(ids))))
