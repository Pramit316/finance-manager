# Architecture

FastAPI routes use SQLAlchemy models and deterministic services. Imported
statements continue through the existing parser, validation, reconciliation,
deduplication, and classification flow.

Manual entry uses the same transaction model and analytics services, with a
separate CRUD route that only permits records marked manual. Monthly budget
CRUD is exposed under `/api/budgets`; planned-vs-actual analytics are exposed
at `/api/analytics/budget?year=YYYY&month=MM`.

The React frontend provides Transactions manual entry and deletion
confirmation, plus a Monthly Plan page. Arithmetic remains in the backend;
the frontend renders API results.

Optional Gemini access is a backend service (`app/services/gemini_service.py`)
loaded from server environment variables and surfaced via `/api/ai/status` and
`/api/ai/test-connection` (synthetic checks only). The API key is never returned
by the API. Paid-tier Gemini models and non-synthetic prompts are rejected.

Optional AI-assisted statement parsing fallback (`app/services/statement_ai_parser.py`)
runs only after deterministic parsers and supports local Ollama on PII-redacted
text with deterministic `Decimal`/date validation.

The AI Audit workflow (`/api/audit/*` and frontend `/audit` page) runs
deterministic anomaly scans (`audit_service.py`) and supports non-mutating
correction previews, user-approved application, full `audit_revisions` snapshots,
and rollback.