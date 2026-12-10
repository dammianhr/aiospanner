"""The async DB-API on a PostgreSQL-dialect emulator database.

``test_pg_database.py`` covers the data API and ``tests/unit/test_pg_dbapi.py``
the statement lexer and the parameters. These tests run a connection and its
cursors against the emulator: transactions, DDL, read-only and autocommit modes.
"""

import datetime as dt
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from aiospanner import IntegrityError, InterfaceError, ProgrammingError, dbapi
from aiospanner.dbapi.connection import AsyncConnection

pytestmark = pytest.mark.integration

SCHEMA = [
    "CREATE TABLE counters (name character varying(64) NOT NULL, value bigint NOT NULL, "
    "PRIMARY KEY (name))",
]
INSERT = "INSERT INTO counters (name, value) VALUES ($1, $2)"
COUNT = "SELECT COUNT(*) FROM counters"


@pytest.fixture(params=["native", "threaded"])
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest_asyncio.fixture
async def path(spanner_database_factory) -> AsyncIterator[str]:
    database = await spanner_database_factory(SCHEMA, dialect="postgresql")
    yield str(database)
    await spanner_database_factory.drop(database)


@pytest_asyncio.fixture
async def conn(path: str, backend: str) -> AsyncIterator[AsyncConnection]:
    connection = await dbapi.connect(path=path, dialect="postgresql", backend=backend)
    yield connection
    await connection.close()


async def _count(connection: AsyncConnection) -> int:
    cursor = connection.cursor()
    await cursor.execute(COUNT)
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def test_rollback_discards_and_commit_keeps(conn: AsyncConnection) -> None:
    cursor = conn.cursor()
    await cursor.execute(INSERT, ("a", 1))
    assert cursor.rowcount == 1
    assert conn.in_transaction
    await conn.rollback()
    assert not conn.in_transaction
    assert await _count(conn) == 0

    await cursor.execute(INSERT, ("a", 1))
    await conn.commit()
    assert await _count(conn) == 1


async def test_the_cursor_describes_and_fetches_rows(conn: AsyncConnection) -> None:
    cursor = conn.cursor()
    await cursor.executemany(INSERT, [("a", 1), ("b", 2), ("c", 3), ("d", 4)])
    await conn.commit()

    await cursor.execute("SELECT name, value AS amount FROM counters ORDER BY name")
    assert [column[0] for column in cursor.description or []] == ["name", "amount"]
    assert cursor.rowcount == 4
    assert await cursor.fetchone() == ("a", 1)
    assert await cursor.fetchmany(2) == [("b", 2), ("c", 3)]
    cursor.arraysize = 5
    assert await cursor.fetchmany() == [("d", 4)]
    assert await cursor.fetchone() is None
    assert await cursor.fetchall() == []

    await cursor.execute("UPDATE counters SET value = value + 1 WHERE value > $1", (2,))
    assert cursor.description is None
    assert cursor.rowcount == 2


async def test_executemany_counts_dml_and_collects_returning_rows(conn: AsyncConnection) -> None:
    cursor = conn.cursor()
    await cursor.executemany(INSERT, [("a", 1), ("b", 2), ("c", 3)])
    assert cursor.rowcount == 3
    await cursor.executemany(INSERT + " RETURNING name", [("d", 4), ("e", 5)])
    assert await cursor.fetchall() == [("d",), ("e",)]
    assert cursor.rowcount == 2
    await conn.commit()
    assert await _count(conn) == 5


async def test_ddl_waits_for_commit_and_rollback_drops_it(conn: AsyncConnection) -> None:
    cursor = conn.cursor()
    create = "CREATE TABLE extra (id bigint NOT NULL, PRIMARY KEY (id))"
    await cursor.execute(create)
    await conn.rollback()
    with pytest.raises(ProgrammingError):
        await cursor.execute("SELECT COUNT(*) FROM extra")
    await conn.rollback()

    await cursor.execute(create)
    await conn.commit()
    await cursor.execute("INSERT INTO extra (id) VALUES ($1)", (1,))
    await conn.commit()
    await cursor.execute("SELECT id FROM extra")
    assert await cursor.fetchall() == [(1,)]


async def test_ddl_after_dml_in_one_transaction_is_rejected(conn: AsyncConnection) -> None:
    cursor = conn.cursor()
    await cursor.execute(INSERT, ("a", 1))
    await cursor.execute("CREATE INDEX counters_by_value ON counters (value)")
    with pytest.raises(ProgrammingError, match="DDL and DML"):
        await conn.commit()
    assert await _count(conn) == 0  # the DML was rolled back


async def test_read_only_reads_and_refuses_writes(conn: AsyncConnection) -> None:
    cursor = conn.cursor()
    await cursor.execute(INSERT, ("a", 1))
    await conn.commit()

    conn.read_only = True
    assert await _count(conn) == 1
    with pytest.raises(ProgrammingError, match="read-only"):
        await cursor.execute(INSERT, ("b", 2))
    with pytest.raises(ProgrammingError, match="cannot run DDL"):
        await cursor.execute("CREATE TABLE ro_extra (id bigint NOT NULL, PRIMARY KEY (id))")
    with pytest.raises(ProgrammingError, match="read-only"):
        await cursor.executemany(INSERT, [("c", 3)])
    await conn.rollback()

    conn.staleness = {"exact_staleness": dt.timedelta(seconds=0)}
    assert await _count(conn) == 1
    await conn.rollback()
    conn.read_only = False
    conn.staleness = None
    assert await _count(conn) == 1


async def test_autocommit_applies_each_statement_at_once(
    conn: AsyncConnection, path: str, backend: str
) -> None:
    conn.autocommit = True
    cursor = conn.cursor()
    await cursor.execute(INSERT, ("a", 1))
    await cursor.execute("CREATE TABLE auto_extra (id bigint NOT NULL, PRIMARY KEY (id))")
    await cursor.execute("INSERT INTO auto_extra (id) VALUES ($1)", (1,))
    assert not conn.in_transaction

    other = await dbapi.connect(path=path, dialect="postgresql", backend=backend)
    try:
        reader = other.cursor()
        await reader.execute("SELECT name FROM counters")
        assert await reader.fetchall() == [("a",)]
        await reader.execute("SELECT id FROM auto_extra")
        assert await reader.fetchall() == [(1,)]
    finally:
        await other.close()

    conn.autocommit_dml_mode = "partitioned_non_atomic"
    await cursor.execute("UPDATE counters SET value = $1 WHERE name = $2", (9, "a"))
    assert cursor.rowcount == 1
    await cursor.execute("SELECT value FROM counters")
    assert await cursor.fetchone() == (9,)


async def test_a_failed_statement_leaves_a_usable_connection(conn: AsyncConnection) -> None:
    cursor = conn.cursor()
    await cursor.execute(INSERT, ("a", 1))
    await conn.commit()
    with pytest.raises(IntegrityError):
        await cursor.execute(INSERT, ("a", 2))
    await conn.rollback()
    assert await _count(conn) == 1
    with pytest.raises(ProgrammingError):
        await cursor.execute("SELECT * FROM counters WHERE name = @name", {"name": "a"})
    await conn.rollback()
    await cursor.execute("SELECT value FROM counters WHERE name = $1", ("a",))
    assert await cursor.fetchone() == (1,)


async def test_a_closed_connection_refuses_statements(path: str, backend: str) -> None:
    connection = await dbapi.connect(path=path, dialect="postgresql", backend=backend)
    cursor = connection.cursor()
    await connection.close()
    with pytest.raises(InterfaceError):
        await cursor.execute(COUNT)
    await connection.close()  # closing twice is allowed
