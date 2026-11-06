"""Physical names of the GEX tables Cori reads for verification.

Real column names are from the GEX object reports in InvoicePipeline
(docs/gex/doc_rptObjects_*.txt). In production the tables live in schema GEX
(config ``gex.owner``); in dev/demo a trimmed copy is simulated in Cori's own
schema (migrations ``*_gex_sim.sql``). Queries alias columns back to the
logical names on the left, exactly like ``cori/db/mapping.py``.

The verification spec's names differ from GEX in a few places:
* the prep key is ``INVOICE_BATCH_PREP.OBJECT_KEY``; there is no PDF path or
  client column on prep (the client is on ``INVOICE_BATCH``);
* resolved beneficiary / address / account keys are separate
  ``INFRRD_FIELD_BUFFER`` rows (field_name ``beneficiary_key``, ``address_key``,
  ``entry_fx_account_key``), not columns;
* the client's expected fields come from ``AI_FIELD_MAPPING``.
"""
from __future__ import annotations

from cori.config import get_settings
from cori.legacy.db.mapping import Table

PREP = Table("INVOICE_BATCH_PREP", object_key="OBJECT_KEY", batch_key="BATCH_KEY", file_name="FILE_NAME",
             invoice_number="INVOICE_NUMBER", invoice_date="INVOICE_DATE", currency_key="CURRENCY_KEY",
             entry_currency_key="ENTRY_CURRENCY_KEY", entry_fx_amount="ENTRY_FX_AMOUNT",
             entry_usd_amount="ENTRY_USD_AMOUNT", usd_amount="USD_AMOUNT", beneficiary_key="BENEFICIARY_KEY",
             address_key="ADDRESS_KEY", account_key="ACCOUNT_KEY", entry_fx_account_key="ENTRY_FX_ACCOUNT_KEY",
             entry_usd_account_key="ENTRY_USD_ACCOUNT_KEY", project_code="PROJECT_CODE",
             description="DESCRIPTION", custom_data_1="CUSTOM_DATA_1", custom_data_2="CUSTOM_DATA_2",
             custom_data_3="CUSTOM_DATA_3", custom_data_4="CUSTOM_DATA_4", invoice_key="INVOICE_KEY",
             is_deleted="IS_DELETED", ignore_document="IGNORE_DOCUMENT")

# CLIENT_KEY on INVOICE_BATCH is not in the GEX reports in the pipeline repo; confirm with GEX.
BATCH = Table("INVOICE_BATCH", object_key="OBJECT_KEY", client_key="CLIENT_KEY",
              batch_approve_date="BATCH_APPROVE_DATE", batch_closed_date="BATCH_CLOSED_DATE")

BUFFER = Table("INFRRD_FIELD_BUFFER", prep_key="PREP_KEY", batch_key="BATCH_KEY", field_name="FIELD_NAME",
               field_value="FIELD_VALUE", raw_value="RAW_VALUE", reference_id="REFERENCE_ID",
               object_class="OBJECT_CLASS")

BENEFICIARY = Table("BENEFICIARY", object_key="OBJECT_KEY", name="NAME", company_name="COMPANY_NAME",
                    short_name="SHORT_NAME")

BENEFICIARY_ALIAS = Table("BENEFICIARY_ALIAS", bene_key="BENE_KEY", alias="ALIAS")

ADDRESS = Table("BENEFICIARY_ADDRESS", object_key="OBJECT_KEY", beneficiary_key="BENEFICIARY_KEY",
                address_line1="ADDRESS_LINE1", address_line2="ADDRESS_LINE2", address_line3="ADDRESS_LINE3",
                address_city="ADDRESS_CITY", address_state="ADDRESS_STATE",
                address_postal_code="ADDRESS_POSTAL_CODE", address_one_line="ADDRESS_ONE_LINE",
                address_active="ADDRESS_ACTIVE")

ACCOUNT = Table("BENEFICIARY_ACCOUNTS", object_key="OBJECT_KEY", beneficiary_key="BENEFICIARY_KEY",
                account_name="ACCOUNT_NAME", wire_account_number="WIRE_ACCOUNT_NUMBER",
                std_acct_number="STD_ACCT_NUMBER", benebank_key="BENEBANK_KEY",
                default_currency_key="DEFAULT_CURRENCY_KEY", active="ACTIVE")

BANK = Table("BANK", object_key="OBJECT_KEY", name="NAME", swift_code="SWIFT_CODE", bic_code="BIC_CODE",
             active="ACTIVE")

CURRENCY = Table("CURRENCY", object_key="OBJECT_KEY", abbr="ABBR")

FIELD_MAPPING = Table("AI_FIELD_MAPPING", object_key="OBJECT_KEY", client_key="CLIENT_KEY",
                      database_field_name="DATABASE_FIELD_NAME", is_global="IS_GLOBAL",
                      extracted_label="EXTRACTED_LABEL")

SIMULATED_TABLES = [BUFFER, PREP, BATCH, FIELD_MAPPING, ACCOUNT, ADDRESS, BENEFICIARY_ALIAS, BENEFICIARY,
                    BANK, CURRENCY]  # drop order for the dev simulation

ACTIVE = -1  # GEX convention: -1 active, 0 inactive
PIPELINE_OBJECT_CLASS = "pipeline"


def reference_id(prep_key: int) -> str:
    """Buffer rows written by pipeline_field_writer carry reference_id 'PL-<prep_key>'."""
    return f"PL-{prep_key}"


def q(table: Table) -> str:
    """Table name qualified with the configured GEX owner."""
    owner = get_settings().gex.owner.strip()
    return f"{owner}.{table}" if owner else str(table)
