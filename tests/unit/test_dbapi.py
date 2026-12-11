import asyncio

import pytest

from aiospanner import (
    Column,
    DatabaseConfig,
    InterfaceError,
    OperationalError,
    ProgrammingError,
    ReadOptions,
    ResultSet,
    TransactionAbortedError,
    dbapi,
)
from aiospanner.dbapi import _registry
from aiospanner.dbapi.connection import AsyncConnection

PATH = "projects/p/instances/i/databases/d"


class FakeBackend:
    """Stands in for a backend: the registry only opens and closes it."""

    def __init__(self, config: DatabaseConfig) -> None:
        self.config = config
        self.opened = 0
        self.closed = 0

    async def open(self) -> None:
        self.opened += 1

    async def close(self) -> None:
        self.closed += 1


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> dict:
    entries: dict = {}
    monkeypatch.setattr(_registry, "_ENTRIES", entries)
    monkeypatch.setattr(_registry, "create_backend", FakeBackend)
    return entries


def config(**options) -> DatabaseConfig:
    return DatabaseConfig.from_path(PATH, emulator_host=None, **options)


async def _settle() -> None:
    """Let the loop run the callbacks and the closing task that forget() schedules."""
    for _ in range(3):
        await asyncio.sleep(0)


class TestConnect:
    async def test_options_replace_fields_of_a_config(self, registry: dict) -> None:
        credentials = object()
        conn = await dbapi.connect(config=config(), credentials=credentials, max_workers=2)
        try:
            assert conn.backend.config.credentials is credentials
            assert conn.backend.config.max_workers == 2
        finally:
            await conn.close()

    async def test_backend_name_is_a_config_option(self, registry: dict) -> None:
        conn = await dbapi.connect(config=config(), backend="threaded")
        try:
            assert conn.backend.config.backend == "threaded"
        finally:
            await conn.close()

    async def test_unknown_option_is_rejected(self, registry: dict) -> None:
        with pytest.raises(InterfaceError, match="invalid connection option"):
            await dbapi.connect(config=config(), credentails=object())
        with pytest.raises(InterfaceError, match="invalid connection option"):
            await dbapi.connect(path=PATH, credentails=object())
        assert registry == {}

    async def test_options_cannot_be_combined_with_a_backend(self) -> None:
        with pytest.raises(InterfaceError, match="cannot be combined with backend"):
            await dbapi.connect(backend=FakeBackend(config()), max_workers=2)

    async def test_exactly_one_source_is_required(self) -> None:
        with pytest.raises(InterfaceError, match="exactly one"):
            await dbapi.connect()
        with pytest.raises(InterfaceError, match="exactly one"):
            await dbapi.connect(path=PATH, config=config())


class TestRegistry:
    async def test_equal_configs_share_a_backend_closed_by_the_last_release(
        self, registry: dict
    ) -> None:
        first = await _registry.acquire(config())
        second = await _registry.acquire(config())
        assert first is second
        await _registry.release(first)
        assert first.closed == 0
        await _registry.release(second)
        assert first.closed == 1
        assert registry == {}

    async def test_different_configs_get_different_backends(self, registry: dict) -> None:
        first = await _registry.acquire(config())
        second = await _registry.acquire(config(database_role="reader"))
        assert first is not second
        await _registry.release(first)
        await _registry.release(second)

    async def test_forget_of_the_last_reference_closes_the_backend(self, registry: dict) -> None:
        backend = await _registry.acquire(config())
        _registry.forget(backend)
        assert backend.closed == 0  # forget never closes inline: it cannot await
        await _settle()
        assert backend.closed == 1
        assert registry == {}

    async def test_forget_keeps_a_backend_that_is_still_shared(self, registry: dict) -> None:
        first = await _registry.acquire(config())
        second = await _registry.acquire(config())
        _registry.forget(first)
        await _settle()
        assert first.closed == 0
        await _registry.release(second)
        assert first.closed == 1

    async def test_connection_opened_right_after_forget_reuses_the_backend(
        self, registry: dict
    ) -> None:
        first = await _registry.acquire(config())
        _registry.forget(first)
        second = await _registry.acquire(config())  # before the loop ran the forget
        await _settle()
        assert second is first
        assert first.closed == 0
        await _registry.release(second)
        assert first.closed == 1

    def test_forget_in_a_closed_loop_removes_the_entry(self, registry: dict) -> None:
        loop = asyncio.new_event_loop()
        backend = loop.run_until_complete(_registry.acquire(config()))
        loop.close()
        _registry.forget(backend)
        assert registry == {}

    def test_backend_of_a_closed_loop_is_not_reused(self, registry: dict) -> None:
        old_loop = asyncio.new_event_loop()
        stale = old_loop.run_until_complete(_registry.acquire(config()))
        old_loop.close()

        new_loop = asyncio.new_event_loop()
        try:
            fresh = new_loop.run_until_complete(_registry.acquire(config()))
            assert fresh is not stale
            assert len(registry) == 1
            new_loop.run_until_complete(_registry.release(fresh))
        finally:
            new_loop.close()
        assert registry == {}


class TestTerminate:
    async def test_terminate_forgets_a_shared_backend_without_awaiting(self) -> None:
        backend = FakeBackend(config())
        forgotten: list[FakeBackend] = []
        released: list[FakeBackend] = []

        async def release(shared: FakeBackend) -> None:
            released.append(shared)

        conn = AsyncConnection(backend, release=release, forget=forgotten.append)
        conn.terminate()
        conn.terminate()
        await conn.close()

        assert forgotten == [backend]
        assert released == []
        with pytest.raises(InterfaceError, match="closed"):
            conn.cursor()

    async def test_terminate_leaves_a_caller_owned_backend_alone(self) -> None:
        backend = FakeBackend(config())
        conn = AsyncConnection(backend)
        conn.terminate()
        assert backend.closed == 0


class FakeTransaction:
    def __init__(
        self,
        transaction_id: bytes | None,
        *,
        abort_on: str | None = None,
        rollback_error: Exception | None = None,
        rows: int = 1,
    ) -> None:
        self.transaction_id = transaction_id
        self.abort_on = abort_on
        self.rows = rows
        self.has_writes = False

        self.statements = 0
        self.rolled_back = False
        self.rollback_error = rollback_error

    def _statement(self) -> None:
        self.statements += 1
        if self.abort_on == "statement" or (self.abort_on == "later" and self.statements > 1):
            raise TransactionAbortedError("conflict")

    async def execute_update(self, sql, params=None, param_types=None, *, request_tag=None) -> int:
        self._statement()
        return self.rows

    async def execute_sql(
        self, sql, params=None, param_types=None, *, request_tag=None
    ) -> ResultSet:
        self._statement()
        return ResultSet(row_count=1)

    async def batch_update(self, statements) -> list[int]:
        self._statement()
        return [self.rows] * len(statements)

    async def commit(self) -> None:
        if self.abort_on == "commit":
            raise TransactionAbortedError("conflict")

    async def rollback(self) -> None:
        self.rolled_back = True
        if self.rollback_error is not None:
            raise self.rollback_error


class TransactionalBackend:
    """Hands out scripted transactions and records the retry_of of each begin."""

    def __init__(self, *transactions: FakeTransaction) -> None:
        self.transactions = list(transactions)
        self.retry_of: list[bytes | None] = []

    async def begin(self, options=None, *, retry_of=None) -> FakeTransaction:
        self.retry_of.append(retry_of)
        return self.transactions[len(self.retry_of) - 1]


UPDATE = "UPDATE t SET a = 1 WHERE TRUE"
CREATE = "CREATE TABLE t (a INT64) PRIMARY KEY (a)"


class DdlBackend(TransactionalBackend):
    """A TransactionalBackend that also records schema changes."""

    def __init__(self, *transactions: FakeTransaction) -> None:
        super().__init__(*transactions)
        self.ddl: list[list[str]] = []

    async def update_ddl(self, statements: list[str]) -> None:
        self.ddl.append(list(statements))

    async def execute_query(self, sql, params=None, param_types=None, options=None) -> ResultSet:
        return ResultSet()


class TestRetryAfterDdl:
    """Cloud Spanner can abort the first transaction after a schema change."""

    async def test_first_statement_after_ddl_is_retried_once(self) -> None:
        first = FakeTransaction(b"first", abort_on="statement")
        backend = DdlBackend(first, FakeTransaction(b"second"))
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        assert backend.ddl == [[CREATE]]
        assert backend.retry_of == [None, b"first"]
        assert first.rolled_back
        assert cursor.rowcount == 1
        await conn.commit()

    async def test_ddl_committed_in_an_earlier_unit_of_work_counts(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="statement"), FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        await conn.cursor().execute(CREATE)
        await conn.commit()
        await conn.cursor().execute(UPDATE)
        assert backend.retry_of == [None, b"first"]

    async def test_autocommit_ddl_counts(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="statement"), FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        conn.autocommit = True
        await conn.cursor().execute(CREATE)
        conn.autocommit = False
        await conn.cursor().execute(UPDATE)
        assert backend.retry_of == [None, b"first"]

    async def test_abort_without_ddl_is_not_retried(self) -> None:
        backend = DdlBackend(FakeTransaction(b"first", abort_on="statement"))
        conn = AsyncConnection(backend)
        with pytest.raises(TransactionAbortedError):
            await conn.cursor().execute(UPDATE)
        assert backend.retry_of == [None]

    async def test_only_the_first_statement_after_ddl_is_retried(self) -> None:
        backend = DdlBackend(FakeTransaction(b"first", abort_on="later"))
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        with pytest.raises(TransactionAbortedError):
            await cursor.execute(UPDATE)
        assert backend.retry_of == [None]

    @pytest.mark.parametrize(
        "run",
        [
            lambda cursor: cursor.execute("SELECT a FROM t"),
            lambda cursor: cursor.execute("UPDATE t SET a = 1 WHERE TRUE THEN RETURN a"),
            lambda cursor: cursor.executemany("UPDATE t SET a = @a WHERE TRUE", [{"a": 1}]),
        ],
        ids=["query", "dml-returning", "batch-dml"],
    )
    async def test_every_read_write_path_is_retried(self, run) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="statement"), FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        await conn.cursor().execute(CREATE)
        await run(conn.cursor())
        assert backend.retry_of == [None, b"first"]

    async def test_reads_outside_the_transaction_keep_the_retry(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="statement"), FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        await conn.cursor().execute(CREATE)
        await conn.commit()
        conn.autocommit = True
        await conn.cursor().execute("SELECT 1")  # a pool pre-ping, for example
        conn.autocommit = False
        await conn.cursor().execute(UPDATE)
        assert backend.retry_of == [None, b"first"]

    async def test_retry_keeps_the_retry_of_of_the_caller(self) -> None:
        # A statement that begins its transaction inline and aborts leaves no id.
        backend = DdlBackend(
            FakeTransaction(None, abort_on="statement"), FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        await conn.cursor().execute(CREATE)
        await conn.commit()
        conn.retry_of = b"earlier"
        await conn.cursor().execute(UPDATE)
        assert backend.retry_of == [b"earlier", b"earlier"]

    async def test_a_failed_rollback_does_not_stop_the_retry(self) -> None:
        first = FakeTransaction(
            b"first", abort_on="statement", rollback_error=OperationalError("gone")
        )
        backend = DdlBackend(first, FakeTransaction(b"second"))
        conn = AsyncConnection(backend)
        await conn.cursor().execute(CREATE)
        await conn.cursor().execute(UPDATE)
        assert backend.retry_of == [None, b"first"]

    async def test_a_second_abort_reaches_the_caller(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="statement"),
            FakeTransaction(b"second", abort_on="statement"),
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        with pytest.raises(TransactionAbortedError) as raised:
            await cursor.execute(UPDATE)
        assert raised.value.transaction_id == b"second"
        assert backend.retry_of == [None, b"first"]


class TestRetryOf:
    @pytest.mark.parametrize("abort_on", ["statement", "commit"])
    async def test_abort_carries_the_id_of_the_transaction(self, abort_on: str) -> None:
        backend = TransactionalBackend(FakeTransaction(b"first", abort_on=abort_on))
        conn = AsyncConnection(backend)
        with pytest.raises(TransactionAbortedError) as raised:
            await conn.cursor().execute(UPDATE)
            await conn.commit()
        assert raised.value.transaction_id == b"first"

    async def test_retry_of_is_used_once_by_the_next_transaction(self) -> None:
        backend = TransactionalBackend(
            FakeTransaction(b"first", abort_on="commit"),
            FakeTransaction(b"second"),
            FakeTransaction(b"third"),
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(UPDATE)
        with pytest.raises(TransactionAbortedError) as raised:
            await conn.commit()

        conn.retry_of = raised.value.transaction_id
        await cursor.execute(UPDATE)
        await conn.commit()
        await cursor.execute(UPDATE)  # an unrelated transaction afterwards
        await conn.commit()

        assert backend.retry_of == [None, b"first", None]
        assert conn.retry_of is None

    async def test_an_abort_is_not_linked_unless_the_caller_asks(self) -> None:
        backend = TransactionalBackend(
            FakeTransaction(b"first", abort_on="commit"), FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(UPDATE)
        with pytest.raises(TransactionAbortedError):
            await conn.commit()
        await cursor.execute(UPDATE)
        assert backend.retry_of == [None, None]

    @pytest.mark.parametrize("end", ["commit", "rollback"])
    async def test_unused_retry_of_does_not_outlive_the_unit_of_work(self, end: str) -> None:
        backend = TransactionalBackend(FakeTransaction(b"later"))
        conn = AsyncConnection(backend)
        conn.retry_of = b"aborted"
        await getattr(conn, end)()  # a unit that never started a read-write transaction

        await conn.cursor().execute(UPDATE)
        assert backend.retry_of == [None]


class RoutingTransaction:
    """A transaction double that answers DML and returns rows for THEN RETURN."""

    has_writes = False
    transaction_id = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def execute_update(self, sql, params=None, param_types=None, *, request_tag=None) -> int:
        self.calls.append(("update", params))
        return 1

    async def execute_sql(self, sql, params=None, param_types=None, *, request_tag=None):
        self.calls.append(("sql", params))
        return ResultSet(columns=[Column("id", None)], rows=[(params["id"],)], row_count=1)

    async def batch_update(self, statements) -> list[int]:
        self.calls.append(("batch", len(statements)))
        return [1] * len(statements)

    async def commit(self) -> None:
        self.calls.append(("commit", None))

    async def rollback(self) -> None:
        self.calls.append(("rollback", None))


class RoutingBackend:
    """Records which backend operation the DB-API picked for a statement."""

    def __init__(self) -> None:
        self.txn = RoutingTransaction()
        self.operations: list[str] = []

    async def begin(self, options=None, *, retry_of=None) -> RoutingTransaction:
        self.operations.append("begin")
        return self.txn

    async def run_in_transaction(self, fn, options=None, *, timeout=None):
        self.operations.append("run_in_transaction")
        return await fn(self.txn)

    async def execute_partitioned_dml(self, sql, params=None, param_types=None) -> int:
        self.operations.append("partitioned")
        return 42

    async def execute_query(self, sql, params=None, param_types=None, options=None) -> ResultSet:
        self.operations.append("query")
        return ResultSet(columns=[Column("n", None)], rows=[(1,), (2,), (3,)])


INSERT = "INSERT INTO t (id) VALUES (@id)"
INSERT_RETURNING = "INSERT INTO t (id) VALUES (@id) THEN RETURN id"


@pytest.fixture
def routing() -> tuple[RoutingBackend, AsyncConnection]:
    backend = RoutingBackend()
    return backend, AsyncConnection(backend)


class TestStatementRouting:
    async def test_autocommit_dml_runs_in_its_own_retried_transaction(self, routing) -> None:
        backend, conn = routing
        conn.autocommit = True
        cursor = conn.cursor()
        await cursor.execute(INSERT, {"id": 1})
        assert backend.operations == ["run_in_transaction"]
        assert cursor.rowcount == 1

    async def test_autocommit_dml_returning_gives_its_rows(self, routing) -> None:
        backend, conn = routing
        conn.autocommit = True
        cursor = conn.cursor()
        await cursor.execute(INSERT_RETURNING, {"id": 7})
        assert backend.operations == ["run_in_transaction"]
        assert await cursor.fetchall() == [(7,)]

    async def test_partitioned_mode_applies_to_plain_dml_only(self, routing) -> None:
        backend, conn = routing
        conn.autocommit = True
        conn.autocommit_dml_mode = "partitioned_non_atomic"
        cursor = conn.cursor()
        await cursor.execute("DELETE FROM t WHERE TRUE")
        assert cursor.rowcount == 42
        await cursor.execute(INSERT_RETURNING, {"id": 7})  # needs its rows back
        assert backend.operations == ["partitioned", "run_in_transaction"]

    async def test_executemany_batches_dml_in_the_open_transaction(self, routing) -> None:
        backend, conn = routing
        cursor = conn.cursor()
        await cursor.executemany(INSERT, [{"id": number} for number in range(1200)])
        assert cursor.rowcount == 1200
        assert backend.txn.calls == [("batch", 500), ("batch", 500), ("batch", 200)]

    async def test_executemany_in_autocommit_uses_one_retried_transaction(self, routing) -> None:
        backend, conn = routing
        conn.autocommit = True
        cursor = conn.cursor()
        await cursor.executemany(INSERT, [{"id": 1}, {"id": 2}])
        assert backend.operations == ["run_in_transaction"]
        assert cursor.rowcount == 2

    async def test_executemany_with_then_return_collects_every_row(self, routing) -> None:
        _backend, conn = routing
        cursor = conn.cursor()
        await cursor.executemany(INSERT_RETURNING, [{"id": 1}, {"id": 2}, {"id": 3}])
        assert cursor.rowcount == 3
        assert await cursor.fetchall() == [(1,), (2,), (3,)]

    async def test_executemany_without_parameters_does_nothing(self, routing) -> None:
        backend, conn = routing
        cursor = conn.cursor()
        await cursor.executemany(INSERT, [])
        assert cursor.rowcount == 0
        assert backend.operations == []

    async def test_read_only_connection_rejects_executemany_dml(self, routing) -> None:
        _, conn = routing
        conn.read_only = True
        with pytest.raises(ProgrammingError, match="read-only"):
            await conn.cursor().executemany(INSERT, [{"id": 1}])

    @pytest.mark.parametrize("autocommit", [False, True])
    async def test_read_only_connection_rejects_ddl(self, routing, autocommit) -> None:
        backend, conn = routing
        conn.autocommit = autocommit
        conn.read_only = True
        with pytest.raises(ProgrammingError, match="read-only connection cannot run DDL"):
            await conn.cursor().execute("DROP TABLE t")
        with pytest.raises(ProgrammingError, match="read-only connection cannot run DDL"):
            await conn.cursor().executemany("DROP TABLE t", [{}])
        assert not conn.in_transaction
        await conn.commit()
        assert backend.operations == []

    async def test_positional_parameters_are_rejected(self, routing) -> None:
        _, conn = routing
        with pytest.raises(ProgrammingError, match="named parameters"):
            await conn.cursor().execute("SELECT @id", [1])

    async def test_fetch_methods_consume_the_result(self, routing) -> None:
        _, conn = routing
        conn.autocommit = True
        cursor = conn.cursor()
        await cursor.execute("SELECT n FROM t")
        assert cursor.description[0][0] == "n"
        assert await cursor.fetchone() == (1,)
        assert await cursor.fetchmany(5) == [(2,), (3,)]
        assert await cursor.fetchone() is None
        assert await cursor.nextset() is None


class TestConnectionSettings:
    async def test_settings_cannot_change_while_a_transaction_is_open(self, routing) -> None:
        _, conn = routing
        await conn.cursor().execute(INSERT, {"id": 1})
        assert conn.in_transaction
        with pytest.raises(ProgrammingError, match="autocommit"):
            conn.autocommit = True
        with pytest.raises(ProgrammingError, match="read_only"):
            conn.read_only = True
        await conn.rollback()
        conn.autocommit = True
        assert conn.autocommit

    async def test_staleness_accepts_a_mapping(self, routing) -> None:
        _, conn = routing
        conn.staleness = {"exact_staleness": 5}
        assert conn.staleness == ReadOptions(exact_staleness=5)
        conn.staleness = None
        assert conn.staleness is None

    async def test_staleness_keeps_its_timeout(self, routing) -> None:
        _, conn = routing
        conn.staleness = {"exact_staleness": 5, "timeout": 3}
        read = conn._read_options(request_tag="t")
        assert read is not None
        assert (read.exact_staleness, read.timeout, read.request_tag) == (5, 3, "t")

    async def test_closed_connection_gives_no_cursor(self, routing) -> None:
        _, conn = routing
        async with conn:
            pass
        with pytest.raises(InterfaceError, match="closed"):
            conn.cursor()
        await conn.rollback()  # a no-op once closed


class TestReplayAfterDdlCommit:
    """Cloud Spanner can also abort the commit of the first transaction after a schema change."""

    async def test_commit_abort_replays_the_dml_once(self) -> None:
        first = FakeTransaction(b"first", abort_on="commit")
        second = FakeTransaction(b"second")
        backend = DdlBackend(first, second)
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        await cursor.execute(UPDATE)
        await conn.commit()
        assert backend.retry_of == [None, b"first"]
        assert first.rolled_back
        assert second.statements == 2
        assert not conn.in_transaction

    async def test_batch_dml_is_replayed(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="commit"), second := FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.executemany("UPDATE t SET a = @a WHERE TRUE", [{"a": 1}, {"a": 2}])
        await conn.commit()
        assert second.statements == 1

    async def test_second_commit_abort_reaches_the_caller(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="commit"),
            FakeTransaction(b"second", abort_on="commit"),
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        with pytest.raises(TransactionAbortedError) as raised:
            await conn.commit()
        assert raised.value.transaction_id == b"second"
        assert backend.retry_of == [None, b"first"]
        assert not conn.in_transaction

    async def test_abort_without_ddl_is_not_replayed(self) -> None:
        backend = DdlBackend(FakeTransaction(b"first", abort_on="commit"))
        conn = AsyncConnection(backend)
        await conn.cursor().execute(UPDATE)
        with pytest.raises(TransactionAbortedError):
            await conn.commit()
        assert backend.retry_of == [None]

    @pytest.mark.parametrize(
        "read",
        ["SELECT a FROM t", "UPDATE t SET a = 1 WHERE TRUE THEN RETURN a"],
        ids=["query", "dml-returning"],
    )
    async def test_a_statement_that_returns_rows_disables_the_replay(self, read: str) -> None:
        backend = DdlBackend(FakeTransaction(b"first", abort_on="commit"))
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        await cursor.execute(read)
        with pytest.raises(TransactionAbortedError):
            await conn.commit()
        assert backend.retry_of == [None]

    async def test_only_the_first_transaction_after_ddl_is_replayed(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first"), FakeTransaction(b"second", abort_on="commit")
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        await conn.commit()
        await cursor.execute(UPDATE)
        with pytest.raises(TransactionAbortedError):
            await conn.commit()
        assert backend.retry_of == [None, None]

    async def test_a_rollback_forgets_the_statements(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first"), FakeTransaction(b"second", abort_on="commit")
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        await conn.rollback()
        await cursor.execute(UPDATE)
        with pytest.raises(TransactionAbortedError):
            await conn.commit()
        assert backend.retry_of == [None, None]

    async def test_replay_commit_can_be_turned_off(self) -> None:
        backend = DdlBackend(FakeTransaction(b"first", abort_on="commit"))
        conn = AsyncConnection(backend)
        conn.replay_commit = False
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        with pytest.raises(TransactionAbortedError):
            await conn.commit()
        assert backend.retry_of == [None]

    async def test_a_replay_that_affects_other_rows_does_not_commit(self) -> None:
        first = FakeTransaction(b"first", abort_on="commit")
        second = FakeTransaction(b"second", rows=0)
        backend = DdlBackend(first, second)
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        assert cursor.rowcount == 1
        with pytest.raises(TransactionAbortedError) as raised:
            await conn.commit()
        assert raised.value.transaction_id == b"first"  # the unit of work retries the aborted one
        assert second.rolled_back
        assert backend.retry_of == [None, b"first"]
        assert not conn.in_transaction

    async def test_any_statement_with_another_count_stops_the_replay(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="commit"), second := FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.execute(UPDATE)
        second.rows = 1
        await cursor.execute(UPDATE)
        second.rows = 2  # the replay runs the first statement with 2 rows: 1 was reported
        with pytest.raises(TransactionAbortedError):
            await conn.commit()
        assert second.statements == 1  # it stopped at the first statement that differed

    async def test_a_batch_with_another_total_does_not_commit(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="commit"),
            second := FakeTransaction(b"second", rows=0),
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.executemany("UPDATE t SET a = @a WHERE TRUE", [{"a": 1}, {"a": 2}])
        assert cursor.rowcount == 2
        with pytest.raises(TransactionAbortedError) as raised:
            await conn.commit()
        assert raised.value.transaction_id == b"first"
        assert second.rolled_back

    async def test_a_batch_with_the_same_total_commits(self) -> None:
        backend = DdlBackend(
            FakeTransaction(b"first", abort_on="commit"), FakeTransaction(b"second")
        )
        conn = AsyncConnection(backend)
        cursor = conn.cursor()
        await cursor.execute(CREATE)
        await cursor.executemany("UPDATE t SET a = @a WHERE TRUE", [{"a": 1}, {"a": 2}])
        await conn.commit()
        assert backend.retry_of == [None, b"first"]
