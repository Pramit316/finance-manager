"""Add audit_findings and audit_revisions tables for AI Audit workflow."""

from typing import Sequence, Union

from alembic import op

revision: str = "e9f1a3b5c7d9"
down_revision: Union[str, None] = "d8e0f2a4b6c8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS audit_findings (
            id UUID NOT NULL PRIMARY KEY,
            account_id UUID REFERENCES accounts(id),
            transaction_id UUID,
            related_transaction_id UUID,
            finding_type VARCHAR(60) NOT NULL,
            severity VARCHAR(20) NOT NULL DEFAULT 'MEDIUM',
            status VARCHAR(30) NOT NULL DEFAULT 'OPEN',
            title VARCHAR(300) NOT NULL,
            explanation TEXT NOT NULL,
            suggested_action VARCHAR(60) NOT NULL,
            proposed_patch JSONB,
            confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0,
            detector_source VARCHAR(30) NOT NULL DEFAULT 'DETERMINISTIC',
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_audit_findings_status ON audit_findings (status)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_audit_findings_transaction_id ON audit_findings (transaction_id)")
    op.execute("""
        CREATE TABLE IF NOT EXISTS audit_revisions (
            id UUID NOT NULL PRIMARY KEY,
            finding_id UUID NOT NULL REFERENCES audit_findings(id),
            action_type VARCHAR(60) NOT NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'APPLIED',
            before_snapshot JSONB NOT NULL,
            after_snapshot JSONB NOT NULL,
            applied_by VARCHAR(255) NOT NULL,
            applied_at TIMESTAMP WITH TIME ZONE NOT NULL,
            rolled_back_at TIMESTAMP WITH TIME ZONE
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_audit_revisions_finding_id ON audit_revisions (finding_id)")


def downgrade() -> None:
    op.drop_index("ix_audit_revisions_finding_id", table_name="audit_revisions")
    op.drop_table("audit_revisions")
    op.drop_index("ix_audit_findings_transaction_id", table_name="audit_findings")
    op.drop_index("ix_audit_findings_status", table_name="audit_findings")
    op.drop_table("audit_findings")
