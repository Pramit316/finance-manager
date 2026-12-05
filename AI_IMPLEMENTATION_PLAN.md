# AI Implementation Plan

Stages 1–6 are implemented and verified offline, with Stage 1 live synthetic verification also passing against `gemini-4-hydrogen`.

## Decisions

* Gemini is optional and backend-only. `GEMINI_API_KEY` is loaded by the existing `pydantic-settings` configuration as a `SecretStr`.
* The official SDK is `google-genai==3.7.0`. `google-auth` is pinned to `2.63.3` because that SDK requires `google-auth>=2.56`.
* `GEMINI_MODEL` defaults to `gemini-4-hydrogen`.
* Google’s model documentation (reviewed 5 December 2026) lists `gemini-4-hydrogen` and `gemini-3.5-flash-lite` on the free tier, and `gemini-4-neon` and `gemini-4-carbon` on the paid tier only.
* The service calls API-key mode only. It does not enable Vertex or enterprise mode, and it does not fall back from a blocked model to another model.
* Free-tier prompts may be used by Google to improve its products. Generation requires `synthetic=True` and rejects `contains_personal_financial_data=True`.
* Deterministic parsers, reconciliation, and repair remain the financial authority. AI has no database access.
* Local Ollama (`OLLAMA_BASE_URL`, `OLLAMA_MODEL`) is supported for redacted local statement extraction fallback.

## Stage Status

* **Stage 1 — Provider configuration**: Complete. Live `scripts/test_gemini_connection.py` verified `gemini-4-hydrogen` (`free_tier`, `reply=PONG`, 50/3 tokens).
* **Stage 2 — Statement parse fallback & deterministic validation**: Complete (`backend/app/services/statement_ai_parser.py`). Existing deterministic parsers stay primary; `Decimal`/date validation runs on any fallback output; personal financial text is blocked from unpaid Gemini.
* **Stage 3 — Audit findings**: Complete (`backend/app/models/audit.py`, `backend/app/services/audit_service.py`) covering zero amounts, cross-source duplicates, running-balance mismatches, type/sign mismatches, unknown rows, and internal-transfer candidates.
* **Stage 4 — Preview, approval, audit trail & rollback**: Complete (`POST /api/audit/findings/{id}/preview`, `/approve`, `/dismiss`, `/revisions/{id}/rollback`) with full `before_snapshot`/`after_snapshot` restoration.
* **Stage 5 — AI Audit page & connection status**: Complete (`frontend/src/pages/Audit.tsx`, `/audit` route, `/api/ai/status`, `/api/ai/test-connection`).
* **Stage 6 — Regression, privacy & documentation**: Complete (`backend/tests/test_ai_audit.py`, `backend/tests/test_gemini_service.py`, `HANDOVER.md`).

## Resume — Read-Only Analyst and Global Widget (5 December 2026)

The previous conversational write flow is preserved in code but disabled. `CONVERSATIONAL_WRITES_ENABLED = False` blocks write-preview dispatch, and `execute_confirmed_action` rejects legacy or forged pending actions. Standalone `/api/audit/*` corrections remain independent.

Implemented in this resume:

* `backend/app/services/financial_context_service.py` composes verified analytics, monthly plan/budget comparisons, recurring expense estimates, account balances, and Financial Health reliability notes. It uses exact `Decimal` calculations for savings percentages, excludes confirmed transfers through existing analytics, respects active date/account/source/classification/category/search/amount filters, and rejects malformed context.
* Read-only analyst tools produce financial summaries from this service. Gemini receives only sanitized intent-selection input, not private results. When an LLM response has no tool call for a locally understood financial question, deterministic analysis takes precedence. Optional Ollama remains local.
* `AssistantProvider` and `FloatingAssistant` are mounted once inside authenticated `Layout`, preserving conversation state through route navigation. Dashboard, Monthly Plan, Transactions, and Financial Health pages send active context. The unfiltered Dashboard and Transactions views are explicitly treated as all-time; explicit question periods override that context.
* The dedicated `/assistant` route retains its full-page chat and hides the floating panel there to avoid duplicate chat surfaces. The rest of the authenticated layout provides the floating widget.
* Unresolved unknown classifications now create an explicit reliability warning. Invalid dates, classifications, amount bounds, and nonexistent/inactive account IDs are rejected by the context service.

Validation:

* `backend/venv/Scripts/python.exe -m pytest tests/test_ai_assistant.py tests/test_ai_audit.py -q`: 14 passed.
* `frontend` `npm run build`: passed.
* Full backend suite: 132 passed; `test_concurrent_statement_imports_do_not_create_duplicates` failed in the existing SQLite threaded-import test (`sqlite3.InterfaceError` / missing savepoint). This path is unrelated to the assistant changes and was not modified.
* Frontend lint exits successfully with existing React hook/Fast Refresh warnings.

Known limitation / next step:

* `Account` has no owner/user field or association, so true account ownership validation is not currently representable. Existing financial APIs also operate on globally stored accounts. Do not claim multi-tenant isolation; first choose a safe ownership migration/backfill strategy before implementing per-user filtering.
* No separate Accounts or Analytics route exists in the current frontend. Current account selections on Dashboard, Transactions, and Financial Health are passed through page context.
