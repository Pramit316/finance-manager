"""Add transaction source_provenance and statement_import reconciliation counts."""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "d8e0f2a4b6c8"
down_revision: Union[str, None] = "c7d9e1f3a5b7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS source_provenance JSONB"
    )
    op.execute(
        "ALTER TABLE statement_imports ADD COLUMN IF NOT EXISTS reconciled_rows INTEGER NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE statement_imports ADD COLUMN IF NOT EXISTS updated_rows INTEGER NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE statement_imports ADD COLUMN IF NOT EXISTS ambiguous_rows INTEGER NOT NULL DEFAULT 0"
    )


def downgrade() -> None:
    op.drop_column("statement_imports", "ambiguous_rows")
    op.drop_column("statement_imports", "updated_rows")
    op.drop_column("statement_imports", "reconciled_rows")
    op.drop_column("transactions", "source_provenance")
