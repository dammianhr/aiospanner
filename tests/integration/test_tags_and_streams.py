"""End-to-end checks, on both backends, of two behaviors that unit tests only simulate.

- The ``request_tag`` of a multi-row ``INSERT`` reaches every statement
  SQLAlchemy splits it into (insertmanyvalues).
- ``Database.stream()`` releases its snapshot when the consumer stops early or
  is cancelled, and the backend keeps working afterwards.

The emulator does not report request tags, so the tag test records what reaches
the DB-API cursor while the statements run for real.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import BigInteger, Column, MetaData, String, Table, func, insert, select
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner import Database
from aiospanner.dbapi.connection import AsyncCursor

pytestmark = pytest.mark.integration

SCHEMA = ["CREATE TABLE tagged (id INT64 NOT NULL, label STRING(20)) PRIMARY KEY (id)"]

metadata = MetaData()
tagged = Table(
    "tagged",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("label", String(20)),
)

STREAM_ROWS = 1200  # more than one chunk of the threaded backend (500 rows)


@pytest.fixture(params=["native", "threaded"])
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest_asyncio.fixture
async def engine(backend: str, spanner_database_factory) -> AsyncIterator[AsyncEngine]:
    path = await spanner_database_factory(SCHEMA)
    engine = create_async_engine(f"spanner+aiospanner:///{path}?backend={backend}")
    yield engine
    await engine.dispose()
    await spanner_database_factory.drop(path)


@pytest_asyncio.fixture
async def db(backend: str, spanner_database_factory) -> AsyncIterator[Database]:
    path = await spanner_database_factory(SCHEMA)
    async with Database.from_path(path, backend=backend) as database:
        await database.insert("tagged", ["id", "label"], [(i, f"l{i}") for i in range(STREAM_ROWS)])
        yield database
    await spanner_database_factory.drop(path)


async def test_request_tag_reaches_every_insertmanyvalues_batch(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[str, str | None]] = []
    execute = AsyncCursor.execute

    async def recording_execute(self: AsyncCursor, operation: str, parameters=None) -> None:
        seen.append((operation, self.request_tag))
        await execute(self, operation, parameters)

    monkeypatch.setattr(AsyncCursor, "execute", recording_execute)

    rows = [{"id": number, "label": f"l{number}"} for number in range(5)]
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(tagged).returning(tagged.c.id, sort_by_parameter_order=True),
            rows,
            execution_options={"insertmanyvalues_page_size": 2, "request_tag": "bulk"},
        )
        assert result.scalars().all() == [0, 1, 2, 3, 4]
        assert (await conn.execute(select(func.count()).select_from(tagged))).scalar_one() == 5

    inserts = [tag for sql, tag in seen if sql.startswith("INSERT")]
    assert inserts == ["bulk", "bulk", "bulk"]  # 5 rows in pages of 2: three statements
    # The dialect's own first-connection check also runs a SELECT, untagged.
    selects = [
        tag for sql, tag in seen if sql.startswith("SELECT") and "information_schema" not in sql
    ]
    assert selects == [None]


async def test_stream_closed_early_releases_the_snapshot(db: Database) -> None:
    for _ in range(3):
        async with contextlib.aclosing(db.stream("SELECT id FROM tagged ORDER BY id")) as rows:
            first = [await anext(rows) for _ in range(3)]
        assert first == [(0,), (1,), (2,)]

    assert (await db.execute("SELECT COUNT(*) FROM tagged")).scalar() == STREAM_ROWS


async def test_cancelled_stream_leaves_the_backend_usable(db: Database) -> None:
    got_first_row = asyncio.Event()

    async def consume() -> None:
        async for _ in db.stream("SELECT id FROM tagged ORDER BY id"):
            got_first_row.set()
            await asyncio.sleep(0)  # yield to the loop so the cancellation can land

    for _ in range(3):
        got_first_row.clear()
        task = asyncio.create_task(consume())
        await asyncio.wait_for(got_first_row.wait(), timeout=30)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert (await db.execute("SELECT COUNT(*) FROM tagged")).scalar() == STREAM_ROWS
    streamed = [row async for row in db.stream("SELECT id FROM tagged ORDER BY id")]
    assert len(streamed) == STREAM_ROWS
