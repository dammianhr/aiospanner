"""Plain string server defaults on real Spanner, on both dialects.

The emulator and Spanner agree on the literals the dialect renders for a string default on a
numeric or boolean column; this checks that they take effect on the service: the rows that use
the default hold the value, and autogenerate finds no difference.
"""

import decimal
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner import DatabasePath
from aiospanner.sqlalchemy import FLOAT32

pytestmark = pytest.mark.cloud

Factory = Callable[..., Awaitable[DatabasePath]]

COLUMNS: Sequence[tuple[str, Any, str, Any]] = [
    ("big", sa.BigInteger, "0", 0),
    ("neg", sa.BigInteger, "-3", -3),
    ("dbl", sa.Float, "1.5", 1.5),
    ("negf", sa.Float, "-1.5", -1.5),
    ("huge", sa.Float, "1e22", 1e22),
    ("f32", FLOAT32(), "1.5", 1.5),
    ("num", sa.Numeric(10, 2), "2.50", decimal.Decimal("2.5")),
    ("expo", sa.Numeric, "1E-8", decimal.Decimal("1E-8")),
    ("flag", sa.Boolean, "true", True),
    ("off", sa.Boolean, "0", False),
    ("text", sa.String(20), "abc", "abc"),
]


@pytest.mark.parametrize("dialect", ["googlesql", "postgresql"])
async def test_string_defaults_take_effect_and_autogenerate_agrees(
    cloud_database_factory: Factory, dialect: str
) -> None:
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    path = await cloud_database_factory((), dialect=dialect)
    url = f"spanner+aiospanner:///{path}"
    if dialect == "postgresql":
        url += "?dialect=postgresql"
    md = sa.MetaData()
    defaults = sa.Table(
        "string_defaults",
        md,
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
        *(sa.Column(name, typ, server_default=default) for name, typ, default, _ in COLUMNS),
    )
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(md.create_all)
        async with engine.begin() as conn:  # DDL is not transactional: insert in a new one
            await conn.execute(sa.text("INSERT INTO string_defaults (id) VALUES (1)"))
            row = (await conn.execute(sa.select(defaults).where(defaults.c.id == 1))).one()
        for name, _, _, expected in COLUMNS:
            assert getattr(row, name) == expected, name

        def compare(conn: sa.Connection) -> list[Any]:
            context = MigrationContext.configure(
                conn, opts={"compare_type": True, "compare_server_default": True}
            )
            return compare_metadata(context, md)

        async with engine.connect() as conn:
            assert await conn.run_sync(compare) == []
    finally:
        await engine.dispose()
