"""Add assistant conversation/action tables and make audit_revisions.finding_id nullable."""

from typing import Sequence, Union

from alembic import op

revision: str = "f1a2b3c4d5e6"
down_revision: Union[str, None] = "e9f1a3b5c7d9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("ALTER TABLE audit_revisions ALTER COLUMN finding_id DROP NOT NULL")
    op.execute("""
        CREATE TABLE IF NOT EXISTS assistant_conversations (
            id UUID NOT NULL PRIMARY KEY,
            user_id VARCHAR(255) NOT NULL,
            title VARCHAR(255) NOT NULL DEFAULT 'New conversation',
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_assistant_conversations_user_id ON assistant_conversations (user_id)")
    op.execute("""
        CREATE TABLE IF NOT EXISTS assistant_messages (
            id UUID NOT NULL PRIMARY KEY,
            conversation_id UUID NOT NULL REFERENCES assistant_conversations(id) ON DELETE CASCADE,
            role VARCHAR(20) NOT NULL,
            content TEXT NOT NULL,
            metadata_json JSONB,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_assistant_messages_conversation_id ON assistant_messages (conversation_id)")
    op.execute("""
        CREATE TABLE IF NOT EXISTS assistant_pending_actions (
            id UUID NOT NULL PRIMARY KEY,
            conversation_id UUID NOT NULL REFERENCES assistant_conversations(id) ON DELETE CASCADE,
            user_id VARCHAR(255) NOT NULL,
            action_type VARCHAR(60) NOT NULL,
            status VARCHAR(30) NOT NULL DEFAULT 'PENDING',
            target_ids JSONB NOT NULL,
            params JSONB NOT NULL,
            preview_snapshot JSONB NOT NULL,
            executed_revision_id UUID REFERENCES audit_revisions(id),
            created_at TIMESTAMP WITH TIME ZONE NOT NULL,
            confirmed_at TIMESTAMP WITH TIME ZONE
        )
    """)
    op.execute("CREATE INDEX IF NOT EXISTS ix_assistant_pending_actions_user_id ON assistant_pending_actions (user_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_assistant_pending_actions_conversation_id ON assistant_pending_actions (conversation_id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS assistant_pending_actions")
    op.execute("DROP TABLE IF EXISTS assistant_messages")
    op.execute("DROP TABLE IF EXISTS assistant_conversations")
