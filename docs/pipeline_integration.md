# Cori input from InvoicePipeline

This guide is for the developer who connects InvoicePipeline (or the GEX integration around it) to Cori. It covers what to send, how Cori uses it, and what is not built yet.

InvoicePipeline already extracts invoice fields with AI (Stage 3) and runs internal checks on them (Stage 4). Cori takes that output and decides whether the invoice goes to the **approval section** or the **human review queue**. Cori does not take the pipeline's word on its own. One of Cori's own extractors reads the same PDF, and the two reads must agree on every critical field before the invoice can advance.

Not built yet: writing the agreed fields back into the invoice entry (`invoice_batch_prep`). Cori already stores the pipeline keys that step will need (`doc_id`, `prep_key`, `batch_key`, `client_key`).

**Invoices with a `prep_key` are verified against GEX.** Cori reads the buffer rows, resolver keys, prep record and master data the pipeline wrote, runs the seven verification checks, and has an LLM reviewer check the same data. That decides the invoice instead of the validation and anomaly steps below. See [`gex_verification.md`](gex_verification.md). Everything in this guide about the payload, the field mapping and the consensus with `extractor_b` still applies.

## The flow

```
Pipeline finishes Stage 4 for a document (DOCUMENTS.STATUS = STAGE4_DONE)
  POST /invoices/from-pipeline  (PDF + payload)      -> 201 {invoice_id, doc_id, status: PENDING}
User (or an automated job) sends it to Cori
  POST /batches {invoice_ids, submitted_by}          -> 202 {batch_id}
  GET  /batches/{batch_id}                           -> progress, per-invoice decision
  GET  /invoices/{invoice_id}/decision               -> decision, reasons, pipeline block
```

After registration, a pipeline invoice behaves like any other Cori invoice. The batch, decision, audit and feedback endpoints in [`csharp_integration.md`](csharp_integration.md) apply unchanged.

## POST /invoices/from-pipeline

`multipart/form-data` with two parts:

| Part | Content |
|---|---|
| `file` | The invoice PDF (or a JPEG/PNG/TIFF image, which is converted to PDF). Same 20 MB limit as `/invoices/upload`. |
| `payload` | A JSON string: the `PipelineSubmission` below. |

### Payload

| Field | Required | Pipeline source |
|---|---|---|
| `doc_id` | yes | `DOCUMENTS.DOC_ID` |
| `prep_key`, `batch_key`, `client_key` | no | `DOCUMENTS.PREP_KEY`, `BATCH_KEY`, `CLIENT_KEY` |
| `extraction_id` | no (recommended) | `INVOICE_EXTRACTIONS.EXTRACTION_ID` of the extraction Stage 4 validated |
| `model_name` | no | `INVOICE_EXTRACTIONS.MODEL_NAME` |
| `extraction` | yes | `INVOICE_EXTRACTIONS.EXTRACTION_JSON`. Send it either as the raw CLOB string or as a JSON object. |
| `validation_status` | no | `INVOICE_FACTS.VALIDATION_STATUS` (`PASS`, `WARN`, `FAIL`) |
| `checks` | no | `INVOICE_CHECKS` rows: `[{check_name, result, detail}]`, where `result` is `PASS`, `WARN`, `FAIL` or `SKIP` |
| `original_filename` | no | `DOCUMENTS.ORIGINAL_FILENAME`. Used if the file part has no name. |

Sending `extraction` as the **raw CLOB string** is simplest and keeps it byte-for-byte: Cori stores exactly what it received. Cori reads every number in it as an exact decimal, never as a float.

Example (from the demo fixtures, trimmed to one line item and two checks):

```json
{
  "doc_id": 1002, "prep_key": 70002, "batch_key": 4200, "client_key": 1003,
  "extraction_id": 5002, "model_name": "gpt-5-nano",
  "extraction": {
    "vendor_name": "Kessler & Partner GmbH",
    "vendor_address": "Frankfurt am Main, Germany",
    "vendor_country": "Germany",
    "invoice_number": "KP-2026-5002",
    "invoice_date": "2026-10-17",
    "client_reference": "2024-0301",
    "client_reference_label": "Matter Number",
    "description": "Legal services: Wind farm acquisition - Germany",
    "amounts": [{
      "currency": "EUR", "amount": 27790.31, "role": "vendor_currency", "exchange_rate": null,
      "bank_details": {"account_name": "Kessler & Partner GmbH", "bank_name": "Rheinland Handelsbank AG",
                       "iban": "DE89370400440532013000", "bic": "RHBKDEFF"}
    }],
    "line_items": [{"description": "Review data room documents", "quantity": 18.7,
                    "unit_price": 561.6, "total": 10501.92, "currency": "EUR"}],
    "extraction_notes": null,
    "custom_fields": null
  },
  "validation_status": "WARN",
  "checks": [
    {"check_name": "required_fields", "result": "PASS", "detail": null},
    {"check_name": "line_item_sum", "result": "WARN",
     "detail": "Line items sum to 23353.20 EUR; vendor_currency amount is 27790.31; difference 4437.11"}
  ]
}
```

### Responses

| Status | Meaning |
|---|---|
| `201` | `{"invoice_id": 900015, "file_name": "...", "status": "PENDING", "doc_id": 1002}` |
| `409` | This `doc_id` + `extraction_id` was already sent. `detail.invoice_id` is the existing Cori invoice. To re-run a document after a new Stage 3 extraction, send its new `extraction_id`. |
| `413` / `415` | File too large, or not a PDF/image. |
| `422` | The payload is not valid JSON, `doc_id` is missing, `extraction` is not a JSON object, or a check `result` is not one of the four values. |

A payload whose `extraction` is a valid JSON object but does not match the Stage 3 schema (for example `"amounts": "oops"`) is **accepted**. It then goes to review with `EXTRACTION_INSUFFICIENT`, or `EXTRACTION_JSON_INVALID` when it has a `prep_key`, and the audit trail shows why the pipeline extraction could not be read. This keeps the document visible to a person instead of dropping it.

## How Cori maps the fields

The pipeline's Stage 3 JSON is converted to Cori's extraction schema in `cori/pipeline/adapter.py`. It then goes through the same normalization as Cori's own extractors (dates, vendor-name matching keys, IBAN/SWIFT, locale-aware amounts).

| Cori field | Taken from |
|---|---|
| vendor_name, vendor_country, invoice_number, invoice_date | the same-named fields |
| currency, total_amount | the `amounts[]` entry with `role = "vendor_currency"` (the first entry if none has that role) |
| bank_account, swift_bic, bank_name | that entry's `bank_details`: `iban` (else `account_number`), `bic`, `bank_name` |
| line items | `line_items[]`: description, quantity, unit_price, and `total` as the line amount |
| matter_number | `custom_fields.matter_number`, else `client_reference` (key configurable) |
| client_number | `custom_fields.client_number`, if present (key configurable) |
| not supplied by the pipeline | subtotal, tax, vendor_id, due_date, timekeeper |

Fields the pipeline does not supply come from Cori's own read and are **not** counted as disagreements. Critical fields are always compared between both reads. `vendor_address`, `description`, `client_reference_label` and `extraction_notes` are kept in the audit trail. `extraction_notes`, if present, becomes a `PIPELINE_NOTE` note on the decision.

## How Cori decides

This section describes pipeline invoices **without** a `prep_key`. Those with one are decided by GEX verification ([`gex_verification.md`](gex_verification.md)); for them, steps 2 and 3 below are replaced. Their blocking Stage 4 results become flags under `internal_consistency`, and their advisory ones stay as notes.

For a pipeline invoice, the per-invoice graph runs the `pipeline_extraction` node plus **one** of Cori's extractors, `pipeline.cross_check_extractor` (default `extractor_b`, the OCR + text model). The vision extractor is skipped, and no page images are rendered. Everything after that is Cori's normal process:

1. **Consensus.** The pipeline and Cori's read must agree on total, currency, vendor, invoice number, matter number, IBAN/account and SWIFT, plus the line-item count and amounts. If the pipeline guessed a value, for example `USD` for a bare `$`, the disagreement sends the invoice to review.
2. **Validation and anomaly checks** against IAS data: vendor master, bank accounts on file, duplicates, matter, FX, and history.
3. **Pipeline Stage 4 checks**, which become reasons:

| Stage 4 result | Reason | Effect |
|---|---|---|
| `FAIL` | `PIPELINE_<CHECK_NAME>`, HIGH | blocks (sends to review) |
| `WARN` | `PIPELINE_<CHECK_NAME>`, MEDIUM | blocks |
| `PASS`, `SKIP` | none | none |
| `FAIL`/`WARN` on an advisory check | `PIPELINE_<CHECK_NAME>`, LOW | note only |
| `validation_status` FAIL/WARN with no matching check rows | `PIPELINE_VALIDATION_FAIL` / `_WARN` | blocks |
| `extraction_notes` present | `PIPELINE_NOTE`, LOW | note only |

For example, `vendor_account_name_match` WARN becomes `PIPELINE_VENDOR_ACCOUNT_NAME_MATCH`, which blocks.

**Advisory checks** (default `line_item_sum`, `description_length`) never block:
* Stage 4's `line_item_sum` compares the line items with the **tax-inclusive** total (1% tolerance), so it returns WARN on every invoice with VAT or GST. Cori checks lines against the subtotal, and subtotal plus tax against the total, itself.
* `description_length` is the GEX description field limit, not an approval question.

### Configuration (`config.yaml`)

```yaml
pipeline:
  enabled: true
  cross_check_extractor: extractor_b   # must be an enabled extractor
  matter_number_field: matter_number   # custom_fields key; falls back to client_reference
  client_number_field: client_number   # custom_fields key
  block_on: [FAIL, WARN]               # Stage 4 results that send the invoice to review
  advisory_checks: [line_item_sum, description_length]
```

To take the matter number from a client-specific field, add it to that client's `ai_field_mapping` in the pipeline with the extracted label `matter_number`. Stage 3 then returns it in `custom_fields`.

## What Cori stores

`AGENT_PIPELINE_INPUTS` (a Cori-owned table; the agent user has `SELECT` and `INSERT` only) has one row per pipeline invoice: the keys, the extraction exactly as received, `validation_status`, the checks, and `received_at`. The invoice row in `INVOICES` has `SOURCE = 'PIPELINE'`.

`GET /invoices/{id}/decision` adds:

```json
"source": "PIPELINE",
"pipeline": {"doc_id": 1002, "prep_key": 70002, "batch_key": 4200, "client_key": 1003,
             "extraction_id": 5002, "model_name": "gpt-5-nano", "validation_status": "WARN",
             "checks": [{"check_name": "line_item_sum", "result": "WARN", "detail": "..."}]}
```

`extractions` lists two sources, `pipeline` and `extractor_b`, each with `fields_not_provided`. The audit trail (`GET /invoices/{id}/audit`) has a `pipeline_extraction` step that records the mapping used, including which amount entry was chosen and where the matter number came from.

## Reading the values in the pipeline database

The values come from the latest extraction and Stage 4 run for a document (names as in the pipeline's `docs/Database_Schema.md`):

```sql
SELECT d.doc_id, d.prep_key, d.batch_key, d.client_key, d.original_filename, d.pdf_path,
       x.extraction_id, x.model_name, x.extraction_json,
       f.fact_id, f.validation_status
FROM   documents d
JOIN   invoice_facts f        ON f.doc_id = d.doc_id
JOIN   invoice_extractions x  ON x.extraction_id = f.extraction_id
WHERE  d.doc_id = :doc_id
ORDER  BY f.created_at DESC
FETCH FIRST 1 ROW ONLY;

SELECT check_name, result, detail FROM invoice_checks WHERE fact_id = :fact_id;
```

`EXTRACTION_JSON` is a CLOB: in ODP.NET read it with `GetValue()` and an `OracleClob` check, because `reader.GetString()` throws on CLOBs.

## C# example (.NET Framework 4.7.2)

`PipelineDoc` and `PipelineCheck` stand for whatever your code reads from the queries above.

```csharp
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Text;
using System.Threading.Tasks;
using System.Web.Script.Serialization;   // reference System.Web.Extensions

public static async Task<long> SendToCoriAsync(HttpClient http, PipelineDoc doc)
{
    var json = new JavaScriptSerializer();
    var payload = json.Serialize(new
    {
        doc_id = doc.DocId, prep_key = doc.PrepKey, batch_key = doc.BatchKey, client_key = doc.ClientKey,
        extraction_id = doc.ExtractionId, model_name = doc.ModelName,
        extraction = doc.ExtractionJson,              // the CLOB string, sent as-is
        validation_status = doc.ValidationStatus,
        checks = doc.Checks.Select(c => new { check_name = c.CheckName, result = c.Result, detail = c.Detail }),
        original_filename = doc.OriginalFilename,
    });

    using (var form = new MultipartFormDataContent())
    {
        var pdf = new ByteArrayContent(File.ReadAllBytes(doc.PdfPath));
        pdf.Headers.ContentType = new MediaTypeHeaderValue("application/pdf");
        form.Add(pdf, "file", Path.GetFileName(doc.PdfPath));
        form.Add(new StringContent(payload, Encoding.UTF8), "payload");

        var resp = await http.PostAsync("invoices/from-pipeline", form);
        var body = json.Deserialize<Dictionary<string, object>>(await resp.Content.ReadAsStringAsync());
        if ((int)resp.StatusCode == 409)               // already sent: reuse the existing Cori invoice
            return Convert.ToInt64(((Dictionary<string, object>)body["detail"])["invoice_id"]);
        resp.EnsureSuccessStatusCode();
        return Convert.ToInt64(body["invoice_id"]);
    }
}
```

Then send the returned `invoice_id` with `POST /batches`, as in [`csharp_integration.md`](csharp_integration.md).

## Known gaps

* **No subtotal or tax from the pipeline.** Cori's arithmetic checks use its own read for these. If Cori's read fails (for example a scan with OCR not configured), the invoice goes to review with `EXTRACTION_INSUFFICIENT`. Validation then runs on the pipeline's fields alone, so the arithmetic checks also report that they cannot reconcile.
* **No timekeeper from the pipeline.** Rate checks use Cori's line items when both reads agree. With only the pipeline's lines, rates are compared per line description.
* **`line_items: null`** (the pipeline judged the table too complex) against lines that Cori did read gives `LINE_ITEMS_DISAGREEMENT`. That fails safe, but it may be noisy on real invoices.
* **Registration is not one transaction.** The invoice row is inserted, then the pipeline row. A failure between the two leaves a PENDING invoice with no pipeline data, which would be processed as a plain upload. Same single-worker assumption as the rest of the demo.
* **Write-back** of the agreed fields to the invoice entry is the next phase.

## Trying it

```bash
python scripts/run_demo.py --pipeline                               # in-process, all 14 samples
python scripts/run_demo.py --pipeline --api http://localhost:8000   # through POST /invoices/from-pipeline
python scripts/setup_demo.py --pipeline                             # register them for the UI
pytest tests/test_pipeline_adapter.py tests/test_pipeline_end_to_end.py
```

The demo payloads (`cori/samples/pipeline_payloads.py`) are built from the same values that are printed on each sample PDF. Their Stage 4 checks are computed with the pipeline's own rules. Half the samples carry the matter number in `custom_fields` and half in `client_reference`.
