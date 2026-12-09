import asyncio
import datetime as dt
import decimal
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from google.cloud.spanner_v1 import JsonObject, param_types

from aiospanner import (
    BatchLimits,
    Database,
    DataError,
    IntegrityError,
    InterfaceError,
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
    "CREATE TABLE owners (id INT64 NOT NULL) PRIMARY KEY (id)",
    """CREATE TABLE pets (
        id INT64 NOT NULL,
        owner_id INT64,
        tag STRING(8),
        age INT64,
        name STRING(8) NOT NULL DEFAULT ('pet'),
        CONSTRAINT fk_owner FOREIGN KEY (owner_id) REFERENCES owners (id),
        CONSTRAINT ck_age CHECK (age >= 0),
    ) PRIMARY KEY (id)""",
    "CREATE UNIQUE NULL_FILTERED INDEX uq_pets_tag ON pets (tag)",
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
    await spanner_database_factory.drop(path)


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


async def test_column_types_convert_mutation_values(db: Database) -> None:
    # Spanner rejects an int for FLOAT64 and a float for NUMERIC in a mutation.
    with pytest.raises(ProgrammingError):
        await db.insert("things", ["id", "score"], [(1, 2)])
    await db.insert(
        "things",
        ["id", "score", "price"],
        [(1, 2, 1.25)],
        column_types={"score": param_types.FLOAT64, "price": param_types.NUMERIC},
    )
    row = (await db.execute("SELECT score, price FROM things WHERE id = 1")).rows[0]
    assert row == (2.0, decimal.Decimal("1.25"))
    await db.apply(
        [
            Mutation.update(
                "things", ["id", "score"], [(1, 3)], column_types={"score": param_types.FLOAT64}
            )
        ]
    )
    assert (await db.execute("SELECT score FROM things WHERE id = 1")).scalar() == 3.0
    with pytest.raises(ValueError, match="column_types"):
        Mutation.insert("things", ["id"], [(2,)], column_types={"score": param_types.FLOAT64})


async def test_mixed_insert_commit_applies_and_rejects_duplicates(db: Database) -> None:
    result = await db.apply(
        [Mutation.insert("things", ["id", "name"], [(1, "a")]), Mutation.delete("owners", [(9,)])]
    )
    assert result.commit_timestamp is not None
    with pytest.raises(IntegrityError):
        await db.insert("things", ["id", "name"], [(1, "again")])
    assert (await db.execute("SELECT name FROM things WHERE id = 1")).scalar() == "a"


async def test_json_object_array_is_written_as_an_array(db: Database) -> None:
    await db.insert("things", ["id", "meta"], [(1, JsonObject([1, 2, "x"]))])
    assert (await db.execute("SELECT meta FROM things WHERE id = 1")).scalar() == [1, 2, "x"]


async def test_struct_fields_are_normalized(db: Database) -> None:
    result = await db.execute(
        """SELECT ARRAY(SELECT AS STRUCT b'x' AS b, JSON '{"k": 1}' AS j, 1 AS n)"""
    )
    assert result.scalar() == [[b"x", {"k": 1}, 1]]


async def test_call_timeouts_pass_through(db: Database) -> None:
    # The emulator answers within the millisecond that gRPC deadlines resolve
    # to, so a deadline that expires cannot be forced here: the unit tests
    # check that the timeout reaches every client call.
    assert (await db.execute("SELECT 1", options=ReadOptions(timeout=30))).scalar() == 1

    async def update(txn: ReadWriteTransaction) -> int:
        return await txn.execute_update("UPDATE counters SET value = 1 WHERE TRUE")

    assert await db.run_in_transaction(update, options=TransactionOptions(timeout=30)) == 0
    await db.update_ddl(["CREATE INDEX ix_counters_value ON counters (value)"], timeout=120)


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


async def test_streaming_converts_bytes_json_and_arrays(db: Database) -> None:
    await db.insert("things", COLUMNS, [_row(7)])
    rows = [row async for row in db.stream("SELECT data, meta, tags, id FROM things")]
    assert rows == [(bytes([7, 255]), {"i": 7, "nested": [1, 2]}, ["a", "b"], 7)]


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
    aborted: set[str] = set()

    async def increment(name: str, txn: ReadWriteTransaction) -> bool:
        try:
            await txn.execute_update("UPDATE counters SET value = value + 1 WHERE name = 'x'")
            await txn.commit()
        except TransactionAbortedError:
            aborted.add(name)
            return False
        return True

    try:
        # Both read the row before either writes it: their writes conflict, and
        # Spanner (and the emulator) aborts at least one of them. Two blind
        # writes would not conflict on Cloud Spanner, which serializes them.
        readers = {}
        for name, txn in (("first", first), ("second", second)):
            try:
                await txn.execute_sql("SELECT value FROM counters WHERE name = 'x'")
                readers[name] = txn
            except TransactionAbortedError:
                aborted.add(name)
        committed = sum(
            await asyncio.gather(*(increment(name, txn) for name, txn in readers.items()))
        )
    finally:
        await second.rollback()
        await first.rollback()
    assert aborted
    assert committed <= 1
    assert (await db.execute("SELECT value FROM counters WHERE name = 'x'")).scalar() == committed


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


async def _dml(db: Database, sql: str) -> int:
    async def work(txn: ReadWriteTransaction) -> int:
        return await txn.execute_update(sql)

    return await db.run_in_transaction(work)


@pytest.mark.parametrize(
    ("columns", "row", "dml"),
    [
        (["id"], (1,), "INSERT INTO pets (id) VALUES (1)"),
        (["id", "tag"], (2, "t1"), "INSERT INTO pets (id, tag) VALUES (2, 't1')"),
        (["id", "owner_id"], (3, 99), "INSERT INTO pets (id, owner_id) VALUES (3, 99)"),
        (["id", "age"], (4, -1), "INSERT INTO pets (id, age) VALUES (4, -1)"),
        (["id", "name"], (5, None), "INSERT INTO pets (id, name) VALUES (5, NULL)"),
    ],
    ids=["primary-key", "unique-index", "foreign-key", "check", "not-null"],
)
async def test_constraint_violations_are_integrity_errors(
    db: Database, columns: list[str], row: tuple, dml: str
) -> None:
    await db.insert("owners", ["id"], [(1,)])
    await db.insert("pets", ["id", "owner_id", "tag", "age"], [(1, 1, "t1", 3)])
    with pytest.raises(IntegrityError):
        await db.insert("pets", columns, [row])
    with pytest.raises(IntegrityError):
        await _dml(db, dml)


async def test_omitted_not_null_column_is_an_integrity_error(db: Database) -> None:
    with pytest.raises(IntegrityError):
        await db.insert("counters", ["name"], [("no value",)])
    with pytest.raises(IntegrityError):
        await _dml(db, "INSERT INTO counters (name) VALUES ('no value')")


async def test_value_too_long_is_a_data_error(db: Database) -> None:
    with pytest.raises(DataError):
        await db.insert("pets", ["id", "name"], [(1, "longer than eight")])


async def test_batch_update_aborts_are_retried(db: Database) -> None:
    # The emulator reports the abort as an RPC error. Spanner reports it in the
    # status of the response; tests/unit/test_core.py covers that path.
    await db.insert("counters", ["name", "value"], [("batch", 0)])
    attempts = 0

    async def increment(txn: ReadWriteTransaction) -> list[int]:
        nonlocal attempts
        attempts += 1
        counts = await txn.batch_update(
            [Statement("UPDATE counters SET value = value + 1 WHERE name = 'batch'")]
        )
        await asyncio.sleep(0.01)  # hold the lock so the other transactions conflict
        return counts

    results = await asyncio.gather(*(db.run_in_transaction(increment) for _ in range(4)))
    assert results == [[1]] * 4
    assert (await db.execute("SELECT value FROM counters WHERE name = 'batch'")).scalar() == 4
    assert attempts > 4  # the emulator aborts concurrent read-write transactions


async def test_commit_after_the_only_statement_failed(db: Database) -> None:
    await db.insert("things", ["id"], [(1,)])
    txn = await db.backend.begin()
    with pytest.raises(IntegrityError):
        await txn.execute_update("INSERT INTO things (id) VALUES (1)")
    assert not txn.has_writes  # a failed statement wrote nothing
    with pytest.raises(InterfaceError, match="cannot commit"):
        await txn.commit()
    await txn.rollback()


async def test_run_in_transaction_whose_only_statement_failed(db: Database) -> None:
    await db.insert("things", ["id"], [(1,)])

    async def work(txn: ReadWriteTransaction) -> None:
        with pytest.raises(IntegrityError):
            await txn.execute_update("INSERT INTO things (id) VALUES (1)")

    with pytest.raises(InterfaceError, match="cannot commit"):
        await db.run_in_transaction(work)


async def test_priority_and_tag_reach_statements_and_commits(db: Database) -> None:
    options = TransactionOptions(priority="low", transaction_tag="review")

    async def work(txn: ReadWriteTransaction) -> int:
        await txn.batch_update([Statement("INSERT INTO things (id) VALUES (1)")])
        return await txn.execute_update("INSERT INTO things (id) VALUES (2)", request_tag="insert")

    assert await db.run_in_transaction(work, options=options) == 1
    async with db.transaction(options) as txn:
        result = await txn.execute_sql("SELECT COUNT(*) FROM things")
        assert result.scalar() == 2
        await txn.execute_update("DELETE FROM things WHERE id = 2")
    assert (await db.execute("SELECT COUNT(*) FROM things")).scalar() == 1
