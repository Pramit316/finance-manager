# Data Model

The canonical `transactions` table stores imported and manual records. Manual
records have `source=MANUAL`, `is_manual=true`, nullable
`statement_import_id`, `payment_method`, and user classification metadata.
Imported records retain their statement relationship, source fields, and
optional `source_provenance` JSONB metadata linking corroborating ingestion
sources (such as Gmail alerts reconciled with bank statements) without
double-counting.

`statement_imports` tracks `rows_read`, `rows_parsed`, `rows_inserted`,
`reconciled_rows`, `updated_rows`, `duplicate_rows`, `invalid_rows`, and
`ambiguous_rows`.

`audit_findings` stores detected transaction/reconciliation issues (`ZERO_AMOUNT`,
`CROSS_SOURCE_DUPLICATE`, `RUNNING_BALANCE_MISMATCH`, `TYPE_MISMATCH`,
`UNCLASSIFIED_UNKNOWN`, `INTERNAL_TRANSFER_CANDIDATE`), proposed patches, and
review status (`OPEN`, `PREVIEWED`, `APPLIED`, `DISMISSED`). `audit_revisions`
records full `before_snapshot` and `after_snapshot` JSONB payloads for
approved corrections and supports rollback.

`monthly_budgets` stores one plan per `year` and `month`, including expected
income and an optional planned saving target. `budget_allocations` stores the
planned amount per category and labels each allocation as `CONSUMPTION` or
`INVESTMENT`.

All monetary columns use `NUMERIC(18, 2)`. Canonical transaction amounts are
positive for money entering an account and negative for money leaving it.