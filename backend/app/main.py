"""FastAPI application entry point."""

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.auth import verify_jwt
from app.config import settings
from app.api import accounts, imports, transactions, analytics, budgets, gmail, ai, audit

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown events."""
    # Ensure all tables and additive columns exist on startup (idempotent, safe on Supabase and local DB)
    try:
        from app.database import engine, ensure_schema_columns
        ensure_schema_columns(engine)
        logger.info("Database schema initialized successfully.")
    except Exception as e:
        logger.warning("Could not auto-initialize schema on startup: %s", e)
    yield


app = FastAPI(
    title="FinTrack API",
    description="Personal finance tracking — statement ingestion and transaction management",
    version="0.3.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Catch unhandled exceptions and return structured JSON error with CORS headers."""
    logger.exception("Unhandled error on %s %s: %s", request.method, request.url.path, exc)
    headers: dict[str, str] = {}
    origin = request.headers.get("origin")
    allowed = settings.cors_origins_list
    if origin and ("*" in allowed or origin in allowed):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"
        headers["Vary"] = "Origin"
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal Server Error: {str(exc)}"},
        headers=headers,
    )


# All /api routes require authentication (when auth is enabled)
_auth = [Depends(verify_jwt)]

app.include_router(accounts.router, prefix="/api/accounts", tags=["accounts"], dependencies=_auth)
app.include_router(imports.router, prefix="/api/imports", tags=["imports"], dependencies=_auth)
app.include_router(transactions.router, prefix="/api/transactions", tags=["transactions"], dependencies=_auth)
app.include_router(analytics.router, prefix="/api/analytics", tags=["analytics"], dependencies=_auth)
app.include_router(budgets.router, prefix="/api/budgets", tags=["budgets"], dependencies=_auth)
app.include_router(ai.router, prefix="/api/ai", tags=["ai"], dependencies=_auth)
app.include_router(audit.router, prefix="/api/audit", tags=["audit"], dependencies=_auth)
# Gmail callback is intentionally public; protected Gmail endpoints declare auth
# dependencies individually and validate the Supabase user subject.
app.include_router(gmail.router, prefix="/api/gmail", tags=["gmail"])


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/health/db")
def health_db():
    """Diagnostic endpoint to verify database connectivity and required schema columns."""
    try:
        from app.database import engine
        from sqlalchemy import inspect, text
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        inspector = inspect(engine)
        txn_cols = {c["name"] for c in inspector.get_columns("transactions")} if inspector.has_table("transactions") else set()
        imp_cols = {c["name"] for c in inspector.get_columns("statement_imports")} if inspector.has_table("statement_imports") else set()
        missing = []
        if "source_provenance" not in txn_cols:
            missing.append("transactions.source_provenance")
        for col in ("reconciled_rows", "updated_rows", "ambiguous_rows"):
            if col not in imp_cols:
                missing.append(f"statement_imports.{col}")
        return {
            "status": "connected",
            "database": "healthy",
            "schema_ready": len(missing) == 0,
            "missing_columns": missing,
        }
    except Exception as e:
        return {"status": "error", "error_type": type(e).__name__, "detail": str(e)}

