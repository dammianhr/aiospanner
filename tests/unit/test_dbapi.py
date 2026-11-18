import asyncio

import pytest

from aiospanner import DatabaseConfig, InterfaceError, dbapi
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
