"""Plain string server defaults on numeric and boolean columns, on the emulator.

``server_default="0"`` used to render as ``'0'``, which Spanner rejects for an integer
column. The default is now read as a value of the column's type, and the rows that use it
get that value.
"""

import decimal
from collections.abc import AsyncIterator
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner.sqlalchemy import FLOAT32
from aiospanner.testing import create_database, drop_database

pytestmark = pytest.mark.integration

COLUMNS: list[tuple[str, Any, str, Any]] = [
    ("big", sa.BigInteger, "0", 0),
    ("small", sa.Integer, "7", 7),
    ("neg", sa.BigInteger, "-3", -3),
    ("dbl", sa.Float, "1.5", 1.5),
    ("whole", sa.Float, "2", 2.0),
    ("negf", sa.Float, "-1.5", -1.5),
    ("huge", sa.Float, "1e22", 1e22),
    ("tiny", sa.Float, "1e-07", 1e-07),
    ("f32", FLOAT32(), "1.5", 1.5),
    ("num", sa.Numeric(10, 2), "2.50", decimal.Decimal("2.5")),
    ("expo", sa.Numeric, "1E-8", decimal.Decimal("1E-8")),
    (
        "long",
        sa.Numeric,
        "12345678901234567.123456789",
        decimal.Decimal("12345678901234567.123456789"),
    ),
    ("flag", sa.Boolean, "true", True),
    ("off", sa.Boolean, "0", False),
    ("text", sa.String(20), "abc", "abc"),
]


def table(md: sa.MetaData) -> sa.Table:
    columns = [sa.Column(name, typ, server_default=default) for name, typ, default, _ in COLUMNS]
    return sa.Table(
        "defaults",
        md,
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
        *columns,
    )


@pytest.fixture(params=["googlesql", "postgresql"])
def dialect(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture(params=["native", "threaded"])
async def engine(dialect: str, request: pytest.FixtureRequest) -> AsyncIterator[AsyncEngine]:
    path = await create_database(dialect=dialect)
    url = f"spanner+aiospanner:///{path}?backend={request.param}"
    if dialect == "postgresql":
        url += "&dialect=postgresql"
    engine = create_async_engine(url)
    try:
        yield engine
    finally:
        await engine.dispose()
        await drop_database(path)


async def test_rows_take_the_default_as_a_value_of_the_column_type(engine: AsyncEngine) -> None:
    md = sa.MetaData()
    defaults = table(md)
    async with engine.begin() as conn:
        await conn.run_sync(md.create_all)
        await conn.execute(sa.text("INSERT INTO defaults (id) VALUES (1)"))
        row = (await conn.execute(sa.select(defaults).where(defaults.c.id == 1))).one()
    for name, _, _, expected in COLUMNS:
        value = getattr(row, name)
        assert value == expected, name
        assert type(value) is type(expected), name


async def test_autogenerate_sees_no_difference_for_these_defaults(engine: AsyncEngine) -> None:
    pytest.importorskip("alembic")
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    md = sa.MetaData()
    table(md)

    def compare(conn: sa.Connection) -> list[Any]:
        context = MigrationContext.configure(
            conn, opts={"compare_type": True, "compare_server_default": True}
        )
        return compare_metadata(context, md)

    async with engine.begin() as conn:
        await conn.run_sync(md.create_all)
    async with engine.connect() as conn:
        assert await conn.run_sync(compare) == []
