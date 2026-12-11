"""The replay of the commit after DDL on real Spanner.

Cloud Spanner can abort the commit of the first transaction a connection opens
after a schema change. The DB-API then runs that transaction's DML again once, and
commits only if every statement affects the same number of rows it reported the
first time. The emulator cannot abort a commit on demand, so this module does it
the way Spanner itself does: wound-wait. A transaction that is older than another
and asks for a lock the younger one holds makes Spanner abort the younger one, and
the abort surfaces when the younger one commits.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

import pytest
import pytest_asyncio

from aiospanner import Database, DatabasePath, ReadWriteTransaction, TransactionAbortedError
from aiospanner.dbapi import AsyncConnection, connect

pytestmark = pytest.mark.cloud

CloudDatabaseFactory = Callable[..., Awaitable[DatabasePath]]
CloudDatabaseOpener = Callable[..., AbstractAsyncContextManager[Database]]

BACKENDS = ["native", "threaded"]

SCHEMA = [
    "CREATE TABLE replay_rows (id INT64 NOT NULL, version INT64, note STRING(32)) PRIMARY KEY (id)"
]

# The younger transaction has to read a column the older one writes: two blind writes
# to the same cell do not conflict in Spanner, but a read lock and a write lock do. Its
# statements therefore filter on `version`, which the older transaction updates.
# Seconds the older transaction is given to wound the younger one before the
# younger one commits. A wound is immediate; this is only the margin for a slow
# network.
WOUND_MARGIN = 3.0
SAME_COUNT = "UPDATE replay_rows SET note = 'b' WHERE id = @id AND version IS NOT NULL"
OTHER_COUNT = "UPDATE replay_rows SET version = 2, note = 'b' WHERE id = @id AND version = 1"


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def path(cloud_database_factory: CloudDatabaseFactory) -> DatabasePath:
    return await cloud_database_factory(SCHEMA)


@pytest_asyncio.fixture(scope="module", loop_scope="session", params=BACKENDS)
async def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def db(
    path: DatabasePath, backend: str, open_cloud_database: CloudDatabaseOpener
) -> AsyncIterator[Database]:
    async with open_cloud_database(path, backend) as database:
        yield database


async def _seed(db: Database) -> int:
    row = uuid.uuid4().int % 10**15

    async def unit(txn: ReadWriteTransaction) -> int:
        return await txn.execute_update(
            "INSERT INTO replay_rows (id, version, note) VALUES (@id, 1, 'seed')", {"id": row}
        )

    assert await db.run_in_transaction(unit) == 1
    return row


async def _stored(db: Database, row: int) -> tuple[int, str]:
    result = await db.execute("SELECT version, note FROM replay_rows WHERE id = @id", {"id": row})
    return tuple(result.rows[0])  # type: ignore[return-value]


async def _after_ddl(path: DatabasePath, backend: str, *, replay: bool) -> AsyncConnection:
    """A connection that applied DDL and has not opened a transaction since."""
    conn = await connect(path=path, backend=backend, emulator_host=None)
    conn.replay_commit = replay
    await conn.cursor().execute(
        f"CREATE TABLE marker_{uuid.uuid4().hex[:12]} (id INT64) PRIMARY KEY (id)"
    )
    await conn.flush_ddl()
    return conn


def _count_begins(conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Count the read-write transactions ``conn`` opens: a replay opens one more."""
    begins = [0]
    backend = conn.backend
    original = backend.begin

    async def begin(*args: Any, **kwargs: Any) -> ReadWriteTransaction:
        begins[0] += 1
        return await original(*args, **kwargs)

    monkeypatch.setattr(backend, "begin", begin)
    return begins


async def _wound(
    db: Database, row: int, conn: AsyncConnection, statement: str, params: dict[str, object]
) -> "asyncio.Task[None]":
    """Run ``statement`` on ``conn``, then wound its transaction from an older one.

    The older transaction takes its age with a read before ``conn`` opens its
    transaction, then writes the row ``conn`` has locked. It returns after it
    committed, so a replay of ``conn`` sees its change. Returns the task of the
    older transaction, which the caller joins after the commit.
    """
    aged = asyncio.Event()
    locked = asyncio.Event()

    async def older(txn: ReadWriteTransaction) -> None:
        await txn.execute_sql("SELECT 1")
        aged.set()
        await locked.wait()
        await txn.execute_update(
            "UPDATE replay_rows SET version = 100, note = 'a' WHERE id = @id", {"id": row}
        )

    task = asyncio.create_task(db.run_in_transaction(older))
    await aged.wait()
    cursor = conn.cursor()
    await cursor.execute(statement, params)
    assert cursor.rowcount == 1
    locked.set()
    await asyncio.sleep(WOUND_MARGIN)  # the older transaction wounds this one now
    return task


async def test_the_older_transaction_aborts_the_commit(
    db: Database, path: DatabasePath, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control: without the replay the abort reaches the caller, so the case is real."""
    row = await _seed(db)
    conn = await _after_ddl(path, backend, replay=False)
    begins = _count_begins(conn, monkeypatch)
    older = None
    try:
        older = await _wound(db, row, conn, SAME_COUNT, {"id": row})
        opened = begins[0]  # the statement may have been retried once; the commit may not
        with pytest.raises(TransactionAbortedError):
            await conn.commit()
    finally:
        if older is not None:
            await older
        await conn.close()
    assert begins[0] == opened  # no replay: the commit opened no transaction
    assert await _stored(db, row) == (100, "a")


async def test_a_replay_with_the_same_row_count_commits(
    db: Database, path: DatabasePath, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _seed(db)
    conn = await _after_ddl(path, backend, replay=True)
    begins = _count_begins(conn, monkeypatch)
    older = None
    try:
        older = await _wound(db, row, conn, SAME_COUNT, {"id": row})
        opened = begins[0]  # the statement may have been retried once; the commit may not
        await conn.commit()
        assert not conn.in_transaction
    finally:
        if older is not None:
            await older
        await conn.close()
    assert begins[0] == opened + 1  # the commit was aborted and its DML ran again
    assert await _stored(db, row) == (100, "b")


async def test_a_replay_with_another_row_count_raises_the_abort(
    db: Database, path: DatabasePath, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = await _seed(db)
    conn = await _after_ddl(path, backend, replay=True)
    begins = _count_begins(conn, monkeypatch)
    older = None
    try:
        older = await _wound(db, row, conn, OTHER_COUNT, {"id": row})
        opened = begins[0]  # the statement may have been retried once; the commit may not
        with pytest.raises(TransactionAbortedError) as raised:
            await conn.commit()
        assert raised.value.transaction_id is not None
        assert not conn.in_transaction
    finally:
        if older is not None:
            await older
        await conn.close()
    assert begins[0] == opened + 1  # the DML ran again, matched no row and the abort came out
    # Nothing of the first transaction was written.
    assert await _stored(db, row) == (100, "a")
