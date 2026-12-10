"""Add the country of a singer

The column is added empty, filled for the rows that exist, and only then made
NOT NULL. Spanner applies DDL and DML in separate transactions, so the last
step runs in an autocommit block: Alembic commits what came before it, and the
DDL inside runs on its own.

Revision ID: 0002
Revises: 0001
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("singers", sa.Column("country", sa.String(length=2), nullable=True))
    op.execute("UPDATE singers SET country = 'AR' WHERE country IS NULL")
    with op.get_context().autocommit_block():
        op.alter_column("singers", "country", existing_type=sa.String(length=2), nullable=False)


def downgrade() -> None:
    op.drop_column("singers", "country")
