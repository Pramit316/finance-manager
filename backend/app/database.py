"""SQLAlchemy database engine and session management."""

import logging

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import settings

logger = logging.getLogger(__name__)

engine = create_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
)

SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


class Base(DeclarativeBase):
    """Declarative base for all SQLAlchemy models."""
    pass


def ensure_schema_columns(bind_engine=None) -> None:
    """Idempotently create missing tables and additive columns on startup.

    Safe across concurrent worker processes and existing Supabase/PostgreSQL
    deployments where manual Alembic execution was skipped.
    """
    target = bind_engine or engine
    # Ensure all model classes are registered on Base.metadata before create_all
    import app.models  # noqa: F401

    Base.metadata.create_all(bind=target)
    dialect = target.dialect.name
    inspector = inspect(target)

    if dialect == "postgresql":
        with target.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            for enum_val in ("STANDARD_CHARTERED", "MANUAL", "GMAIL_TRANSACTION_ALERT"):
                try:
                    conn.execute(
                        text(
                            f"ALTER TYPE statement_source_enum ADD VALUE IF NOT EXISTS '{enum_val}'"
                        )
                    )
                except Exception as exc:
                    logger.debug("Skipping enum value check for %s: %s", enum_val, exc)

    def _add_column_if_missing(table_name: str, column_name: str, pg_ddl: str, generic_ddl: str) -> None:
        if not inspector.has_table(table_name):
            return
        existing = {col["name"] for col in inspector.get_columns(table_name)}
        if column_name in existing:
            return
        ddl = pg_ddl if dialect == "postgresql" else generic_ddl
        with target.begin() as conn:
            conn.execute(text(ddl))
        logger.info("Applied missing column %s.%s", table_name, column_name)

    _add_column_if_missing(
        "transactions",
        "source_provenance",
        "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS source_provenance JSONB",
        "ALTER TABLE transactions ADD COLUMN source_provenance JSON",
    )
    _add_column_if_missing(
        "transactions",
        "is_manual",
        "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS is_manual BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE transactions ADD COLUMN is_manual BOOLEAN NOT NULL DEFAULT 0",
    )
    _add_column_if_missing(
        "transactions",
        "payment_method",
        "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS payment_method VARCHAR(30)",
        "ALTER TABLE transactions ADD COLUMN payment_method VARCHAR(30)",
    )
    for col in ("reconciled_rows", "updated_rows", "ambiguous_rows"):
        _add_column_if_missing(
            "statement_imports",
            col,
            f"ALTER TABLE statement_imports ADD COLUMN IF NOT EXISTS {col} INTEGER NOT NULL DEFAULT 0",
            f"ALTER TABLE statement_imports ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0",
        )

    if dialect == "postgresql" and inspector.has_table("audit_revisions"):
        with target.begin() as conn:
            conn.execute(text("ALTER TABLE audit_revisions ALTER COLUMN finding_id DROP NOT NULL"))


def get_db() -> Session:
    """FastAPI dependency that yields a database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
