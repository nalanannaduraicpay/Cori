# GEX verification

This guide is for the developers who connect Cori to GEX and for the people who review Cori's decisions. It covers how Cori verifies an invoice that InvoicePipeline has written into GEX, and what Cori needs from GEX to do it.

## What it does

A pipeline invoice that has a GEX prep record (`prep_key` in the `POST /invoices/from-pipeline` payload) is verified against GEX before Cori decides. Cori runs seven checks in code, and an LLM reviewer checks the same data independently. The decision is one of:

* **APPROVED**: every check passed, both the code and the reviewer approve, the amount is within the auto-approve limit, and the beneficiary has enough history with this client. The IAS status becomes `ADVANCED_TO_APPROVAL`, and a person still approves payment.
* **NEEDS_REVIEW**: anything is missing, inconsistent, unverifiable or suspicious. Every flag blocks.

The report is `GET /invoices/{id}/verification`. It is the JSON from the verification spec, plus a stable `code` on each flag. The same report is also in `GET /invoices/{id}/decision` under `verification`, and the flags become the decision's `reasons` (`source: "verification"`).

Pipeline invoices without a `prep_key`, and plain uploads, are decided the way they were before: consensus, then validation and anomaly checks against Cori's own vendor tables.

## How it runs

```
consensus (pipeline vs extractor_b) -> verification -> decide
                                         |-- gather: GEX (read-only) + stored extraction + PDF + Cori's read
                                         |-- 7 checks in code   -> code report
                                         |-- LLM reviewer       -> its own report (sees the data, not the code's results)
                                         `-- merge: union of flags; APPROVED only if both approve and nothing is flagged
```

For these invoices, `validation` and `anomaly` skip themselves, because they check Cori's demo vendor tables, not GEX master data. The audit trail has a `verification_agent` step with the code report, the LLM report and the merged report, plus an `llm_reviewer` step with the model, the prompt version and its raw output.

If the reviewer errors, times out or returns invalid JSON, the invoice goes to review with `LLM_REVIEW_UNAVAILABLE`. If the reviewer says NEEDS_REVIEW without a specific flag, the result is `LLM_REVIEW_DISAGREED`. Setting `verification.llm_reviewer.enabled: false` lets the code checks decide alone.

The reviewer's prompt is `cori/prompts/cori_verifier.v1.md`. It is the verification spec, with the thresholds filled in from `config.yaml` and a section that describes the data it receives. With `LLM_PROVIDER=mock`, the reviewer re-runs the code checks, so offline runs exercise the merge without changing outcomes.

## The checks

| # | Check | What fails it (flag codes) |
|---|---|---|
| 1 | readiness | No prep record (`PREP_NOT_FOUND`); not exactly one extraction for the prep (`EXTRACTION_NOT_READY`); `json_response` not a valid extraction (`EXTRACTION_JSON_INVALID`); no buffer rows with `reference_id = 'PL-<prep_key>'` (`BUFFER_ROWS_MISSING`). **A readiness failure stops the run.** |
| 2 | completeness | A required field is empty: invoice number, invoice date, `entry_fx_amount`, currency, beneficiary name, beneficiary address, or `fx_iban`/`fx_account_number` (`REQUIRED_FIELD_MISSING`, high). A field in the client's `ai_field_mapping` is missing (`EXPECTED_FIELD_MISSING`, medium). |
| 3 | pipeline_fidelity | JSON to buffer: each field as `write_pipeline_results` writes it (`PIPELINE_FIELD_MISMATCH`, `PIPELINE_FIELD_LOST`, `PIPELINE_FIELD_UNEXPLAINED`). Buffer to prep: `INVOICE_NUMBER`, `INVOICE_DATE`, `CURRENCY_KEY`, `ENTRY_FX_AMOUNT`, `ENTRY_USD_AMOUNT`, `BENEFICIARY_KEY`, `ADDRESS_KEY`, `ENTRY_FX_ACCOUNT_KEY`, `PROJECT_CODE` and `CUSTOM_DATA_1..4` (`PREP_FIELD_MISMATCH`). An empty prep column is `PREP_FIELD_UNVERIFIED`; a prep not written yet is `PREP_NOT_WRITTEN`. |
| 4 | source_accuracy | Cori's own read of the PDF (`extractor_b`) disagrees on a critical field (`SOURCE_MISMATCH`); that read failed (`SOURCE_UNREADABLE`); pages were not read (`SOURCE_PAGES_NOT_READ`); no PDF (`SOURCE_NOT_AVAILABLE`, status `not_available`). Instruction-like text in the PDF, JSON or field values gives `PROMPT_INJECTION_SUSPECTED` (check `content_safety`). |
| 5 | internal_consistency | Lines vs subtotal and subtotal + tax vs total (`ARITHMETIC_*`; subtotal and tax come from Cori's read, since Stage 3 has no slot for them); invoice date in the future or too old; invalid or mixed currency; IBAN length or mod-97 (`IBAN_INVALID`); SWIFT/BIC format; a non-IBAN account where the bank's country requires one; IBAN and SWIFT countries differ. Blocking Stage 4 results (`PIPELINE_<CHECK>`) are added here. |
| 6 | beneficiary_resolution | **`BENE_ACCOUNT_CHANGED`** (always the first flag): the name matches a known beneficiary, but no like-named beneficiary has the invoice's account on file. Also: a key unresolved, or one of GEX's "not found" keys (`*_UNRESOLVED`); the master record does not match the raw value (`BENE_NAME_MISMATCH`, `ADDRESS_MISMATCH`, `ACCOUNT_MISMATCH`, `SWIFT_MISMATCH`); the address or account belongs to another beneficiary, or is inactive. |
| 7 | duplicates_and_history | Same beneficiary, number and amount on another prep (`DUPLICATE_INVOICE`); same number with a different amount (`POSSIBLE_DUPLICATE_NUMBER`); no approved history for this client and beneficiary (`FIRST_INVOICE_FOR_BENEFICIARY`); amount above history (`TOTAL_ZSCORE_HIGH`, `TOTAL_ABOVE_P95`); no FX rate (`FX_RATE_MISSING`). |
| – | decision_rules | Amount above `auto_approve_max_amount` (`AMOUNT_ABOVE_AUTO_APPROVE_LIMIT`); fewer than `min_prior_invoices` approved invoices (`INSUFFICIENT_HISTORY`). |

Accounts are compared with the GEX resolver's dual-norm rule: the letters and digits must be equal, or, with at least 10 digits, the digits alone must be equal.

## Spec names and real GEX names

The verification spec uses logical names. Cori maps them to GEX in `cori/db/gex/mapping.py`, the only place physical names appear.

| Spec | GEX / Cori |
|---|---|
| `invoice_batch_prep.object_key` | `INVOICE_BATCH_PREP.OBJECT_KEY` (= the payload's `prep_key`). There is no PDF path or client column on prep. The PDF arrives with the push. The client comes from the payload's `client_key`, else `INVOICE_BATCH.CLIENT_KEY`. |
| `ai_field_buffer` + `json_response` | For pipeline clients, the Stage 3 extraction (`INVOICE_EXTRACTIONS.EXTRACTION_JSON`), as stored in `AGENT_PIPELINE_INPUTS`. "Exactly one" means one submission for this `prep_key`. |
| `infrrd_field_buffer.raw_value` | `INFRRD_FIELD_BUFFER.RAW_VALUE` (and `FIELD_VALUE`), with `reference_id = 'PL-<prep_key>'` |
| `resolved_beneficiary_key` / `_address_key` / `_account_key` | Separate buffer rows: `field_name` = `beneficiary_key`, `address_key`, `entry_fx_account_key` (`account_key` on the legacy path) |
| `beneficiary`, `beneficiary_address`, `beneficiary_account` | `BENEFICIARY` (+ `BENEFICIARY_ALIAS`), `BENEFICIARY_ADDRESS`, `BENEFICIARY_ACCOUNTS` + `BANK` (SWIFT/BIC). Active is -1. |
| `ai_prompt` (expected fields) | `AI_FIELD_MAPPING`: global (`is_global = -1`) plus the client's own rows, minus `verification.optional_fields` |
| Historical approved invoices | Prep rows for the client (via `INVOICE_BATCH.CLIENT_KEY`) and beneficiary with `INVOICE_KEY` set and `IS_DELETED = 0`, in a batch with `BATCH_APPROVE_DATE` set (`verification.history_requires_batch_approved`) |

## What Cori needs from GEX

* **A read-only login** with `SELECT` on `INVOICE_BATCH_PREP`, `INVOICE_BATCH`, `INFRRD_FIELD_BUFFER`, `BENEFICIARY`, `BENEFICIARY_ALIAS`, `BENEFICIARY_ADDRESS`, `BENEFICIARY_ACCOUNTS`, `BANK`, `CURRENCY` and `AI_FIELD_MAPPING`. Put it in `.env` as `GEX_DB_USER`, `GEX_DB_PASSWORD` and `GEX_DB_DSN` (the DSN defaults to `ORACLE_DSN`), and set `gex.owner: GEX` in `config.yaml`. Cori never writes to GEX.
* **The push after Stage 4.** Send `POST /invoices/from-pipeline` after `write_pipeline_results` has run and, in production, after `update_field_value` has written the prep record. Otherwise fidelity reports `PREP_NOT_WRITTEN`.

Without a GEX login, Cori reads simulated GEX tables in its own schema (`cori/db/migrations/*/0*_gex_sim.sql`). `scripts/setup_demo.py` seeds them from the demo data and runs a stand-in for `write_pipeline_results` (`cori/db/gex/simulate.py`) for each sample. **Do not run the simulation migration against real GEX.**

## Configuration (`config.yaml`)

```yaml
gex:
  owner: ""                 # GEX in production; empty = simulated tables in Cori's schema
  unresolved_bene_keys: [294105, 270137]   # GEX "not found" beneficiaries
verification:
  enabled: true
  auto_approve_max_amount: 50000           # in base_currency
  min_prior_invoices: 5
  history_requires_batch_approved: true
  optional_fields: [entry_usd_amount, entry_usd_account_key]
  llm_reviewer: {enabled: true, provider: default, model: default, prompt: cori_verifier.v1}
```

The other thresholds come from existing settings:

| Threshold | Setting |
|---|---|
| Rounding tolerance | `validation.amount_tolerance_minor_units` (1 minor unit) |
| Invoice age | `validation.max_invoice_age_days` (365) |
| Amount deviation | `anomaly.z_score` (3) and `anomaly.percentile` (95) |
| Base currency | `base_currency` (USD) |

## Open items for the GEX and pipeline owners

* **`INVOICE_BATCH.CLIENT_KEY`** is assumed; the GEX reports in the pipeline repo do not show the client column on `INVOICE_BATCH`. Correct it in `cori/db/gex/mapping.py` if it differs.
* **The "approved invoice" signal.** Prep has no status. Cori counts an invoice as approved when it is entered (`INVOICE_KEY`) and its batch is approved. Confirm this, or name the real signal.
* **Legacy `ai_field_buffer` and `ai_prompt`.** The pipeline repo has no DDL for either. Clients still on the old "Send to Azure" path are not verified. Their JSON would have to come from `ai_field_buffer`, and their expected fields from `ai_prompt`.
* **`update_field_value` skip rules.** These include inactive accounts and addresses, VIP batches without beneficiary or account keys, "Ignore Infrrd Client Matter", and description rewrites. A skipped column is reported as `PREP_FIELD_UNVERIFIED`, which sends the invoice to review. `DESCRIPTION` is not compared, because GEX rewrites it per client.
* **The resolver stand-in is simplified.** It matches an exact account, or else a name with similarity ≥ 85. The checks themselves do not depend on how the keys were chosen.
* **Rate per timekeeper** is not checked for verified invoices, because GEX prep has no line items. Sample 12 (the rate spike) is approved on the pipeline path for this reason.

## Trying it

```bash
python scripts/setup_demo.py --pipeline       # seed + simulated GEX writes; register the samples for the UI
python scripts/run_demo.py --pipeline         # 14/14 against the pipeline expectations in cori/demo.py
pytest tests/test_verification_checks.py tests/test_verification_decision.py tests/test_gex_repository.py
```
