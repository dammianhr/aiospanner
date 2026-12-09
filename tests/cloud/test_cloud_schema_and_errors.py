"""Behaviors the emulator does not reproduce: dropping indexed tables, lone offsets and error classes."""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import (
    BigInteger,
    Column,
    Index,
    MetaData,
    String,
    Table,
    exc,
    insert,
    inspect,
    literal,
    select,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner import DatabasePath

pytestmark = pytest.mark.cloud

metadata = MetaData()
pets = Table(
    "cloud_pets",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("name", String(20), nullable=False),
    Column("code", String(10), unique=True),
    Column("label", String(10)),
    Index("cloud_pets_by_label", "label"),
)


@pytest_asyncio.fixture(params=["native", "threaded"])
async def engine(
    request: pytest.FixtureRequest, cloud_database_factory
) -> AsyncIterator[AsyncEngine]:
    path: DatabasePath = await cloud_database_factory()
    engine = create_async_engine(f"spanner+aiospanner:///{path}?backend={request.param}")
    yield engine
    await engine.dispose()


async def test_drop_all_drops_a_table_that_has_indexes(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    async with engine.begin() as conn:
        await conn.run_sync(metadata.drop_all)
    async with engine.connect() as conn:
        assert not await conn.run_sync(lambda sync: inspect(sync).has_table("cloud_pets"))


async def test_offset_without_limit_does_not_overflow(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.execute(insert(pets), [{"id": i, "name": f"p{i}"} for i in range(4)])
    async with engine.connect() as conn:
        rows = await conn.execute(select(pets.c.name).order_by(pets.c.id).offset(3))
        assert rows.scalars().all() == ["p3"]


async def test_a_null_in_a_not_null_column_is_an_integrity_error(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    with pytest.raises(exc.IntegrityError, match="must not be NULL"):
        async with engine.begin() as conn:
            await conn.execute(insert(pets).values(id=1, name=None))


async def test_a_duplicate_schema_object_is_a_programming_error(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    index = next(i for i in pets.indexes if i.name == "cloud_pets_by_label")
    # DDL is applied when the block exits, so the error surfaces there.
    with pytest.raises(exc.ProgrammingError, match="Duplicate name"):
        async with engine.begin() as conn:
            await conn.run_sync(index.create)


async def test_integer_floor_division_rounds_down_like_python(engine: AsyncEngine) -> None:
    pairs = [(7, 2), (-7, 2), (7, -2), (-7, -2), (6, 3), (-6, 3), (0, 5)]
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(*[literal(a, BigInteger) // literal(b, BigInteger) for a, b in pairs])
        )
        assert list(rows.one()) == [a // b for a, b in pairs]
