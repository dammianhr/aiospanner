"""Both backends against fake google-cloud-spanner objects: no emulator, no network."""

from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any

import google.cloud.spanner_v1 as spanner_v1
import pytest
from google.auth.credentials import AnonymousCredentials
from google.cloud.spanner_v1 import RequestOptions
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner import (
    ConfigurationError,
    Database,
    DatabaseConfig,
    DatabasePath,
    NotSupportedError,
    Statement,
    TransactionOptions,
)
from aiospanner.backends import Backend, create_backend
from aiospanner.backends._common import client_kwargs, run_in_transaction_kwargs
from aiospanner.config import EMULATOR_HOST_ENV

BACKENDS = ["native", "threaded"]
PATH = DatabasePath("p", "i", "d")


class FakeStreamed:
    """A client ``StreamedResultSet`` with one row, or one that fails while decoding."""

    def __init__(self, error: BaseException | None) -> None:
        self.error = error
        self.fields = [SimpleNamespace(name="n", type_=None)]
        self.stats = None

    def __iter__(self) -> Iterator[tuple[int]]:
        if self.error is not None:
            raise self.error
        yield (1,)

    async def __aiter__(self) -> AsyncIterator[tuple[int]]:
        for row in self:
            yield row


class FakeTransaction:
    """A client snapshot or transaction that records the request options of each statement."""

    committed = None
    rolled_back = False

    def __init__(self, error: BaseException | None) -> None:
        self.error = error
        self.request_options: dict[str, Any] = {}

    def __enter__(self) -> "FakeTransaction":
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def execute_sql(self, sql: str, **kwargs: Any) -> FakeStreamed:
        self.request_options["execute_sql"] = kwargs.get("request_options")
        return FakeStreamed(self.error)

    def execute_update(self, sql: str, **kwargs: Any) -> int:
        self.request_options["execute_update"] = kwargs.get("request_options")
        return 1

    def batch_update(self, statements: list[Any], **kwargs: Any) -> tuple[Any, list[int]]:
        self.request_options["batch_update"] = kwargs.get("request_options")
        return SimpleNamespace(code=0), [1] * len(statements)

    def rollback(self) -> None:
        self.rolled_back = True


class AsyncFakeTransaction(FakeTransaction):
    """The asyncio client's version: the same calls, awaited."""

    async def __aenter__(self) -> "AsyncFakeTransaction":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def execute_sql(self, sql: str, **kwargs: Any) -> FakeStreamed:
        return super().execute_sql(sql, **kwargs)

    async def execute_update(self, sql: str, **kwargs: Any) -> int:
        return super().execute_update(sql, **kwargs)

    async def batch_update(self, statements: list[Any], **kwargs: Any) -> tuple[Any, list[int]]:
        return super().batch_update(statements, **kwargs)

    async def rollback(self) -> None:
        super().rollback()


class FakeDatabase:
    """The client ``Database`` of the threaded backend, also acting as its session."""

    def __init__(self, error: BaseException | None) -> None:
        self.error = error
        self.sessions_manager = self
        self.transactions: list[FakeTransaction] = []

    def _new(self) -> FakeTransaction:
        return FakeTransaction(self.error)

    def snapshot(self, **kwargs: Any) -> FakeTransaction:
        return self._new()

    def get_session(self, transaction_type: object) -> "FakeDatabase":
        return self

    def put_session(self, session: object) -> None:
        return None

    def transaction(self) -> FakeTransaction:
        txn = self._new()
        self.transactions.append(txn)
        return txn


class AsyncFakeDatabase(FakeDatabase):
    """The client ``Database`` of the native backend."""

    run_kwargs: dict[str, Any] | None = None

    def _new(self) -> FakeTransaction:
        return AsyncFakeTransaction(self.error)

    async def get_session(self, transaction_type: object) -> "AsyncFakeDatabase":
        return self

    async def put_session(self, session: object) -> None:
        return None

    async def run_in_transaction(self, fn: Callable[[Any], Awaitable[Any]], **kwargs: Any) -> Any:
        self.run_kwargs = kwargs
        return await fn(self.transaction())

    async def close(self) -> None:
        return None


class FakeClient:
    def __init__(self, database: FakeDatabase) -> None:
        self._database = database

    def instance(self, instance_id: str) -> "FakeClient":
        return self

    def database(self, database_id: str, database_role: str | None = None) -> Any:
        return self._database


class AsyncFakeClient(FakeClient):
    async def database(self, database_id: str, database_role: str | None = None) -> Any:
        return self._database


OpenBackend = Callable[..., Awaitable[tuple[Backend, FakeDatabase]]]


@pytest.fixture
async def open_backend(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[OpenBackend]:
    """Open a real backend whose Spanner client is replaced by the fakes above."""
    monkeypatch.delenv(EMULATOR_HOST_ENV, raising=False)
    opened: list[Backend] = []

    async def open_(kind: str, error: BaseException | None = None) -> tuple[Backend, FakeDatabase]:
        if kind == "native":
            database: FakeDatabase = AsyncFakeDatabase(error)
            client: FakeClient = AsyncFakeClient(database)
            monkeypatch.setattr(spanner_v1, "AsyncClient", lambda **kwargs: client)
        else:
            database = FakeDatabase(error)
            client = FakeClient(database)
            monkeypatch.setattr(spanner_v1, "Client", lambda **kwargs: client)
        backend = create_backend(DatabaseConfig(PATH, backend=kind))
        await backend.open()
        opened.append(backend)
        return backend, database

    yield open_
    for backend in opened:
        await backend.close()


# ------------------------------------------------- SPANNER_EMULATOR_HOST override


def test_client_kwargs_env_set_and_no_emulator_host_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV, "localhost:9010")
    config = DatabaseConfig(PATH, emulator_host=None)
    with pytest.raises(
        ConfigurationError, match=r"SPANNER_EMULATOR_HOST is set to 'localhost:9010'.*unset"
    ):
        client_kwargs(config)


def test_client_kwargs_env_differs_from_emulator_host_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV, "localhost:9010")
    config = DatabaseConfig(PATH, emulator_host="localhost:9999")
    with pytest.raises(
        ConfigurationError,
        match=r"SPANNER_EMULATOR_HOST is set to 'localhost:9010'.*emulator_host='localhost:9999'",
    ):
        client_kwargs(config)


def test_client_kwargs_env_equals_emulator_host_uses_emulator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV, "localhost:9010")
    kwargs = client_kwargs(DatabaseConfig(PATH, emulator_host="localhost:9010"))
    assert kwargs["client_options"] == {"api_endpoint": "localhost:9010"}


def test_client_kwargs_empty_env_with_explicit_emulator_host_uses_emulator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The client ignores an empty variable and takes the endpoint from client_options.
    monkeypatch.setenv(EMULATOR_HOST_ENV, "")
    kwargs = client_kwargs(DatabaseConfig(PATH, emulator_host="localhost:9010"))
    assert kwargs["client_options"] == {"api_endpoint": "localhost:9010"}


def test_client_kwargs_empty_env_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV, "")
    with pytest.raises(ConfigurationError, match=r"SPANNER_EMULATOR_HOST is set to ''"):
        client_kwargs(DatabaseConfig(PATH))
    with pytest.raises(ConfigurationError, match=r"SPANNER_EMULATOR_HOST is set to ''"):
        client_kwargs(DatabaseConfig(PATH, emulator_host=None))


def test_client_kwargs_env_set_and_default_config_uses_emulator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV, "localhost:9010")
    kwargs = client_kwargs(DatabaseConfig(PATH))
    assert kwargs["client_options"] == {"api_endpoint": "localhost:9010"}
    assert isinstance(kwargs["credentials"], AnonymousCredentials)


def test_client_kwargs_env_unset_and_no_emulator_host_targets_cloud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(EMULATOR_HOST_ENV, raising=False)
    assert client_kwargs(DatabaseConfig(PATH, emulator_host=None)) == {"project": "p"}


@pytest.mark.parametrize("kind", BACKENDS)
async def test_database_open_env_differs_from_emulator_host_raises(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV, "localhost:9010")
    database = Database.from_path(PATH, backend=kind, emulator_host="localhost:9999")
    try:
        with pytest.raises(ConfigurationError, match="localhost:9999"):
            await database.open()
    finally:
        await database.close()


@pytest.mark.parametrize("kind", BACKENDS)
async def test_database_open_env_set_and_no_emulator_host_raises(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV, "localhost:9010")
    database = Database.from_path(PATH, backend=kind, emulator_host=None)
    try:
        with pytest.raises(ConfigurationError, match="SPANNER_EMULATOR_HOST"):
            await database.open()
    finally:
        await database.close()


@pytest.mark.parametrize("kind", BACKENDS)
async def test_sqlalchemy_connect_empty_env_raises_configuration_error(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(EMULATOR_HOST_ENV, "")
    engine = create_async_engine(f"spanner+aiospanner:///{PATH}?backend={kind}")
    try:
        with pytest.raises(ConfigurationError, match="SPANNER_EMULATOR_HOST") as info:
            async with engine.connect():
                pass
        assert type(info.value) is ConfigurationError  # not wrapped in a DB-API error
    finally:
        await engine.dispose()


# --------------------------------------------------- results the client cannot decode


async def _execute(backend: Backend) -> None:
    await backend.execute_query("SELECT 1")


async def _stream(backend: Backend) -> None:
    async for _row in backend.stream_query("SELECT 1"):
        pass


async def _snapshot(backend: Backend) -> None:
    async with backend.read_only_transaction() as snapshot:
        await snapshot.execute_sql("SELECT 1")


async def _begin(backend: Backend) -> None:
    txn = await backend.begin()
    try:
        await txn.execute_sql("SELECT 1")
    finally:
        await txn.rollback()


async def _run_in_transaction(backend: Backend) -> None:
    await backend.run_in_transaction(lambda txn: txn.execute_sql("SELECT 1"))


QUERIES = {
    "execute": _execute,
    "stream": _stream,
    "snapshot": _snapshot,
    "begin": _begin,
    "run_in_transaction": _run_in_transaction,
}


@pytest.mark.parametrize("query", list(QUERIES))
@pytest.mark.parametrize("kind", BACKENDS)
async def test_query_client_overflow_raises_not_supported(
    kind: str, query: str, open_backend: OpenBackend
) -> None:
    overflow = OverflowError("date value out of range")
    backend, _ = await open_backend(kind, overflow)
    with pytest.raises(NotSupportedError, match="change stream queries are not supported") as info:
        await QUERIES[query](backend)
    assert info.value.__cause__ is overflow


@pytest.mark.parametrize("kind", BACKENDS)
async def test_query_without_overflow_returns_rows(kind: str, open_backend: OpenBackend) -> None:
    backend, _ = await open_backend(kind)
    assert (await backend.execute_query("SELECT 1")).rows == [(1,)]
    assert [row async for row in backend.stream_query("SELECT 1")] == [(1,)]


@pytest.mark.parametrize("kind", BACKENDS)
async def test_user_overflow_error_propagates_untouched(
    kind: str, open_backend: OpenBackend
) -> None:
    backend, _ = await open_backend(kind)
    raised = OverflowError("raised by user code")

    async def unit(txn: Any) -> None:
        await txn.execute_sql("SELECT 1")
        raise raised

    with pytest.raises(OverflowError) as in_transaction:
        await backend.run_in_transaction(unit)
    assert in_transaction.value is raised

    with pytest.raises(OverflowError) as in_snapshot:
        async with backend.read_only_transaction() as snapshot:
            await snapshot.execute_sql("SELECT 1")
            raise raised
    assert in_snapshot.value is raised


# ------------------------------------------------------------ transaction priority


def test_run_in_transaction_kwargs_priority_sets_commit_request_options() -> None:
    kwargs = run_in_transaction_kwargs(TransactionOptions(priority="high", transaction_tag="t"))
    assert kwargs["commit_request_options"].priority == RequestOptions.Priority.PRIORITY_HIGH
    assert kwargs["transaction_tag"] == "t"
    assert "commit_request_options" not in run_in_transaction_kwargs(TransactionOptions())
    assert run_in_transaction_kwargs(None) == {}


@pytest.mark.parametrize("kind", BACKENDS)
async def test_transaction_statements_carry_priority_and_tag(
    kind: str, open_backend: OpenBackend
) -> None:
    backend, database = await open_backend(kind)
    txn = await backend.begin(TransactionOptions(priority="low", transaction_tag="txn"))
    try:
        await txn.execute_sql("SELECT 1", request_tag="query")
        await txn.execute_update("UPDATE t SET v = 1 WHERE TRUE", request_tag="update")
        await txn.batch_update([Statement("UPDATE t SET v = 2 WHERE TRUE")])
    finally:
        await txn.rollback()

    sent = database.transactions[0].request_options
    assert set(sent) == {"execute_sql", "execute_update", "batch_update"}
    assert all(
        options.priority == RequestOptions.Priority.PRIORITY_LOW for options in sent.values()
    )
    assert sent["execute_sql"].request_tag == "query"
    assert sent["execute_update"].request_tag == "update"
    assert sent["batch_update"].request_tag == ""


@pytest.mark.parametrize("kind", BACKENDS)
async def test_transaction_statements_without_priority_send_only_tag(
    kind: str, open_backend: OpenBackend
) -> None:
    backend, database = await open_backend(kind)
    txn = await backend.begin()
    try:
        await txn.execute_update("UPDATE t SET v = 1 WHERE TRUE", request_tag="update")
        await txn.batch_update([Statement("UPDATE t SET v = 2 WHERE TRUE")])
    finally:
        await txn.rollback()

    sent = database.transactions[0].request_options
    assert sent["execute_update"].request_tag == "update"
    assert sent["execute_update"].priority == RequestOptions.Priority.PRIORITY_UNSPECIFIED
    assert sent["batch_update"] is None


async def test_native_run_in_transaction_passes_commit_priority(open_backend: OpenBackend) -> None:
    backend, database = await open_backend("native")
    options = TransactionOptions(priority="medium")

    async def unit(txn: Any) -> int:
        return await txn.execute_update("UPDATE t SET v = 1 WHERE TRUE")

    assert await backend.run_in_transaction(unit, options) == 1
    assert isinstance(database, AsyncFakeDatabase)
    assert database.run_kwargs is not None
    commit = database.run_kwargs["commit_request_options"]
    assert commit.priority == RequestOptions.Priority.PRIORITY_MEDIUM
    sent = database.transactions[0].request_options["execute_update"]
    assert sent.priority == RequestOptions.Priority.PRIORITY_MEDIUM
