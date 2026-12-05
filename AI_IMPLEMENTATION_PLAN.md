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
