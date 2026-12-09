"""Create singers and albums

Revision ID: 0001
Revises:
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "singers",
        sa.Column("singer_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.PrimaryKeyConstraint("singer_id"),
    )
    op.create_table(
        "albums",
        sa.Column("singer_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("album_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.PrimaryKeyConstraint("singer_id", "album_id"),
        spanner_interleave_in="singers",
        spanner_interleave_on_delete_cascade=True,
    )
    op.create_index("albums_by_title", "albums", ["title"])


def downgrade() -> None:
    op.drop_index("albums_by_title", table_name="albums")
    op.drop_table("albums")
    op.drop_table("singers")
