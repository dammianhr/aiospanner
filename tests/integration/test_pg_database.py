"""The data API on a PostgreSQL-dialect emulator database.

The DB-API has its own tests in ``test_pg_connection.py``. Most tests here mirror
the ones of ``test_database.py`` for GoogleSQL databases.
"""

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
    DataError,
    IntegrityError,
    InterfaceError,
    Mutation,
    ProgrammingError,
    ReadOptions,
    ReadWriteTransaction,
    Statement,
    TransactionOptions,
    dbapi,
)

pytestmark = pytest.mark.integration

SCHEMA = [
    """CREATE TABLE things (
        id bigint NOT NULL,
        name character varying(20),
        price numeric,
        score double precision,
        meta jsonb,
        tags character varying[],
        uid uuid,
        data bytea,
        day date,
        created timestamptz,
        PRIMARY KEY (id)
    )""",
    "CREATE TABLE counters (name character varying(64) NOT NULL, value bigint NOT NULL, "
    "PRIMARY KEY (name))",
    "CREATE TABLE owners (id bigint NOT NULL, PRIMARY KEY (id))",
    """CREATE TABLE pets (
        id bigint NOT NULL,
        owner_id bigint,
        tag character varying(8),
        age bigint,
        name character varying(8) NOT NULL DEFAULT 'pet',
        CONSTRAINT fk_owner FOREIGN KEY (owner_id) REFERENCES owners (id),
        CONSTRAINT ck_age CHECK (age >= 0),
        PRIMARY KEY (id)
    )""",
    "CREATE UNIQUE INDEX uq_pets_tag ON pets (tag) WHERE tag IS NOT NULL",
]


@pytest_asyncio.fixture(params=["native", "threaded"])
async def db(request: pytest.FixtureRequest, spanner_database_factory) -> AsyncIterator[Database]:
    path = await spanner_database_factory(SCHEMA, dialect="postgresql")
    async with Database.from_path(path, backend=request.param, dialect="postgresql") as database:
        yield database
    await spanner_database_factory.drop(path)  # the emulator allows 100 databases per instance


async def test_mutations_round_trip(db: Database) -> None:
    columns = ["id", "name", "price", "meta", "tags", "uid", "data", "day", "created"]
    row = (
        1,
        "a",
        decimal.Decimal("1.5"),
        {"k": [1]},
        ["x", "y"],
        uuid.UUID(int=3),
        b"\x00\x01",
        dt.date(2026, 1, 2),
        dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC),
    )
    await db.insert("things", columns, [row])
    result = await db.execute(f"SELECT {', '.join(columns)} FROM things")
    assert result.rows[0] == row


async def test_dollar_parameters_infer_pg_types(db: Database) -> None:
    await db.execute_partitioned_dml("DELETE FROM things WHERE id > 100")  # no-op, valid DML
    async with db.transaction() as txn:
        await txn.execute_update(
            "INSERT INTO things (id, name, price, meta) VALUES ($1, $2, $3, $4)",
            {"p1": 1, "p2": "n", "p3": decimal.Decimal("2.25"), "p4": {"a": 1}},
        )
    result = await db.execute(
        "SELECT name, price, meta FROM things WHERE id = $1 AND price = $2",
        {"p1": 1, "p2": decimal.Decimal("2.25")},
    )
    assert result.rows == [("n", decimal.Decimal("2.25"), {"a": 1})]
    assert (await db.execute("SELECT id FROM things WHERE id = ANY($1)", {"p1": [1, 5]})).rows == [
        (1,)
    ]


async def test_float_binds_to_numeric_without_rounding(db: Database) -> None:
    async with db.transaction() as txn:
        await txn.execute_update(
            "INSERT INTO things (id, price) VALUES ($1, $2)", {"p1": 1, "p2": 0.1234567891234}
        )
    assert (await db.execute("SELECT price FROM things")).scalar() == decimal.Decimal(
        "0.1234567891234"
    )


async def test_dml_returning(db: Database) -> None:
    async with db.transaction() as txn:
        result = await txn.execute_sql(
            "INSERT INTO counters (name, value) VALUES ($1, $2) RETURNING value",
            {"p1": "hits", "p2": 5},
        )
        assert result.scalar() == 5


async def test_upsert_and_batch_update(db: Database) -> None:
    async with db.transaction() as txn:
        counts = await txn.batch_update(
            [
                Statement(
                    "INSERT INTO counters (name, value) VALUES ($1, $2)", {"p1": "a", "p2": 1}
                ),
                Statement(
                    "INSERT INTO counters (name, value) VALUES ($1, $2) "
                    "ON CONFLICT (name) DO UPDATE SET value = excluded.value",
                    {"p1": "a", "p2": 9},
                ),
            ]
        )
        assert counts == [1, 1]
    assert (await db.execute("SELECT value FROM counters")).scalar() == 9


async def test_duplicate_key_is_an_integrity_error(db: Database) -> None:
    await db.insert("counters", ["name", "value"], [("a", 1)])
    with pytest.raises(IntegrityError):
        await db.insert("counters", ["name", "value"], [("a", 2)])


async def test_googlesql_syntax_is_a_programming_error(db: Database) -> None:
    with pytest.raises(ProgrammingError):
        await db.execute("SELECT * FROM counters WHERE name = @name", {"name": "a"})


async def test_run_in_transaction_retries_aborts(db: Database) -> None:
    await db.insert("counters", ["name", "value"], [("hits", 0)])

    async def increment(txn: ReadWriteTransaction) -> int:
        current = (
            await txn.execute_sql("SELECT value FROM counters WHERE name = $1", {"p1": "hits"})
        ).scalar()
        await asyncio.sleep(0.01)
        return await txn.execute_update(
            "UPDATE counters SET value = $1 WHERE name = $2", {"p1": current + 1, "p2": "hits"}
        )

    await asyncio.gather(*(db.run_in_transaction(increment) for _ in range(4)))
    assert (await db.execute("SELECT value FROM counters")).scalar() == 4


async def test_partitioned_dml(db: Database) -> None:
    await db.insert("things", ["id", "name"], [(i, "old") for i in range(5)])
    count = await db.execute_partitioned_dml(
        "UPDATE things SET name = $1 WHERE name = $2", {"p1": "new", "p2": "old"}
    )
    assert count == 5
    assert (await db.execute("SELECT COUNT(*) FROM things WHERE name = 'new'")).scalar() == 5


async def test_dbapi_takes_positional_parameters_and_ddl(spanner_database_factory) -> None:
    path = await spanner_database_factory(SCHEMA, dialect="postgresql")
    connection = await dbapi.connect(path=str(path), dialect="postgresql")
    try:
        cursor = connection.cursor()
        await cursor.execute("INSERT INTO counters (name, value) VALUES ($1, $2)", ("a", 1))
        await cursor.executemany(
            "INSERT INTO counters (name, value) VALUES ($1, $2)", [("b", 2), ("c", 3)]
        )
        await connection.commit()
        await cursor.execute("SELECT name FROM counters WHERE value >= $1 ORDER BY name", (2,))
        assert await cursor.fetchall() == [("b",), ("c",)]
        # DDL, a quoted identifier and a dollar-quoted string do not split the script.
        await cursor.execute(
            'CREATE TABLE "Mixed" (id bigint NOT NULL, note text, PRIMARY KEY (id))'
        )
        await cursor.execute("SELECT $$a;b$$ AS note")
        assert await cursor.fetchall() == [("a;b",)]
        await cursor.close()
    finally:
        await connection.close()


async def test_dbapi_named_mapping_also_works(spanner_database_factory) -> None:
    path = await spanner_database_factory(SCHEMA, dialect="postgresql")
    connection = await dbapi.connect(path=str(path), dialect="postgresql")
    try:
        cursor = connection.cursor()
        await cursor.execute(
            "INSERT INTO counters (name, value) VALUES ($1, $2)", {"p1": "a", "p2": 1}
        )
        await connection.commit()
        await cursor.execute("SELECT value FROM counters WHERE name = $1", {"p1": "a"})
        assert (await cursor.fetchone()) == (1,)
    finally:
        await connection.close()


async def _dml(db: Database, sql: str) -> int:
    async def work(txn: ReadWriteTransaction) -> int:
        return await txn.execute_update(sql)

    return await db.run_in_transaction(work)


async def test_column_types_convert_mutation_values(db: Database) -> None:
    # Spanner rejects an int for double precision and a float for numeric in a mutation.
    with pytest.raises(ProgrammingError):
        await db.insert("things", ["id", "score"], [(1, 2)])
    with pytest.raises(ProgrammingError):
        await db.insert("things", ["id", "price"], [(1, 1.25)])
    await db.insert(
        "things",
        ["id", "score", "price"],
        [(1, 2, 1.25)],
        column_types={"score": param_types.FLOAT64, "price": param_types.PG_NUMERIC},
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


async def test_update_insert_or_update_replace_and_delete(db: Database) -> None:
    await db.insert("things", ["id", "name", "score"], [(1, "a", 1.5)])
    await db.update("things", ["id", "name"], [(1, "updated")])
    assert (await db.execute("SELECT name, score FROM things WHERE id = 1")).rows == [
        ("updated", 1.5)
    ]
    with pytest.raises(ProgrammingError, match="not found"):
        await db.update("things", ["id", "name"], [(999, "missing")])

    result = await db.insert_or_update("things", ["id", "name"], [(1, "upserted"), (2, "new")])
    assert (result.rows, result.commits) == (2, 1)
    assert (await db.execute("SELECT id, name FROM things ORDER BY id")).rows == [
        (1, "upserted"),
        (2, "new"),
    ]

    # replace writes the whole row: the columns it leaves out go back to NULL.
    await db.replace("things", ["id", "name"], [(1, "replaced")])
    assert (await db.execute("SELECT name, score FROM things WHERE id = 1")).rows == [
        ("replaced", None)
    ]

    deleted = await db.delete("things", [(2,)])
    assert deleted.rows == 1
    assert (await db.execute("SELECT id FROM things")).rows == [(1,)]


async def test_apply_mixes_mutations_in_one_commit(db: Database) -> None:
    result = await db.apply(
        [
            Mutation.insert("things", ["id", "name"], [(1, "a")]),
            Mutation.insert("owners", ["id"], [(1,)]),
            Mutation.delete("counters", [("missing",)]),
        ]
    )
    assert result.commit_timestamp is not None
    with pytest.raises(IntegrityError):
        await db.insert("things", ["id", "name"], [(1, "again")])
    assert (await db.execute("SELECT name FROM things WHERE id = 1")).scalar() == "a"
    assert (await db.execute("SELECT COUNT(*) FROM owners")).scalar() == 1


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


async def test_batch_write_and_ddl(db: Database) -> None:
    groups = [[Mutation.insert("things", ["id", "name"], [(i, "g")])] for i in range(4)]
    results = await db.batch_write(groups)
    assert sorted(i for r in results for i in r.indexes) == [0, 1, 2, 3]
    assert all(r.ok for r in results)
    await db.update_ddl(["CREATE INDEX things_by_name ON things (name)"], timeout=120)
    indexed = await db.execute(
        "SELECT COUNT(*) FROM things /*@ FORCE_INDEX=things_by_name */ WHERE name = 'g'"
    )
    assert indexed.scalar() == 4
    await db.ping()


async def test_streaming_and_snapshot(db: Database) -> None:
    await db.insert("things", ["id", "name"], [(i, str(i)) for i in range(1200)])
    streamed = [row async for row in db.stream("SELECT id FROM things ORDER BY id")]
    assert len(streamed) == 1200
    assert streamed[-1] == (1199,)
    async with db.snapshot(ReadOptions(exact_staleness=dt.timedelta(0))) as snapshot:
        first = await snapshot.execute_sql("SELECT COUNT(*) FROM things")
        second = await snapshot.execute_sql("SELECT MAX(id) FROM things", request_tag="t=max")
    assert (first.scalar(), second.scalar()) == (1200, 1199)


async def test_streaming_converts_pg_types(db: Database) -> None:
    columns = ["id", "meta", "tags", "data", "price"]
    row = (7, {"i": 7, "nested": [1, 2]}, ["a", "b"], bytes([7, 255]), decimal.Decimal("0.5"))
    await db.insert("things", columns, [row])
    rows = [r async for r in db.stream("SELECT id, meta, tags, data, price FROM things")]
    assert rows == [row]


async def test_transaction_commits_and_rolls_back(db: Database) -> None:
    options = TransactionOptions(transaction_tag="app=tests", priority="high")
    async with db.transaction(options) as txn:
        assert not txn.has_writes
        await txn.execute_update(
            "INSERT INTO things (id, name) VALUES ($1, $2)", {"p1": 1, "p2": "a"}
        )
        returned = await txn.execute_sql(
            "INSERT INTO things (id, name) VALUES (2, 'b') RETURNING id, name"
        )
        assert returned.rows == [(2, "b")]
        assert returned.row_count == 1
        counts = await txn.batch_update(
            [
                Statement("UPDATE things SET score = $1 WHERE id = 1", {"p1": 1.5}),
                Statement("UPDATE things SET score = 0 WHERE id > 1"),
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


async def test_batch_update_aborts_are_retried(db: Database) -> None:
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
    with pytest.raises(DataError):
        await _dml(db, "INSERT INTO pets (id, name) VALUES (1, 'longer than eight')")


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


async def test_priority_tag_and_timeouts_reach_the_service(db: Database) -> None:
    # A deadline that expires cannot be forced on the emulator: the unit tests
    # check that the timeout reaches every client call.
    assert (await db.execute("SELECT 1", options=ReadOptions(timeout=30))).scalar() == 1
    options = TransactionOptions(priority="low", transaction_tag="review", timeout=30)

    async def work(txn: ReadWriteTransaction) -> int:
        await txn.batch_update([Statement("INSERT INTO things (id) VALUES (1)")])
        return await txn.execute_update("INSERT INTO things (id) VALUES (2)", request_tag="insert")

    assert await db.run_in_transaction(work, options=options) == 1
    async with db.transaction(options) as txn:
        assert (await txn.execute_sql("SELECT COUNT(*) FROM things")).scalar() == 2
