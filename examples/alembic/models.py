"""The schema the migrations lead to: Alembic compares it with the database.

``alembic revision --autogenerate`` writes a migration from the difference between
this metadata and the database, and the test of this example checks that the
migrations in ``versions/`` leave no difference.
"""

from sqlalchemy import BigInteger, Column, Index, MetaData, String, Table

metadata = MetaData()

singers = Table(
    "singers",
    metadata,
    Column("singer_id", BigInteger, primary_key=True, autoincrement=False),
    Column("name", String(100), nullable=False),
    Column("country", String(2), nullable=False),
)

albums = Table(
    "albums",
    metadata,
    Column("singer_id", BigInteger, primary_key=True, autoincrement=False),
    Column("album_id", BigInteger, primary_key=True, autoincrement=False),
    Column("title", String(200), nullable=False),
    spanner_interleave_in="singers",
    spanner_interleave_on_delete_cascade=True,
)

Index("albums_by_title", albums.c.title)
