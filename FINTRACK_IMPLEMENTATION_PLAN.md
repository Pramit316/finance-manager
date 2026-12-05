# FinTrack Implementation Plan

This file records the application status found when AI work started, plus the AI stage plan. Detailed AI notes are in `AI_IMPLEMENTATION_PLAN.md`.

## Current application

Implemented and present in the repository:

* FastAPI backend, React frontend, PostgreSQL models, and Alembic migrations.
* Source parsers for eSewa XLS, Nabil PDF, Standard Chartered PDF, and Nabil Gmail alerts.
* Canonical transactions, classification, internal-transfer matching, analytics, budgets, and dashboard filters.
* Gmail OAuth sync with encrypted tokens, message-level and transaction-level duplicate handling, and quota backoff.
* Shared cross-source reconciliation in `backend/app/services/cross_source_reconciliation.py`.
* Nabil PDF parsing that detects column boundaries, validates running balances, and flags missing or invalid amounts instead of silently storing zero.
* `backend/app/services/repair_service.py` and `backend/scripts/repair_transactions.py` for dry-run analysis and explicitly requested repair of zero-amount rows and cross-source duplicates.

The zero-amount parser behaviour is covered by `backend/tests/test_reconciliation_and_repair.py`. This session did not modify production data and did not rerun that repair against a live database.

No Gemini, OpenAI, or Ollama integration existed before Stage 1. Git history at the start of this work was clean at `3eab4f9`.

## AI work

* Stages 1–6: implemented (`gemini_service.py`, `statement_ai_parser.py`, `audit.py` models/migration, `audit_service.py`, `/api/ai/*`, `/api/audit/*`, and `frontend/src/pages/Audit.tsx`). Live Gemini synthetic check (`gemini-4-hydrogen`, `PONG`) and offline regression tests pass. See `AI_IMPLEMENTATION_PLAN.md` and `HANDOVER.md`.
* Read-only financial analyst resume: the shared financial context, deterministic analysis tools, global authenticated-layout widget, page filters, and conversational write-disable guards are implemented. The dedicated `/assistant` page continues to use the same provider and full-page chat.
* Account context validates that the ID belongs to an active account record, but per-user ownership cannot be checked because the current `Account` schema has no owner association. This is a known data-model limitation, not a verified ownership guarantee.

## Constraints

* Do not send personal financial data to unpaid Gemini.
* Do not enable paid Gemini usage automatically.
* Do not give an AI model direct database writes.
* Do not replace the deterministic parsers, reconciliation, or repair services.
* Do not commit `.env` or print secrets.
