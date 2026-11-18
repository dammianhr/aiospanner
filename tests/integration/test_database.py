import asyncio
import datetime as dt
import decimal
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from google.cloud.spanner_v1 import param_types

from aiospanner import (
    BatchLimits,
    Database,
    IntegrityError,
    Mutation,
    ProgrammingError,
    ReadOptions,
    ReadWriteTransaction,
    Statement,
    TransactionAbortedError,
    TransactionOptions,
)

pytestmark = pytest.mark.integration

SCHEMA = [
    """CREATE TABLE things (
        id INT64 NOT NULL,
        name STRING(MAX),
        active BOOL,
        score FLOAT64,
        price NUMERIC,
        meta JSON,
        data BYTES(MAX),
        day DATE,
        created TIMESTAMP,
        uid UUID,
        tags ARRAY<STRING(MAX)>,
        embedding ARRAY<FLOAT32>(vector_length=>3),
    ) PRIMARY KEY (id)""",
    "CREATE TABLE counters (name STRING(64) NOT NULL, value INT64 NOT NULL) PRIMARY KEY (name)",
]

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


@pytest_asyncio.fixture(params=["native", "threaded"])
async def db(request: pytest.FixtureRequest, spanner_database_factory) -> AsyncIterator[Database]:
    path = await spanner_database_factory(SCHEMA)
    async with Database.from_path(path, backend=request.param) as database:
        yield database


def _row(i: int) -> tuple:
    return (
        i,
        f"name-{i}",
        i % 2 == 0,
        i * 1.5,
        decimal.Decimal(f"{i}.25"),
        {"i": i, "nested": [1, 2]},
        bytes([i % 256, 255]),
        dt.date(2026, 1, 1 + i % 28),
        dt.datetime(2026, 1, 1, 12, i % 60, tzinfo=dt.UTC),
        uuid.UUID(int=i),
        ["a", "b"],
        [1.0, float(i), 0.0],
    )


async def test_mutations_round_trip_every_type(db: Database) -> None:
    result = await db.insert("things", COLUMNS, [_row(1), _row(2)])
    assert (result.rows, result.commits) == (2, 1)
    rows = await db.execute(f"SELECT {', '.join(COLUMNS)} FROM things ORDER BY id")
    assert rows.keys == COLUMNS
    assert rows.rows[0] == _row(1)
    assert rows.mappings()[1]["meta"] == {"i": 2, "nested": [1, 2]}


async def test_query_parameters_are_typed(db: Database) -> None:
    await db.insert("things", COLUMNS, [_row(i) for i in range(5)])
    result = await db.execute(
        "SELECT id FROM things WHERE uid = @uid OR data = @data OR price = @price ORDER BY id",
        {"uid": uuid.UUID(int=1), "data": bytes([2, 255]), "price": decimal.Decimal("3.25")},
    )
    assert result.scalars() == [1, 2, 3]
    nearest = await db.execute(
        "SELECT id FROM things ORDER BY COSINE_DISTANCE(embedding, @q) LIMIT 1",
        {"q": [1.0, 4.0, 0.0]},
        param_types={"q": param_types.Array(param_types.FLOAT32)},
    )
    assert nearest.scalar() == 4


async def test_batched_writes_split_commits(db: Database) -> None:
    rows = [(i, f"n{i}") for i in range(25)]
    result = await db.insert_or_update(
        "things", ["id", "name"], rows, limits=BatchLimits(max_mutations=20), concurrency=3
    )
    assert (result.rows, result.commits) == (25, 3)
    assert all(ts is not None for ts in result.commit_timestamps)
    assert (await db.execute("SELECT COUNT(*) FROM things")).scalar() == 25
    with pytest.raises(ValueError, match="atomic"):
        await db.insert(
            "things",
            ["id"],
            [(i,) for i in range(100, 130)],
            atomic=True,
            limits=BatchLimits(max_mutations=10),
        )
    deleted = await db.delete("things", [(i,) for i in range(10)], limits=BatchLimits(max_rows=4))
    assert (deleted.rows, deleted.commits) == (10, 3)
    await db.delete_all("things")
    assert (await db.execute("SELECT COUNT(*) FROM things")).scalar() == 0


async def test_streaming_and_snapshot(db: Database) -> None:
    await db.insert("things", ["id", "name"], [(i, str(i)) for i in range(1200)])
    streamed = [row async for row in db.stream("SELECT id FROM things ORDER BY id")]
    assert len(streamed) == 1200
    assert streamed[-1] == (1199,)
    async with db.snapshot(ReadOptions(exact_staleness=dt.timedelta(0))) as snapshot:
        first = await snapshot.execute_sql("SELECT COUNT(*) FROM things")
        second = await snapshot.execute_sql("SELECT MAX(id) FROM things", request_tag="t=max")
    assert (first.scalar(), second.scalar()) == (1200, 1199)


async def test_transaction_commits_and_rolls_back(db: Database) -> None:
    options = TransactionOptions(transaction_tag="app=tests", priority="high")
    async with db.transaction(options) as txn:
        assert not txn.has_writes
        await txn.execute_update(
            "INSERT INTO things (id, name) VALUES (@id, @name)", {"id": 1, "name": "a"}
        )
        returned = await txn.execute_sql(
            "INSERT INTO things (id, name) VALUES (2, 'b') THEN RETURN id, name"
        )
        assert returned.rows == [(2, "b")]
        assert returned.row_count == 1
        counts = await txn.batch_update(
            [
                Statement("UPDATE things SET active = @a WHERE id = 1", {"a": True}),
                Statement("UPDATE things SET active = FALSE WHERE id > 1"),
            ]
        )
        assert counts == [1, 1]
        txn.buffer([Mutation.insert("things", ["id", "name"], [(3, "c")])])
        assert txn.has_writes

    with pytest.raises(RuntimeError, match="boom"):
        async with db.transaction() as txn:
            await txn.execute_update("DELETE FROM things WHERE TRUE")
            raise RuntimeError("boom")
    assert (await db.execute("SELECT COUNT(*) FROM things")).scalar() == 3

    async with db.transaction() as txn:
        pass  # nothing executed: commit is a no-op


async def test_batch_update_reports_failed_statement(db: Database) -> None:
    await db.insert("things", ["id"], [(1,)])
    with pytest.raises(IntegrityError, match="statement 1 failed"):
        async with db.transaction() as txn:
            await txn.batch_update(
                [
                    Statement("UPDATE things SET name = 'x' WHERE id = 1"),
                    Statement("INSERT INTO things (id) VALUES (1)"),
                ]
            )


async def test_run_in_transaction_retries_aborts(db: Database) -> None:
    await db.insert("counters", ["name", "value"], [("hits", 0)])
    attempts = 0

    async def increment(txn: ReadWriteTransaction) -> int:
        nonlocal attempts
        attempts += 1
        current = (await txn.execute_sql("SELECT value FROM counters WHERE name = 'hits'")).scalar()
        await asyncio.sleep(0.01)
        return await txn.execute_update(
            "UPDATE counters SET value = @v WHERE name = 'hits'", {"v": current + 1}
        )

    results = await asyncio.gather(*(db.run_in_transaction(increment) for _ in range(5)))
    assert results == [1] * 5
    assert (await db.execute("SELECT value FROM counters")).scalar() == 5
    assert attempts > 5  # the emulator aborts concurrent read-write transactions


async def test_unretried_abort_surfaces(db: Database) -> None:
    await db.insert("counters", ["name", "value"], [("x", 0)])
    first = await db.backend.begin()
    second = await db.backend.begin()
    try:
        await first.execute_update("UPDATE counters SET value = 1 WHERE name = 'x'")
        with pytest.raises(TransactionAbortedError):
            await second.execute_update("UPDATE counters SET value = 2 WHERE name = 'x'")
            await second.commit()
        await first.commit()
    finally:
        await second.rollback()
        await first.rollback()


async def test_errors_are_translated(db: Database) -> None:
    await db.insert("things", ["id"], [(1,)])
    with pytest.raises(IntegrityError):
        await db.insert("things", ["id"], [(1,)])
    with pytest.raises(ProgrammingError):
        await db.execute("SELECT nope FROM things")


async def test_batch_write_partitioned_dml_and_ddl(db: Database) -> None:
    groups = [[Mutation.insert("things", ["id", "name"], [(i, "g")])] for i in range(4)]
    results = await db.batch_write(groups)
    assert sorted(i for r in results for i in r.indexes) == [0, 1, 2, 3]
    assert all(r.ok for r in results)
    updated = await db.execute_partitioned_dml(
        "UPDATE things SET name = @n WHERE name = 'g'", {"n": "h"}
    )
    assert updated == 4
    await db.update_ddl(["CREATE INDEX things_by_name ON things(name)"])
    indexed = await db.execute(
        "SELECT COUNT(*) FROM things@{FORCE_INDEX=things_by_name} WHERE name = 'h'"
    )
    assert indexed.scalar() == 4
    await db.ping()
