"""The data API on real Spanner: connectivity, types, bulk operations, DDL and errors."""

import asyncio
import datetime as dt
import decimal
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
import pytest_asyncio
from google.api_core import exceptions as gexc
from google.cloud.spanner_v1 import param_types

from aiospanner import (
    Database,
    DatabaseError,
    DatabasePath,
    IntegrityError,
    InterfaceError,
    Mutation,
    ProgrammingError,
)

pytestmark = pytest.mark.cloud

BACKENDS = ["native", "threaded"]
CLOSE_TIMEOUT = 15.0

Opener = Callable[..., AbstractAsyncContextManager[Database]]

COLUMNS = [
    "id",
    "name",
    "active",
    "score",
    "price",
    "meta",
    "data",
    "day",
    "created",
    "uid",
    "tags",
    "embedding",
]


@pytest_asyncio.fixture(scope="module", params=BACKENDS)
async def db(
    request: pytest.FixtureRequest, core_database_path: DatabasePath, open_cloud_database: Opener
) -> AsyncIterator[Database]:
    async with open_cloud_database(core_database_path, request.param) as database:
        yield database


def _keys(count: int) -> list[int]:
    """Return ``count`` consecutive INT64 keys no other test uses."""
    base = (uuid.uuid4().int >> 80) << 12
    return [base + offset for offset in range(count)]


def _thing(key: int, i: int) -> tuple[Any, ...]:
    return (
        key,
        f"name-{i}",
        i % 2 == 0,
        i * 1.5,
        decimal.Decimal(f"{i}.25"),
        {"i": i, "nested": [1, 2]},
        bytes([i % 256, 255]),
        dt.date(2026, 1, 1 + i % 28),
        dt.datetime(2026, 1, 1, 12, i % 60, tzinfo=dt.UTC),
        uuid.UUID(int=key),
        ["a", "b"],
        [1.0, float(i), 0.0],
    )


async def test_ping_execute_and_stream(db: Database) -> None:
    await db.ping()
    result = await db.execute("SELECT 1 AS one, 'x' AS letter, @n AS n", {"n": 5})
    assert result.keys == ["one", "letter", "n"]
    assert result.rows == [(1, "x", 5)]
    streamed = [
        row
        async for row in db.stream("SELECT n FROM UNNEST(GENERATE_ARRAY(1, 2500)) AS n ORDER BY n")
    ]
    assert streamed == [(n,) for n in range(1, 2501)]


async def test_round_trip_every_type(db: Database) -> None:
    keys = _keys(3)
    rows = [_thing(key, i) for i, key in enumerate(keys, start=1)]
    written = await db.insert("things", COLUMNS, rows)
    assert (written.rows, written.commits) == (3, 1)
    result = await db.execute(
        f"SELECT {', '.join(COLUMNS)} FROM things WHERE id IN UNNEST(@ids) ORDER BY id",
        {"ids": keys},
    )
    assert result.keys == COLUMNS
    assert result.rows == rows
    assert result.mappings()[1]["meta"] == {"i": 2, "nested": [1, 2]}

    typed = await db.execute(
        "SELECT id FROM things WHERE id IN UNNEST(@ids) "
        "AND (uid = @uid OR data = @data OR price = @price) ORDER BY id",
        {
            "ids": keys,
            "uid": uuid.UUID(int=keys[0]),
            "data": bytes([2, 255]),
            "price": decimal.Decimal("3.25"),
        },
    )
    assert typed.scalars() == keys
    nearest = await db.execute(
        "SELECT id FROM things WHERE id IN UNNEST(@ids) "
        "ORDER BY COSINE_DISTANCE(embedding, @q) LIMIT 1",
        {"ids": keys, "q": [1.0, 2.0, 0.0]},
        param_types={"q": param_types.Array(param_types.FLOAT32)},
    )
    assert nearest.scalar() == keys[1]


@pytest.mark.parametrize("backend", BACKENDS)
async def test_close_completes_within_timeout(
    backend: str, core_database_path: DatabasePath
) -> None:
    database = Database.from_path(core_database_path, backend=backend, emulator_host=None)
    try:
        await database.open()
        await database.ping()
        async with database.transaction() as txn:
            await txn.execute_sql("SELECT COUNT(*) FROM counters")
        await asyncio.wait_for(database.close(), CLOSE_TIMEOUT)
        await asyncio.wait_for(database.close(), CLOSE_TIMEOUT)  # idempotent
        with pytest.raises(InterfaceError, match="not open"):
            await database.ping()
    finally:
        # A no-op once the test closed it; releases the client if it failed earlier.
        await asyncio.wait_for(database.close(), CLOSE_TIMEOUT)


async def test_batch_write_reports_each_group(db: Database) -> None:
    keys = _keys(4)
    await db.insert("things", ["id", "name"], [(keys[3], "existing")])
    groups = [
        [Mutation.insert("things", ["id", "name"], [(keys[0], "g0")])],
        [Mutation.insert("things", ["id", "name"], [(keys[1], "g1"), (keys[2], "g1")])],
        [Mutation.insert("things", ["id", "name"], [(keys[3], "duplicate")])],
    ]
    results = await db.batch_write(groups, raise_on_error=False)
    by_group = {index: result for result in results for index in result.indexes}
    assert sorted(by_group) == [0, 1, 2]
    assert by_group[0].ok
    assert by_group[1].ok
    assert by_group[0].commit_timestamp is not None
    assert by_group[1].commit_timestamp is not None
    assert not by_group[2].ok
    assert "already exists" in by_group[2].message.lower()
    assert by_group[2].commit_timestamp is None
    stored = await db.execute(
        "SELECT id, name FROM things WHERE id IN UNNEST(@ids) ORDER BY id", {"ids": keys}
    )
    assert stored.rows == [(keys[0], "g0"), (keys[1], "g1"), (keys[2], "g1"), (keys[3], "existing")]

    with pytest.raises(DatabaseError, match=r"groups \[0\]"):
        await db.batch_write([[Mutation.insert("things", ["id"], [(keys[0],)])]])


async def test_partitioned_dml_returns_row_count(db: Database) -> None:
    tag = f"pdml-{uuid.uuid4().hex}"
    keys = _keys(25)
    await db.insert("things", ["id", "name"], [(key, tag) for key in keys])
    updated = await db.execute_partitioned_dml(
        "UPDATE things SET active = TRUE WHERE name = @tag", {"tag": tag}
    )
    assert updated == 25
    count = await db.execute(
        "SELECT COUNT(*) FROM things WHERE name = @tag AND active", {"tag": tag}
    )
    assert count.scalar() == 25


async def test_update_ddl_adds_column_and_index(db: Database) -> None:
    table = f"ddl_{db.backend.config.backend}"
    index = f"{table}_by_note"
    await db.update_ddl(
        [
            f"ALTER TABLE {table} ADD COLUMN note STRING(64)",
            f"CREATE INDEX {index} ON {table}(note)",
        ]
    )
    columns = await db.execute(
        "SELECT COLUMN_NAME, SPANNER_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = '' AND TABLE_NAME = @t ORDER BY ORDINAL_POSITION",
        {"t": table},
    )
    assert columns.rows == [("id", "INT64"), ("note", "STRING(64)")]
    state = await db.execute(
        "SELECT INDEX_STATE FROM INFORMATION_SCHEMA.INDEXES "
        "WHERE TABLE_SCHEMA = '' AND TABLE_NAME = @t AND INDEX_NAME = @i",
        {"t": table, "i": index},
    )
    assert state.scalar() == "READ_WRITE"
    await db.insert(table, ["id", "note"], [(1, "a"), (2, "b"), (3, "a")])
    indexed = await db.execute(
        f"SELECT id FROM {table}@{{FORCE_INDEX={index}}} WHERE note = 'a' ORDER BY id"
    )
    assert indexed.scalars() == [1, 3]


async def test_real_errors_are_translated(db: Database) -> None:
    (key,) = _keys(1)
    await db.insert("things", ["id"], [(key,)])

    with pytest.raises(IntegrityError) as duplicate_mutation:
        await db.insert("things", ["id"], [(key,)])
    assert isinstance(duplicate_mutation.value.__cause__, gexc.AlreadyExists)

    with pytest.raises(IntegrityError) as duplicate_dml:
        async with db.transaction() as txn:
            await txn.execute_update("INSERT INTO things (id) VALUES (@id)", {"id": key})
    assert isinstance(duplicate_dml.value.__cause__, gexc.AlreadyExists)

    with pytest.raises(ProgrammingError, match=r"(?i)syntax error") as syntax:
        await db.execute("SELEC id FROM things")
    assert isinstance(syntax.value.__cause__, gexc.InvalidArgument)

    with pytest.raises(ProgrammingError, match=r"(?i)not found") as unknown:
        await db.execute("SELECT id FROM no_such_table")
    assert isinstance(unknown.value.__cause__, gexc.InvalidArgument)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_missing_database_is_translated(
    backend: str, core_database_path: DatabasePath, open_cloud_database: Opener
) -> None:
    missing = DatabasePath(
        core_database_path.project, core_database_path.instance, f"c{uuid.uuid4().hex[:12]}gone"
    )
    with pytest.raises(ProgrammingError, match=r"(?i)database not found") as info:
        async with open_cloud_database(missing, backend) as database:
            await asyncio.wait_for(database.ping(), 60)
    assert isinstance(info.value.__cause__, gexc.NotFound)
