import asyncio

import pytest

from aiospanner import DatabaseConfig, InterfaceError, TransactionAbortedError, dbapi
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
    def __init__(self, transaction_id: bytes, *, abort_on: str | None = None) -> None:
        self.transaction_id = transaction_id
        self.abort_on = abort_on
        self.has_writes = False

    async def execute_update(self, sql, params=None, param_types=None, *, request_tag=None) -> int:
        if self.abort_on == "statement":
            raise TransactionAbortedError("conflict")
        return 1

    async def commit(self) -> None:
        if self.abort_on == "commit":
            raise TransactionAbortedError("conflict")

    async def rollback(self) -> None:
        pass


class TransactionalBackend:
    """Hands out scripted transactions and records the retry_of of each begin."""

    def __init__(self, *transactions: FakeTransaction) -> None:
        self.transactions = list(transactions)
        self.retry_of: list[bytes | None] = []

    async def begin(self, options=None, *, retry_of=None) -> FakeTransaction:
        self.retry_of.append(retry_of)
        return self.transactions[len(self.retry_of) - 1]


UPDATE = "UPDATE t SET a = 1 WHERE TRUE"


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
