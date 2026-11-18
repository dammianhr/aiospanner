"""Stale reads on real Spanner: commit timestamps, exact and bounded staleness."""

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager

import pytest
import pytest_asyncio

from aiospanner import Database, DatabasePath, Mutation, ProgrammingError, ReadOptions

pytestmark = pytest.mark.cloud

BACKENDS = ["native", "threaded"]
STALENESS = dt.timedelta(seconds=5)
"""Staleness bound; the test waits a bit longer than this between two commits."""

Opener = Callable[..., AbstractAsyncContextManager[Database]]

SELECT_IDS = "SELECT id FROM stale WHERE id IN UNNEST(@ids) ORDER BY id"


@pytest_asyncio.fixture(scope="module", params=BACKENDS)
async def db(
    request: pytest.FixtureRequest, core_database_path: DatabasePath, open_cloud_database: Opener
) -> AsyncIterator[Database]:
    async with open_cloud_database(core_database_path, request.param) as database:
        yield database


async def _commit(db: Database, key: str) -> dt.datetime:
    result = await db.apply([Mutation.insert("stale", ["id", "v"], [(key, 1)])])
    assert result.commit_timestamp is not None
    return result.commit_timestamp


def _ids(*names: str) -> list[str]:
    run = uuid.uuid4().hex[:12]
    return [f"{run}-{name}" for name in names]


async def test_read_timestamp_sees_only_earlier_commits(db: Database) -> None:
    (key,) = _ids("a")
    committed = await _commit(db, key)
    assert committed.tzinfo is not None
    assert abs(dt.datetime.now(dt.UTC) - committed) < dt.timedelta(minutes=5)

    before = ReadOptions(read_timestamp=committed - dt.timedelta(microseconds=1))
    after = ReadOptions(read_timestamp=committed + dt.timedelta(milliseconds=1))
    assert (await db.execute(SELECT_IDS, {"ids": [key]}, options=before)).rows == []
    assert (await db.execute(SELECT_IDS, {"ids": [key]}, options=after)).scalars() == [key]

    written = await db.insert("stale", ["id", "v"], [(f"{key}-w", 1)])
    assert written.commit_timestamps[0] is not None
    assert written.commit_timestamps[0] > committed


async def test_exact_and_bounded_staleness(db: Database) -> None:
    old, new = _ids("old", "new")
    old_at = await _commit(db, old)
    await asyncio.sleep(STALENESS.total_seconds() + 1.5)
    new_at = await _commit(db, new)
    ids = {"ids": [old, new]}

    # Read STALENESS ago: after `old` committed, before `new` did.
    exact = ReadOptions(exact_staleness=STALENESS)
    assert (await db.execute(SELECT_IDS, ids, options=exact)).scalars() == [old]
    assert [row async for row in db.stream(SELECT_IDS, ids, options=exact)] == [(old,)]

    # Bounded staleness reads at or after now - STALENESS, so `old` is always visible.
    bounded = await db.execute(SELECT_IDS, ids, options=ReadOptions(max_staleness=STALENESS))
    assert old in bounded.scalars()
    at_least_new = ReadOptions(min_read_timestamp=new_at)
    assert (await db.execute(SELECT_IDS, ids, options=at_least_new)).scalars() == sorted([old, new])

    between = ReadOptions(read_timestamp=new_at - dt.timedelta(microseconds=1))
    assert (await db.execute(SELECT_IDS, ids, options=between)).scalars() == [old]
    assert old_at < new_at


async def test_snapshot_reads_one_timestamp(db: Database) -> None:
    first, second, third = _ids("first", "second", "third")
    first_at = await _commit(db, first)
    ids = {"ids": [first, second, third]}

    async with db.snapshot() as snapshot:
        before = await snapshot.execute_sql(SELECT_IDS, ids)
        await _commit(db, second)
        again = await snapshot.execute_sql(SELECT_IDS, ids, request_tag="case=snapshot")
    assert before.scalars() == again.scalars() == [first]
    assert (await db.execute(SELECT_IDS, ids)).scalars() == [first, second]

    pinned = ReadOptions(read_timestamp=first_at + dt.timedelta(microseconds=1))
    async with db.snapshot(pinned) as snapshot:
        await _commit(db, third)
        assert (await snapshot.execute_sql(SELECT_IDS, ids)).scalars() == [first]
        assert (await snapshot.execute_sql(SELECT_IDS, ids)).scalars() == [first]


@pytest.mark.parametrize(
    "options",
    [
        ReadOptions(max_staleness=dt.timedelta(seconds=10)),
        ReadOptions(min_read_timestamp=dt.datetime(2026, 1, 1, tzinfo=dt.UTC)),
    ],
    ids=["max_staleness", "min_read_timestamp"],
)
async def test_bounded_staleness_rejected_in_multi_use_snapshot(
    db: Database, options: ReadOptions
) -> None:
    with pytest.raises(ProgrammingError, match="single-use"):
        async with db.snapshot(options) as snapshot:
            await snapshot.execute_sql("SELECT 1")
