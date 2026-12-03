# Cori: the Chrome River invoice workflow, end to end

Cori takes a foreign counsel invoice from raw PDF to a routing decision for IAS law firms, replacing the Emburse Chrome River invoice workflow:

| Chrome River step | Cori |
|---|---|
| CAPTURE (OCR) | LiteParse reads the PDF; OCR (Tesseract, or Azure Document Intelligence with `CORI_OCR_ENGINE=azure`) runs only when a page needs it |
| Field entry and verification | Extraction agent (Claude) + verification agent |
| Coding (GL, client, matter) | Split agent |
| Business rules, duplicate alerts | Verification agent + anomaly agent |
| Approval routing | Decide step + the responsible attorneys as approvers |

Each invoice ends as **AUTO_APPROVE** (straight to the attorney approvers) or **AP_REVIEW** (an AP clerk looks first, with every reason in plain English). Cori never releases a payment.

All data in this repository is fictional: the firm, people, vendors, banks and IBANs are invented (the IBANs pass mod-97, the BICs use SWIFT's reserved test format, e-mails use `.example`).

---

## Status

Verified 2026-11-06 on Windows 11, Python 3.12, SQLite mock database, LiteParse 2.18.0 with Tesseract `eng`:

| Check | Result |
|---|---|
| `pytest` | 150 passed, 7 skipped (unit, agents, store, console, end-to-end through the API; the skips need a live Postgres or Azure resource). Re-run 2026-12-03 |
| The six test invoices through the running server (HTTP) | 6/6 as expected (table below) |
| Legacy suite (`CORI_LEGACY_TESTS=1 pytest tests/legacy`) | 240 passed, 22 skipped |
| Live Claude extraction | **Not run yet**: no API key was set, so extraction used the offline mock reader. The Claude call is covered by a unit test with a fake client. |
| Oracle 26ai | **Not run.** The schema compiles for Oracle; see [Database](#database). |

| # | Invoice | Decision | Why |
|---|---|---|---|
| 1 | Clean, known vendor | AUTO_APPROVE | no flags; split 60/40 from history (17 of 18 past invoices) |
| 2 | Changed bank details | AP_REVIEW, high | IBAN not on file, SWIFT changed, "new bank details" note |
| 3 | Duplicate invoice number | AP_REVIEW, high | number already paid |
| 4 | 3.5x the vendor median, matter refs on lines | AP_REVIEW, medium | amount spike; split by line amounts |
| 5 | Unknown vendor | AP_REVIEW, high | new vendor; split 100% from Your Ref |
| 6 | Image-only scan of a clean invoice | AP_REVIEW, medium | OCR ran; IBAN read at 84.6% and SWIFT at 48% confidence, below 85% |

Case 6 follows the agreed rule: a scan auto-approves unless an OCR'd field is under 85% confidence, and then the only reasons are low-confidence ones.

---

## Quick start

```powershell
py -3.12 -m venv .venv
.venv\Scripts\pip install -r requirements.txt      # or requirements-lock.txt for exact versions
copy .env.example .env                             # add ANTHROPIC_API_KEY (or set LLM_PROVIDER=mock)
.venv\Scripts\python scripts\seed_mock_db.py       # fictional firm, matters, vendors, 72 paid invoices
.venv\Scripts\python scripts\make_test_invoices.py # six test PDFs + expected.json in data\test_invoices
.venv\Scripts\uvicorn cori.api.main:app --port 8000
```

Open http://localhost:8000:

1. **Upload**: choose the PDFs in `data\test_invoices`. Each is parsed (OCR only where needed) and read by the extraction agent.
2. Tick them and click **Send to Cori**.
3. **Review queue**: decision, risk, confidence and the top reason. Click a row to see every flag, the matter split with FX and approvers, each field with its confidence and the line it was read from, and the page image. AP corrections are saved with **Correct Cori**.

The seed data is dated relative to today, so re-run both scripts if the invoices are more than a few days old (otherwise case 1 may start to look like a duplicate amount, and so on).

**API key**: put it in `.env` as `ANTHROPIC_API_KEY=...` with `LLM_PROVIDER=anthropic`. Without a key, set `LLM_PROVIDER=mock`: an offline reader that understands the test invoices' labels (it cannot read arbitrary layouts). A document that failed because the key was missing can be retried from the UI (or `POST /documents/{id}/retry`, or by uploading the same file again) after adding the key.

---

## Cori Console (React)

`web/` is a React app for watching the agents and talking to Cori:

* **Chat with Cori**: Cori (Claude, `chat` in `config.yaml`) answers questions about documents, reviews, failures and the agents. It uses read-only tools over the database (`cori/console/tools.py`), and every lookup it makes shows as a chip you can open to see the exact data. It can *propose* "Send to Cori" or a retry. Nothing runs until you click **Confirm**, and the outcome is passed back to Cori. It never approves or pays anything. Chat needs `ANTHROPIC_API_KEY` in `.env`; the rest of the console works without it.
* **Agent map**: Cori and every agent or step, laid out from the compiled LangGraph review graph plus the two upload steps. Each box shows its run count, failures and when it last ran (from `cori_agent_runs`), and the flags it raised on current reviews. Click a box for its rules with today's thresholds from `config.yaml`.
* **Run replay**: pick a run under Activity. The map then shows which agents ran, failed or found something in that run, and what each one produced.
* **Documents**: upload, Send to Cori, retry, and a drawer per document with the review, the split, the fields read and the full agent trace.
* Views can be linked: `#run=<id>&node=<agent>&doc=<id>`.

Run it on one port (the API serves the built app):

```powershell
cd web; npm install; npm run build; cd ..
.venv\Scripts\uvicorn cori.api.main:app --port 8000
# open http://localhost:8000/console
```

For development with hot reload, run the API as above and `npm run dev` in `web/`, then open http://localhost:5173 (Vite proxies the API on port 8000).

The console polls every 3 s. Times come from the audit table, which stores them to the second, so short steps show as "< 1 s". Chat conversations are kept in the server's memory and are lost when it restarts.

---

## Testing

```powershell
.venv\Scripts\python -m pytest                    # everything, about 20 s, no API calls
.venv\Scripts\python -m pytest -m "not ocr"       # skip the scanned-invoice test (no Tesseract data)
$env:CORI_LEGACY_TESTS=1; .venv\Scripts\python -m pytest tests\legacy   # the pre-Chrome-River code
```

| File | Covers |
|---|---|
| `tests/test_rules.py` | amounts `1,234.56` / `1.234,56` / `1 234,56` (incl. no-break spaces), IBAN mod-97 and length, masking, arithmetic checks |
| `tests/test_lines.py` | grouping LiteParse items into lines (y tolerance, x order, `None` confidence = 1.0, spans) |
| `tests/test_extraction.py` | value normalization, confidence from the value's own OCR span, cap, wrong-line recovery, the mock reader, the Claude call (structured output, fallbacks, no `temperature`, refusal) |
| `tests/test_agents.py` | each agent on fixture records: verify, anomaly, split, decide |
| `tests/test_store.py` | reference tables are read-only to Cori, the status lifecycle, retry, duplicates, reviews |
| `tests/test_end_to_end.py` | the six PDFs through the API: upload, Send to Cori, queue, duplicate upload, re-run, feedback, audit trail, retry |
| `tests/test_console.py` | the console against what really ran (map nodes = agents in the audit table, review edges = the LangGraph graph, counts and flags = the database), Cori's tools, the chat loop with a fake Claude client, proposals only running on Confirm |

To check extraction on your own invoices with Claude, upload them in the UI (fictional or properly authorized documents only) and compare the "Fields read" table with the PDF.

---

## How it works

```
POST /documents ──► hash (exact duplicates rejected) ──► LiteParse ──► extraction agent ──► EXTRACTED
                    UPLOADED                              PARSED        (Claude / mock)

POST /cori/run ──► load_document ─► resolve_vendor ─┬─► verify  ─┬─► decide ─► save ──► REVIEWED
                                                    ├─► anomaly ─┤
                                                    └─► split   ─┘
```

### 1. Parsing (`cori/parsing`)

* One long-lived parser per process, with LiteParse worker pools (`pool_size` = CPUs - 1 for text, half that for OCR) and a hard 30 s `parse_timeout`; a parse that runs over is killed and the document is **FAILED**. `warm_up()` runs at startup and `close()` at shutdown.
* Uploads are parsed from bytes; the original is saved afterwards (also when parsing fails) under `uploads/documents/<id>/`.
* **OCR routing**: `is_complex()` first. If no page needs OCR the text-layer parser runs; otherwise the OCR parser. Each page's verdict and reasons (`scanned`, `sparse-text`, ...) are stored in `parse_json`. LiteParse keeps native text where a page has it, so `ocr_used` is true only when OCR actually produced text; those pages get a PNG screenshot for the reviewer.
* **Lines**: text items within 4 pt vertically form a line, sorted left to right and joined with two spaces. Each item keeps a `(start, end, confidence)` span; native text has confidence 1.0.

### 2. Extraction (`cori/agents/extraction.py`, prompt `cori/prompts/extractor_lines.v1.md`)

Claude (`claude-opus-5-5`, effort `medium`, structured output against a Pydantic schema, server-side refusal fallback) receives the numbered lines and returns each field as printed with the number of its line. Code then:

* normalizes: ISO date (day first for non-US vendors), ISO currency, Decimal amounts in any of the three number formats, compact IBAN/SWIFT;
* scores each field with the LiteParse confidence of the items on its line that hold the value, capped at 0.95; a value the model placed on the wrong line is found on the right one; a value printed nowhere scores 0.5;
* runs the self-checks (IBAN mod-97, lines = subtotal, subtotal + tax = total) and stores them with the fields.

Each stored field is `{"value", "confidence", "source_line", "raw"}` in `cori_documents.extracted_json`.

### 3. Review graph (`cori/graph/build_graph.py`)

LangGraph: a batch graph fans out one review per document (`Send`, bounded by `max_concurrent_invoices`); the review graph runs `verify`, `anomaly` and `split` in parallel and merges their flags with a list reducer. It reads only what upload stored, never re-parses and never calls an LLM, so a review is deterministic and can be re-run. Every node writes a `cori_agent_runs` row (`GET /documents/{id}/runs`).

| Agent | Rule | Severity |
|---|---|---|
| resolve_vendor | fuzzy name match against the vendor master (score >= 0.85) | - |
| verify | required field missing (vendor, number, date, currency, total, IBAN) | high |
| | a field read with confidence < 0.85 | medium |
| | lines do not add up / subtotal + tax != total | high |
| | IBAN fails its checksum | high |
| | currency differs from the vendor's default | medium |
| | dated in the future / older than 180 days | medium / low |
| | text addressed to AI systems in the invoice | high |
| anomaly | vendor not in the vendor master | high |
| | IBAN not on file for the vendor (IBANs masked in messages) | high |
| | SWIFT/BIC differs from the one on file | medium |
| | invoice number already paid, or already sent to Cori | high |
| | same amount billed within 45 days | medium |
| | total above 3x the vendor's median | medium |
| | the invoice announces new bank details | medium |
| split | 1. matter refs on the lines: by line amounts; 2. Your Ref names a matter: 100%; 3. the vendor's most common historical split (confidence = share of past invoices that used it, medium flag below 0.80); 4. otherwise a medium flag and AP codes it. Each line carries the matter currency, whether FX is needed, and the responsible attorney. | medium |
| decide | risk = high 50 + medium 20 + low 5 per flag, capped at 100; confidence = the lowest of the required fields' confidence and the split confidence; **AUTO_APPROVE** only with no high or medium flag and confidence >= 0.90, else **AP_REVIEW** with reasons high -> low; approvers = the split's attorneys | - |

Every threshold is in `config.yaml` (`parser`, `extraction`, `review`).

---

## OCR offline

LiteParse runs Tesseract in-process. On first OCR it downloads `eng.traineddata` (tessdata_best) to `%APPDATA%\tesseract-rs\tessdata`. On a machine without internet access (or behind a proxy that blocks GitHub):

1. On a connected machine, download `eng.traineddata` from https://github.com/tesseract-ocr/tessdata_best (add e.g. `deu.traineddata`, `fra.traineddata` for other languages).
2. Copy the files to a folder on the server, e.g. `C:\tessdata`.
3. In `.env`: `TESSDATA_PREFIX=C:\tessdata` and, for several languages, `CORI_OCR_LANGUAGE=eng+deu+fra`.

Alternatively `CORI_OCR_SERVER_URL` points LiteParse at an HTTP OCR server instead of the built-in Tesseract.

## OCR with Azure Document Intelligence

`parser.ocr_engine` in `config.yaml` (or `CORI_OCR_ENGINE` in `.env`) picks the engine: `tesseract` (default) or `azure`. With `azure`, LiteParse still reads every text layer for free; only the pages that need OCR go to Document Intelligence's `prebuilt-read` model (`cori/parsing/azure_ocr.py`). A page flagged only `sparse-text` that has native text keeps its text layer, so a digital invoice never costs an Azure call. Azure's words come back with their confidence, so the 85% field rule works as with Tesseract; `parse_json.engine` and each page's `ocr_engine` record which engine read it. Claude (the Anthropic key) never does OCR: it reads the numbered lines and extracts the fields.

1. Azure portal → **Create a resource** → **Document Intelligence**. Pick a subscription, resource group, region and pricing tier: **F0** is free (500 pages a month, only the first 2 pages of each document), **S0** is pay as you go (`prebuilt-read` about $1.50 per 1,000 pages).
2. Open the resource → **Keys and Endpoint**, and put the endpoint and KEY 1 in `.env`:
   ```
   AZURE_DOCINTEL_ENDPOINT=https://<resource-name>.cognitiveservices.azure.com/
   AZURE_DOCINTEL_KEY=<key 1>
   CORI_OCR_ENGINE=azure
   ```
3. Restart the API. It refuses to start with `CORI_OCR_ENGINE=azure` and no keys. An Azure error or a call slower than `parse_timeout` marks the document **FAILED** with the reason, and it can be retried.
4. Check it: `pytest -m docintel` reads the scanned test invoice through the real service.

If the resource shows no keys, the tenant has disabled key authentication; an admin has to allow it (Cori does not use Entra ID sign-in yet).

---

## Database

`cori/db/store.py` is the only module that touches the database (SQLAlchemy). It defaults to SQLite at `data/cori_mock.db`. `CORI_DB_URL` points it at PostgreSQL (psycopg 3) or Oracle 26ai (`oracle+oracledb://...`; use a schema of its own there, the legacy Cori schema already has `VENDORS`, `CLIENTS` and `MATTERS` tables).

### Hosted PostgreSQL (Neon, free)

1. Sign up at [neon.tech](https://neon.tech), create a project and a database named `cori`.
2. **Connect** → copy the connection string into `.env`, as Neon gives it (pooled or direct both work; Cori adds the psycopg driver itself):
   ```
   CORI_DB_URL=postgresql://<user>:<password>@ep-xxxx.<region>.aws.neon.tech/cori?sslmode=require
   ```
   URL-encode special characters in the password (`@` → `%40`, `#` → `%23`).
3. `python scripts/seed_mock_db.py` creates the tables and loads the fictional reference data. **It drops and recreates every table in that database**; give Cori a database of its own.
4. Start the API as usual; startup creates any missing tables and reads the vendors, so a bad URL fails at once.
5. Check it: `$env:CORI_TEST_POSTGRES=1; pytest -m postgres` runs the store tests against it (and reseeds it).

Supabase works the same way (Project → Connect; the session pooler on port 5432 or the transaction pooler on 6543). Any PostgreSQL 13+ does, including a local one.

* **Reference tables** (read-only to Cori; loaded only by `scripts/seed_mock_db.py`): `firms`, `attorneys`, `clients`, `matters`, `vendors`, `vendor_bank_accounts`, `invoice_history`, `invoice_history_lines`. A write from Cori raises `PermissionError`.
* **Cori tables**: `cori_documents`, `cori_reviews`, `cori_flags`, `cori_splits`, `cori_feedback`, `cori_agent_runs`.
* **Document status**: UPLOADED -> PARSED -> EXTRACTED -> REVIEWED (re-runs allowed), or FAILED with a plain-English error; a FAILED document can be retried from its saved original.
* Money is stored as exact decimals (TEXT in SQLite, `NUMERIC(18,4)` in PostgreSQL, `NUMBER(18,4)` in Oracle) and returned by the API as strings.

## API

Interactive docs at `/docs`; the spec is in `docs/openapi.json` (`python scripts/export_openapi.py`).

| Endpoint | |
|---|---|
| `POST /documents` | multipart `files` + `firm_id`: upload, parse, extract |
| `GET /documents`, `GET /documents/{id}` | documents; one document with fields, lines, pages and its latest review |
| `GET /documents/{id}/file`, `/pages/{n}` | the original PDF; a page image |
| `POST /documents/{id}/retry` | process a FAILED document again |
| `GET /documents/{id}/runs` | audit trail |
| `POST /cori/run` | `{"document_ids": [...]}`: Send to Cori |
| `GET /reviews?decision=`, `GET /reviews/{id}` | the review queue; one review with flags, split and approvers |
| `POST /reviews/{id}/feedback` | `{"corrections": [{"field", "cori_value", "ap_value"}]}` |

## Project structure

```
cori/
  parsing/       LiteParse wrapper (parser.py) and line building (lines.py)
  agents/        extraction, vendor, verify, anomaly, split, decide (+ flags, injection guard)
  graph/         LangGraph state and graphs
  rules/         IBAN/SWIFT rules and arithmetic checks
  db/store.py    the database module (SQLAlchemy)
  mockdata/      fictional reference data and the six test invoices
  llm/           mock_lines.py (offline extraction stand-in); provider.py and mock.py serve the legacy code
  api/           FastAPI routes and the review UI (static/)
  service.py     upload, retry, Send to Cori
  legacy/        the pre-Chrome-River system, kept for reference (see below)
scripts/         seed_mock_db.py, make_test_invoices.py, export_openapi.py; legacy/ for the old ones
tests/           new tests; tests/legacy runs with CORI_LEGACY_TESTS=1
```

## Legacy code

The earlier design (three Azure OpenAI extractors with consensus, Azure Document Intelligence OCR, the InvoicePipeline integration and GEX verification, batch endpoints for the C# app) is in `cori/legacy`, unmounted from the API but intact: `uvicorn cori.legacy.api.main:app` still runs it, and its tests pass. Its documentation is in `docs/legacy_README.md`, `docs/pipeline_integration.md`, `docs/gex_verification.md` and `docs/csharp_integration.md`. The state before this refocus is tagged `pre-chrome-river`. Nothing has been deleted; remove it once it is no longer needed.

## Known limitations

* **Claude extraction has not been run against a live key yet.** Expect to tune the prompt once real invoices go through it; the mock reader only understands the test invoices' labels.
* **Upload is synchronous**: the request returns after parsing and extraction (seconds per invoice with Claude). Several files are processed in parallel (`extraction.max_concurrent_uploads`). Move to a queue before large batches.
* **The prompt-injection check is a regex heuristic.** It forces review when it fires; the model never makes the routing decision.
* **No FX conversion**: the split marks lines whose matter currency differs (`fx_required`); conversion is left to the payment step.
* **One firm in the UI at a time** (the Firm box); the mock data has firm 1 only.
* **Sparse digital invoices are routed through the OCR parser** because LiteParse marks them `sparse-text`. They are still read from their text layer (confidence 1.0); it costs about a second per page.
