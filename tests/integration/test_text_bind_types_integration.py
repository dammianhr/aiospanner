"""The typed binds of a ``text()`` statement run on Spanner with their declared type.

Before the dialect declared them, ``bindparam(type_=JSON)`` reached Spanner as a
``STRING`` and a ``Vector`` as an ``ARRAY<FLOAT64>``, and the functions that
need the real type rejected the statement.
"""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import JSON, BigInteger, Column, MetaData, Table, bindparam, insert, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner.sqlalchemy import ARRAY, FLOAT32, Vector

pytestmark = pytest.mark.integration

metadata = MetaData()
points = Table(
    "text_bind_points",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("embedding", Vector(2)),
    Column("doubles", ARRAY(FLOAT32)),
)
pg_metadata = MetaData()
pg_points = Table(
    "text_bind_points",
    pg_metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("embedding", Vector(2)),
)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def database_path(spanner_database_factory):
    path = await spanner_database_factory()
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
        await conn.execute(insert(points), [{"id": 1, "embedding": [1.0, 0.0]}])
    await engine.dispose()
    return path


@pytest_asyncio.fixture(params=["native", "threaded"])
async def engine(request: pytest.FixtureRequest, database_path) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(f"spanner+aiospanner:///{database_path}?backend={request.param}")
    yield engine
    await engine.dispose()


async def test_a_json_bind_is_a_json_value(engine: AsyncEngine) -> None:
    statement = text("SELECT JSON_TYPE(:doc) AS kind").bindparams(bindparam("doc", type_=JSON))
    async with engine.connect() as conn:
        assert (await conn.execute(statement, {"doc": {"a": 1}})).scalar_one() == "object"
        assert (await conn.execute(statement, {"doc": [1, 2]})).scalar_one() == "array"


async def test_a_vector_bind_is_float32(engine: AsyncEngine) -> None:
    statement = text(
        "SELECT COSINE_DISTANCE(embedding, :query) AS distance FROM text_bind_points"
    ).bindparams(bindparam("query", type_=Vector(2)))
    async with engine.connect() as conn:
        distance = (await conn.execute(statement, {"query": [1.0, 0.0]})).scalar_one()
    assert distance == pytest.approx(0.0)


async def test_an_untyped_list_is_still_inferred_as_float64(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        result = await conn.execute(text("SELECT ARRAY_LENGTH(:xs) AS n"), {"xs": [1.0, 2.0, 3.0]})
    assert result.scalar_one() == 3


async def test_a_typed_bind_in_an_insert_is_stored(engine: AsyncEngine) -> None:
    statement = text(
        "INSERT INTO text_bind_points (id, embedding) VALUES (:id, :embedding)"
    ).bindparams(bindparam("embedding", type_=Vector(2)))
    async with engine.begin() as conn:
        await conn.execute(
            statement, [{"id": 10, "embedding": [0.5, 0.5]}, {"id": 11, "embedding": [0.0, 1.0]}]
        )
        rows = (
            await conn.execute(text("SELECT id FROM text_bind_points WHERE id >= 10 ORDER BY id"))
        ).all()
        await conn.execute(text("DELETE FROM text_bind_points WHERE id >= 10"))
    assert rows == [(10,), (11,)]


@pytest_asyncio.fixture(params=["native", "threaded"])
async def pg_engine(
    request: pytest.FixtureRequest, spanner_pg_database_path
) -> AsyncIterator[AsyncEngine]:
    url = f"spanner+aiospanner:///{spanner_pg_database_path}?backend={request.param}&dialect=postgresql"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(pg_metadata.create_all)
        await conn.execute(insert(pg_points), [{"id": 1, "embedding": [1.0, 0.0]}])
    yield engine
    await engine.dispose()


async def test_a_vector_bind_is_float32_on_postgresql(pg_engine: AsyncEngine) -> None:
    statement = text(
        "SELECT spanner.cosine_distance(embedding, :query) FROM text_bind_points"
    ).bindparams(bindparam("query", type_=Vector(2)))
    async with pg_engine.connect() as conn:
        distance = (await conn.execute(statement, {"query": [1.0, 0.0]})).scalar_one()
    assert distance == pytest.approx(0.0)
