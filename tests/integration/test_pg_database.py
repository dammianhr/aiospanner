"""The data API and the DB-API on a PostgreSQL-dialect emulator database."""

import asyncio
import datetime as dt
import decimal
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from aiospanner import (
    Database,
    IntegrityError,
    ProgrammingError,
    ReadWriteTransaction,
    Statement,
    dbapi,
)

pytestmark = pytest.mark.integration

SCHEMA = [
    """CREATE TABLE things (
        id bigint NOT NULL,
        name character varying(20),
        price numeric,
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
]


@pytest_asyncio.fixture(params=["native", "threaded"])
async def db(request: pytest.FixtureRequest, spanner_database_factory) -> AsyncIterator[Database]:
    path = await spanner_database_factory(SCHEMA, dialect="postgresql")
    async with Database.from_path(path, backend=request.param, dialect="postgresql") as database:
        yield database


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
