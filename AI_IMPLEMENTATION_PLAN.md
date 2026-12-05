# AI Implementation Plan

Stage 1 is implemented and is waiting for a live API-key check. Stages 2–6 have not started.

## Decisions

* Gemini is optional and backend-only. `GEMINI_API_KEY` is loaded by the existing `pydantic-settings` configuration as a `SecretStr`.
* The official SDK is `google-genai==3.7.0`. `google-auth` is pinned to `2.63.3` because that SDK requires `google-auth>=2.56`.
* `GEMINI_MODEL` defaults to `gemini-4-hydrogen`.
* Google’s model documentation (reviewed 5 December 2026) lists `gemini-4-hydrogen` and `gemini-3.5-flash-lite` on the free tier, and `gemini-4-neon` and `gemini-4-carbon` on the paid tier only.
* The service calls API-key mode only. It does not enable Vertex or enterprise mode, and it does not fall back from a blocked model to another model.
* Free-tier prompts may be used by Google to improve its products. Generation requires `synthetic=True` and rejects `contains_personal_financial_data=True`.
* Deterministic parsers, reconciliation, and repair remain the financial authority. AI has no database access.
* Local Ollama is the planned provider for real financial content. It is not implemented in Stage 1.

## Stage 1 — Provider configuration

Status: code complete; live project check still blocked.

Completed:

* Configuration fields: `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_MAX_OUTPUT_TOKENS`.
* Reusable `GeminiService` with model listing, synthetic generation, secret redaction, and free-tier gating.
* Connection script: `backend/scripts/test_gemini_connection.py`.
* `backend/requirements.txt`, `backend/.env.example`, and the frontend secret warning updated.
* `.env` remains gitignored. The key was not written into source or documentation.

Pending:

* Add `GEMINI_API_KEY` to `backend/.env` (it is not in that file, the process environment, or the user/machine environment) and rerun `python scripts/test_gemini_connection.py`.
* Confirm which models this API key can actually list, and confirm `gemini-4-hydrogen` is both listed and free for this project before any further Gemini call.

Test results:

* `pytest tests/test_gemini_service.py`: 13 passed (rechecked this session). `google-genai` 3.7.0 is installed in the project virtualenv.
* Live script: exit code 2. Settings reported `configured=false`, model `gemini-4-hydrogen`, tier `free_tier`. No request was sent. No financial data was sent.
* `backend/.env` is gitignored. The key value was not printed. The frontend env files do not define `GEMINI_API_KEY`.

## Later stages

Not started. Do not start these until Stage 1’s live check has been reviewed.

* Stage 2: structured statement extraction and deterministic validation. Existing parsers stay primary; AI is a fallback.
* Stage 3: audit findings for amounts, missing rows, cross-source duplicates, types, balances, and transfer candidates.
* Stage 4: correction preview, approval, audit trail, and rollback. No unrestricted model access to the database.
* Stage 5: AI Audit page.
* Stage 6: regression, privacy, and documentation checks.
