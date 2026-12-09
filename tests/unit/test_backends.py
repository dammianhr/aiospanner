import asyncio
import base64
import datetime as dt
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core import exceptions as gexc
from google.auth import exceptions as auth_exc
from google.cloud.spanner_v1 import RequestOptions, param_types

from aiospanner import (
    CommitResult,
    DatabaseConfig,
    InterfaceError,
    Mutation,
    OperationalError,
    ProgrammingError,
    ReadOptions,
    Statement,
    TransactionAbortedError,
    TransactionOptions,
)
from aiospanner.backends import _common, threaded
from aiospanner.backends.native import NativeBackend, _NativeReadOnly, _NativeReadWrite
from aiospanner.backends.threaded import ThreadedBackend, _ThreadedReadOnly, _ThreadedReadWrite

OPTIONS = TransactionOptions(priority="high")
HIGH = RequestOptions.Priority.PRIORITY_HIGH


def config(**options) -> DatabaseConfig:
    return DatabaseConfig.from_path(
        "projects/p/instances/i/databases/d", emulator_host=None, **options
    )


class AsyncTxn:
    """Records the request options the native transaction wrapper sends."""

    def __init__(self) -> None:
        self.sent: list[RequestOptions | None] = []
        self.timeouts: list[float | None] = []

    async def execute_update(
        self, sql, params=None, param_types=None, request_options=None, timeout=None
    ):
        self.sent.append(request_options)
        self.timeouts.append(timeout)
        return 1

    async def batch_update(self, statements, request_options=None, timeout=None):
        self.sent.append(request_options)
        self.timeouts.append(timeout)
        return SimpleNamespace(code=0), [1] * len(statements)

    async def execute_sql(
        self, sql, params=None, param_types=None, request_options=None, timeout=None
    ):
        self.sent.append(request_options)
        self.timeouts.append(timeout)
        return NoRows()


class NoRows:
    """An empty streamed result, iterable both ways."""

    fields: tuple[Any, ...] = ()
    stats = None

    def __iter__(self):
        return iter(())

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration


class SyncTxn:
    """Records the request options the threaded transaction wrapper sends."""

    def __init__(self) -> None:
        self.sent: list[RequestOptions | None] = []
        self.timeouts: list[float | None] = []

    def execute_update(
        self, sql, params=None, param_types=None, request_options=None, timeout=None
    ):
        self.sent.append(request_options)
        self.timeouts.append(timeout)
        return 1

    def batch_update(self, statements, request_options=None, timeout=None):
        self.sent.append(request_options)
        self.timeouts.append(timeout)
        return SimpleNamespace(code=0), [1] * len(statements)

    def execute_sql(self, sql, params=None, param_types=None, request_options=None, timeout=None):
        self.sent.append(request_options)
        self.timeouts.append(timeout)
        return NoRows()


class InlineRunner:
    """Stands in for ThreadedBackend._run: calls the function in place."""

    async def _run(self, fn, *args):
        return fn(*args)


@pytest.fixture(params=["native", "threaded"])
def transaction(request: pytest.FixtureRequest):
    if request.param == "native":
        txn = AsyncTxn()
        return txn, _NativeReadWrite(txn, OPTIONS, release=None)
    txn = SyncTxn()
    return txn, _ThreadedReadWrite(InlineRunner(), txn, OPTIONS, release=lambda: None)


class TestStatementPriority:
    async def test_execute_update_sends_priority_and_tag(self, transaction) -> None:
        txn, wrapper = transaction
        assert await wrapper.execute_update("UPDATE t SET a = 1 WHERE TRUE", request_tag="tag") == 1
        assert txn.sent[0].priority == HIGH
        assert txn.sent[0].request_tag == "tag"
        assert wrapper.has_writes

    async def test_batch_update_sends_priority(self, transaction) -> None:
        txn, wrapper = transaction
        assert await wrapper.batch_update([Statement("UPDATE t SET a = 1 WHERE TRUE")]) == [1]
        assert txn.sent[0].priority == HIGH
        assert wrapper.has_writes


class TestCallTimeouts:
    @pytest.mark.parametrize("kind", ["native", "threaded"])
    async def test_statements_send_the_transaction_timeout(self, kind: str) -> None:
        options = TransactionOptions(timeout=2.5)
        if kind == "native":
            txn = AsyncTxn()
            wrapper = _NativeReadWrite(txn, options, release=None)
        else:
            txn = SyncTxn()
            wrapper = _ThreadedReadWrite(InlineRunner(), txn, options, release=lambda: None)
        await wrapper.execute_update("UPDATE t SET a = 1 WHERE TRUE")
        await wrapper.batch_update([Statement("UPDATE t SET a = 1 WHERE TRUE")])
        await wrapper.execute_sql("SELECT 1")
        assert txn.timeouts == [2.5, 2.5, 2.5]

    @pytest.mark.parametrize("kind", ["native", "threaded"])
    async def test_snapshot_queries_send_the_read_timeout(self, kind: str) -> None:
        options = ReadOptions(timeout=4.0)
        if kind == "native":
            snapshot = AsyncTxn()
            wrapper = _NativeReadOnly(snapshot, options)
        else:
            snapshot = SyncTxn()
            wrapper = _ThreadedReadOnly(InlineRunner(), snapshot, options)
        await wrapper.execute_sql("SELECT 1")
        assert snapshot.timeouts == [4.0]

    async def test_without_a_timeout_the_client_default_applies(self, transaction) -> None:
        txn, wrapper = transaction
        await wrapper.execute_update("UPDATE t SET a = 1 WHERE TRUE")
        assert txn.timeouts == [None]  # the keyword is not sent at all

    @pytest.mark.parametrize("options_class", [ReadOptions, TransactionOptions])
    @pytest.mark.parametrize("timeout", [0, -1.0, math.inf, math.nan, True])
    def test_timeout_must_be_positive_and_finite(self, options_class, timeout: float) -> None:
        with pytest.raises(ValueError, match="timeout must be positive"):
            options_class(timeout=timeout)

    @pytest.mark.parametrize("backend_class", [NativeBackend, ThreadedBackend])
    async def test_update_ddl_timeout_is_an_operational_error(self, backend_class) -> None:
        class Operation:
            def result(self, timeout=None):
                raise TimeoutError("Operation did not complete within the designated timeout.")

        async def native_update_ddl(statements):
            return Operation()

        backend = backend_class(config())
        backend._executor = ThreadPoolExecutor(max_workers=1)
        update_ddl = (
            native_update_ddl if backend_class is NativeBackend else (lambda s: Operation())
        )
        backend._database = SimpleNamespace(update_ddl=update_ddl)
        try:
            with pytest.raises(OperationalError, match="keeps running") as caught:
                await backend.update_ddl(["CREATE TABLE t (a INT64) PRIMARY KEY (a)"], timeout=1)
        finally:
            backend._executor.shutdown()
        assert isinstance(caught.value.__cause__, TimeoutError)

    @pytest.mark.parametrize("backend_class", [NativeBackend, ThreadedBackend])
    async def test_update_ddl_passes_its_timeout(self, backend_class) -> None:
        waits: list[float | None] = []

        class Operation:
            def result(self, timeout=None):
                waits.append(timeout)
                return self._done() if backend_class is NativeBackend else None

            async def _done(self) -> None:
                return None

        async def native_update_ddl(statements):
            return Operation()

        backend = backend_class(config())
        backend._executor = ThreadPoolExecutor(max_workers=1)
        update_ddl = (
            native_update_ddl if backend_class is NativeBackend else (lambda s: Operation())
        )
        backend._database = SimpleNamespace(update_ddl=update_ddl)
        try:
            await backend.update_ddl(["CREATE TABLE t (a INT64) PRIMARY KEY (a)"], timeout=60)
            await backend.update_ddl(["CREATE TABLE u (a INT64) PRIMARY KEY (a)"])
        finally:
            backend._executor.shutdown()
        assert waits == [60, None]


class TestNativeManagedCommit:
    async def test_state_error_of_the_commit_is_an_interface_error(self) -> None:
        async def run_in_transaction(func, **kwargs):
            await func(AsyncTxn())
            raise ValueError("Transaction has not begun.")  # what the client's commit raises

        backend = NativeBackend(config())
        backend._database = SimpleNamespace(run_in_transaction=run_in_transaction)

        async def work(txn) -> None:
            return None

        with pytest.raises(InterfaceError, match="cannot commit: Transaction has not begun"):
            await backend.run_in_transaction(work)

    async def test_value_error_of_the_unit_of_work_is_not_translated(self) -> None:
        async def run_in_transaction(func, **kwargs):
            return await func(AsyncTxn())

        backend = NativeBackend(config())
        backend._database = SimpleNamespace(run_in_transaction=run_in_transaction)

        async def work(txn) -> None:
            raise ValueError("from the application")

        with pytest.raises(ValueError, match="from the application"):
            await backend.run_in_transaction(work)


class TestThreadedLifecycle:
    async def test_failed_open_shuts_the_thread_pool_down(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import google.cloud.spanner_v1 as spanner_v1

        # The configuration has no emulator host, so the variable must not be set.
        monkeypatch.delenv("SPANNER_EMULATOR_HOST", raising=False)
        created: list[ThreadPoolExecutor] = []

        class RecordingExecutor(ThreadPoolExecutor):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                created.append(self)

        def failing_client(**kwargs):
            raise RuntimeError("client construction failed")

        monkeypatch.setattr(threaded, "ThreadPoolExecutor", RecordingExecutor)
        monkeypatch.setattr(spanner_v1, "Client", failing_client)
        backend = ThreadedBackend(config())

        with pytest.raises(RuntimeError, match="client construction failed"):
            await backend.open()

        assert len(created) == 1
        assert created[0]._shutdown
        with pytest.raises(InterfaceError, match="not open"):
            await backend.execute_query("SELECT 1")

    async def test_cancelled_stream_closes_the_snapshot_after_the_running_read(self) -> None:
        events: list[str] = []
        started, release = threading.Event(), threading.Event()

        class Streamed:
            fields = ()

            def __iter__(self):
                return self

            def __next__(self):
                events.append("read")
                started.set()
                release.wait(5)
                events.append("read finished")
                raise StopIteration

        class Checkout:
            def __enter__(self):
                return SimpleNamespace(execute_sql=lambda *args, **kwargs: Streamed())

            def __exit__(self, *exc_info) -> None:
                events.append("snapshot closed")

        backend = ThreadedBackend(config())
        backend._executor = ThreadPoolExecutor(max_workers=2)
        backend._database = SimpleNamespace(snapshot=lambda **kwargs: Checkout())

        async def consume() -> None:
            async for _ in backend.stream_query("SELECT 1"):
                pass

        task = asyncio.create_task(consume())
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        asyncio.get_running_loop().call_later(0.1, release.set)
        with pytest.raises(asyncio.CancelledError):
            await task

        assert events == ["read", "read finished", "snapshot closed"]
        backend._executor.shutdown()

    async def test_close_closes_the_grpc_transport(self) -> None:
        closed: list[bool] = []
        transport = SimpleNamespace(close=lambda: closed.append(True))
        backend = ThreadedBackend(config())
        backend._executor = ThreadPoolExecutor(max_workers=1)
        backend._database = SimpleNamespace(
            sessions_manager=None, _spanner_api=SimpleNamespace(transport=transport)
        )

        await backend.close()
        await backend.close()  # idempotent

        assert closed == [True]


class FakeClient:
    """A client whose instance resolves any database to a stub."""

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs

    def instance(self, name: str) -> "FakeClient":
        return self


class FakeAsyncClient(FakeClient):
    async def database(self, name: str, database_role=None):
        return SimpleNamespace(close=_noop)


class FakeSyncClient(FakeClient):
    def database(self, name: str, database_role=None):
        return SimpleNamespace(sessions_manager=None)


async def _noop() -> None:
    return None


class TestMissingCredentials:
    """A ``google.auth`` error while building the client surfaces as ``OperationalError``."""

    @staticmethod
    def no_credentials(**kwargs):
        raise auth_exc.DefaultCredentialsError("no adc")

    async def test_native_open_raises_operational_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import google.cloud.spanner_v1 as spanner_v1

        # The configuration has no emulator host, so the variable must not be set.
        monkeypatch.delenv("SPANNER_EMULATOR_HOST", raising=False)
        monkeypatch.setattr(spanner_v1, "AsyncClient", self.no_credentials)
        backend = NativeBackend(config())

        with pytest.raises(OperationalError, match="no adc") as caught:
            await backend.open()

        assert isinstance(caught.value.__cause__, auth_exc.DefaultCredentialsError)
        assert backend._database is None

        monkeypatch.setattr(spanner_v1, "AsyncClient", FakeAsyncClient)
        await backend.open()
        assert backend._database is not None
        await backend.close()

    async def test_threaded_open_raises_operational_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import google.cloud.spanner_v1 as spanner_v1

        # The configuration has no emulator host, so the variable must not be set.
        monkeypatch.delenv("SPANNER_EMULATOR_HOST", raising=False)
        created: list[ThreadPoolExecutor] = []

        class RecordingExecutor(ThreadPoolExecutor):
            def __init__(self, *args, **kwargs) -> None:
                super().__init__(*args, **kwargs)
                created.append(self)

        monkeypatch.setattr(threaded, "ThreadPoolExecutor", RecordingExecutor)
        monkeypatch.setattr(spanner_v1, "Client", self.no_credentials)
        backend = ThreadedBackend(config())

        with pytest.raises(OperationalError, match="no adc") as caught:
            await backend.open()

        assert isinstance(caught.value.__cause__, auth_exc.DefaultCredentialsError)
        assert len(created) == 1
        assert created[0]._shutdown
        assert backend._executor is None
        assert backend._database is None

        monkeypatch.setattr(spanner_v1, "Client", FakeSyncClient)
        await backend.open()
        assert backend._database is not None
        assert len(created) == 2
        assert not created[1]._shutdown
        await backend.close()
        assert created[1]._shutdown


class FakeTxn:
    """A read-write transaction for ``retry_transaction``: records rollbacks."""

    transaction_id = None

    def __init__(self) -> None:
        self.rollbacks = 0

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        self.rollbacks += 1


class AsyncCheckout:
    """The client's async snapshot checkout: records what ``__aexit__`` receives."""

    def __init__(self, enter_error: Exception | None = None) -> None:
        self.enter_error = enter_error
        self.exited_with: list[type | None] = []

    async def __aenter__(self):
        if self.enter_error is not None:
            raise self.enter_error
        return SimpleNamespace()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.exited_with.append(exc_type)


class SyncCheckout(AsyncCheckout):
    def __enter__(self):
        if self.enter_error is not None:
            raise self.enter_error
        return SimpleNamespace()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.exited_with.append(exc_type)


class TestUserErrorsPropagate:
    """Both backends translate client errors, never what the caller's own code raises."""

    @pytest.fixture(params=["native", "threaded"])
    async def make_backend(self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
        """Build a backend of either kind whose client calls are fakes; close it afterwards."""
        created: list = []

        def make(checkout: AsyncCheckout):
            if request.param == "native":
                backend = NativeBackend(config())

                async def run_in_transaction(func, **kwargs):
                    return await func(AsyncTxn())  # the client re-raises what func raises

                backend._database = SimpleNamespace(
                    run_in_transaction=run_in_transaction,
                    snapshot=lambda **kwargs: checkout,
                    close=_noop,
                )
            else:
                backend = ThreadedBackend(config())
                backend._database = SimpleNamespace(snapshot=lambda **kwargs: checkout)
                backend._executor = ThreadPoolExecutor(max_workers=1)  # the real _run translates

                async def begin(options=None, *, retry_of=None):
                    return FakeTxn()

                monkeypatch.setattr(backend, "begin", begin)
            created.append(backend)
            return backend

        yield make
        for backend in created:
            await backend.close()

    @pytest.mark.parametrize(
        "error",
        [auth_exc.RefreshError("from the application"), ValueError("from the application")],
    )
    async def test_unit_of_work_error_is_not_translated(
        self, make_backend, error: Exception
    ) -> None:
        backend = make_backend(SyncCheckout())

        async def work(txn) -> None:
            raise error

        with pytest.raises(type(error)) as caught:
            await backend.run_in_transaction(work)
        assert caught.value is error

    async def test_read_only_block_error_is_not_translated(self, make_backend) -> None:
        checkout = SyncCheckout()
        backend = make_backend(checkout)
        error = gexc.NotFound("from the application")

        with pytest.raises(gexc.NotFound) as caught:
            async with backend.read_only_transaction():
                raise error
        assert caught.value is error
        assert len(checkout.exited_with) == 1  # the session went back to the pool

    async def test_snapshot_checkout_error_is_translated(self, make_backend) -> None:
        checkout = SyncCheckout(enter_error=gexc.NotFound("Database not found"))
        backend = make_backend(checkout)

        with pytest.raises(ProgrammingError, match="Database not found"):
            async with backend.read_only_transaction():
                pass

    async def test_native_client_errors_around_the_unit_of_work_are_translated(self) -> None:
        backend = NativeBackend(config())

        async def run_in_transaction(func, **kwargs):
            await func(AsyncTxn())
            raise gexc.ServiceUnavailable("commit failed")

        backend._database = SimpleNamespace(run_in_transaction=run_in_transaction)

        async def work(txn) -> None:
            return None

        with pytest.raises(OperationalError, match="commit failed"):
            await backend.run_in_transaction(work)

    async def test_native_abort_of_the_unit_of_work_stays_a_client_abort(self) -> None:
        backend = NativeBackend(config())

        async def run_in_transaction(func, **kwargs):
            return await func(AsyncTxn())  # retries exhausted: the client re-raises the abort

        backend._database = SimpleNamespace(run_in_transaction=run_in_transaction)

        async def work(txn) -> None:
            raise gexc.Aborted("conflict")

        with pytest.raises(TransactionAbortedError):
            await backend.run_in_transaction(work)


STAMP = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


class LifecycleTxn:
    """A client transaction double: records commit and rollback calls."""

    def __init__(self, *, is_async: bool, commit_error=None, rollback_error=None) -> None:
        self.is_async = is_async
        self.commit_error = commit_error
        self.rollback_error = rollback_error
        self.committed = None
        self.rolled_back = False
        self.commit_kwargs: list[dict] = []
        self.rollbacks = 0
        self.inserted: list[tuple] = []
        self.batch_status = SimpleNamespace(code=0, message="")

    def _commit(self, **kwargs):
        self.commit_kwargs.append(kwargs)
        if self.commit_error is not None:
            raise self.commit_error
        self.committed = STAMP
        return STAMP

    def _rollback(self):
        self.rollbacks += 1
        if self.rollback_error is not None:
            raise self.rollback_error
        self.rolled_back = True

    def _batch_update(self, statements, request_options=None):
        return self.batch_status, []

    def insert(self, table, columns, rows):
        self.inserted.append((table, tuple(columns), rows))

    def __getattr__(self, name: str):
        sync = {
            "commit": self._commit,
            "rollback": self._rollback,
            "batch_update": self._batch_update,
        }
        if name not in sync:
            raise AttributeError(name)
        if not self.is_async:
            return sync[name]

        async def call(*args, **kwargs):
            return sync[name](*args, **kwargs)

        return call


class Lifecycle:
    """Builds a transaction wrapper of either backend around a LifecycleTxn."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.released = 0

    async def release(self) -> None:
        self.released += 1

    def wrap(self, options=None, *, managed: bool = False, **txn_kwargs):
        txn = LifecycleTxn(is_async=self.kind == "native", **txn_kwargs)
        if self.kind == "native":
            return txn, _NativeReadWrite(txn, options, release=self.release, managed=managed)
        return txn, _ThreadedReadWrite(InlineRunner(), txn, options, self.release)


@pytest.fixture(params=["native", "threaded"])
def lifecycle(request: pytest.FixtureRequest) -> Lifecycle:
    return Lifecycle(request.param)


class TestTransactionLifecycle:
    async def test_commit_of_an_unused_transaction_only_releases_the_session(
        self, lifecycle: Lifecycle
    ) -> None:
        txn, wrapper = lifecycle.wrap()
        assert (await wrapper.commit()).commit_timestamp is None
        assert txn.commit_kwargs == []
        assert lifecycle.released == 1

    async def test_commit_sends_priority_and_delay_and_releases_once(
        self, lifecycle: Lifecycle
    ) -> None:
        options = TransactionOptions(priority="high", max_commit_delay=dt.timedelta(milliseconds=5))
        txn, wrapper = lifecycle.wrap(options)
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])
        assert wrapper.has_writes
        assert txn.inserted == [("t", ("id",), [[1]])]

        assert (await wrapper.commit()).commit_timestamp == STAMP
        assert txn.commit_kwargs[0]["request_options"].priority == HIGH
        assert txn.commit_kwargs[0]["max_commit_delay"] == dt.timedelta(milliseconds=5)
        assert lifecycle.released == 1
        with pytest.raises(InterfaceError, match="already ended"):
            await wrapper.commit()
        await wrapper.rollback()  # after the end: nothing to do
        assert (txn.rollbacks, lifecycle.released) == (0, 1)

    async def test_failed_commit_still_releases_the_session(self, lifecycle: Lifecycle) -> None:
        _txn, wrapper = lifecycle.wrap(commit_error=ValueError("Transaction has not begun."))
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])
        with pytest.raises(InterfaceError, match="cannot commit"):
            await wrapper.commit()
        assert lifecycle.released == 1

    async def test_rollback_calls_the_client_once_and_releases(self, lifecycle: Lifecycle) -> None:
        txn, wrapper = lifecycle.wrap()
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])
        await wrapper.rollback()
        await wrapper.rollback()
        assert (txn.rollbacks, lifecycle.released) == (1, 1)

    async def test_rollback_of_an_unused_transaction_skips_the_client(
        self, lifecycle: Lifecycle
    ) -> None:
        txn, wrapper = lifecycle.wrap()
        await wrapper.rollback()
        assert (txn.rollbacks, lifecycle.released) == (0, 1)

    @pytest.mark.parametrize("error", [gexc.Aborted("gone"), ValueError("already rolled back")])
    async def test_rollback_is_best_effort(self, lifecycle: Lifecycle, error: Exception) -> None:
        txn, wrapper = lifecycle.wrap(rollback_error=error)
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])
        await wrapper.rollback()
        assert (txn.rollbacks, lifecycle.released) == (1, 1)

    async def test_buffering_nothing_does_not_use_the_transaction(
        self, lifecycle: Lifecycle
    ) -> None:
        txn, wrapper = lifecycle.wrap()
        wrapper.buffer([])
        assert not wrapper.has_writes
        await wrapper.commit()
        assert txn.commit_kwargs == []


class TestNativeTransaction:
    @pytest.mark.parametrize(
        "error",
        [
            gexc.RetryError("gave up retrying", cause=None),
            auth_exc.RefreshError("token expired"),
            auth_exc.TransportError("credentials endpoint unreachable"),
        ],
    )
    async def test_rollback_swallows_retry_and_credential_errors(self, error: Exception) -> None:
        lifecycle = Lifecycle("native")
        txn, wrapper = lifecycle.wrap(rollback_error=error)
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])
        await wrapper.rollback()
        assert (txn.rollbacks, lifecycle.released) == (1, 1)

    async def test_unexpected_rollback_error_is_not_swallowed(self) -> None:
        lifecycle = Lifecycle("native")
        _txn, wrapper = lifecycle.wrap(rollback_error=RuntimeError("bug"))
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])
        with pytest.raises(RuntimeError, match="bug"):
            await wrapper.rollback()
        assert lifecycle.released == 1

    async def test_commit_translates_client_errors(self) -> None:
        _txn, wrapper = Lifecycle("native").wrap(commit_error=gexc.Aborted("conflict"))
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])
        with pytest.raises(TransactionAbortedError):
            await wrapper.commit()

    async def test_managed_transaction_cannot_be_ended_by_the_unit_of_work(self) -> None:
        lifecycle = Lifecycle("native")
        txn, wrapper = lifecycle.wrap(managed=True)
        with pytest.raises(InterfaceError, match="commits the transaction itself"):
            await wrapper.commit()
        with pytest.raises(InterfaceError, match="rolls the transaction back itself"):
            await wrapper.rollback()
        assert (txn.commit_kwargs, txn.rollbacks, lifecycle.released) == ([], 0, 0)

    @pytest.mark.parametrize(
        ("managed", "expected"), [(True, gexc.Aborted), (False, TransactionAbortedError)]
    )
    async def test_batch_abort_reaches_the_client_loop_only_when_managed(
        self, managed: bool, expected: type[Exception]
    ) -> None:
        txn, wrapper = Lifecycle("native").wrap(managed=managed)
        txn.batch_status = SimpleNamespace(code=10, message="aborted")
        with pytest.raises(expected):
            await wrapper.batch_update([Statement("UPDATE t SET a = 1 WHERE TRUE")])


class TestThreadedTransaction:
    async def test_any_rollback_error_is_swallowed(self) -> None:
        lifecycle = Lifecycle("threaded")
        _txn, wrapper = lifecycle.wrap(rollback_error=RuntimeError("thread pool is gone"))
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])
        await wrapper.rollback()
        assert lifecycle.released == 1


class TestClientKwargs:
    def test_commit_kwargs(self) -> None:
        assert _common.commit_kwargs(None) == {}
        assert _common.commit_kwargs(TransactionOptions(transaction_tag="tag")) == {}
        kwargs = _common.commit_kwargs(
            TransactionOptions(priority="high", max_commit_delay=dt.timedelta(milliseconds=1))
        )
        assert kwargs["request_options"].priority == HIGH
        assert kwargs["max_commit_delay"] == dt.timedelta(milliseconds=1)

    def test_batch_write_kwargs(self) -> None:
        assert _common.batch_write_kwargs(None) == {}
        kwargs = _common.batch_write_kwargs(
            TransactionOptions(priority="high", exclude_txn_from_change_streams=True)
        )
        assert kwargs["request_options"].priority == HIGH
        assert kwargs["exclude_txn_from_change_streams"] is True
        assert "exclude_txn_from_change_streams" not in _common.batch_write_kwargs(
            TransactionOptions(priority="high")
        )

    def test_multi_use_snapshot_kwargs(self) -> None:
        assert _common.multi_use_snapshot_kwargs(None) == {"multi_use": True}
        exact = ReadOptions(exact_staleness=dt.timedelta(seconds=5))
        assert _common.multi_use_snapshot_kwargs(exact) == {
            "multi_use": True,
            "exact_staleness": dt.timedelta(seconds=5),
        }

    @pytest.mark.parametrize("backend_class", [NativeBackend, ThreadedBackend])
    async def test_bounded_staleness_is_rejected_before_connecting(self, backend_class) -> None:
        bounded = ReadOptions(max_staleness=dt.timedelta(seconds=5))
        backend = backend_class(config())  # never opened
        with pytest.raises(ProgrammingError, match="single-use"):
            async with backend.read_only_transaction(bounded):
                pass


class TestRetryPriority:
    def test_retry_names_the_aborted_transaction_on_a_multiplexed_session(self) -> None:
        txn = SimpleNamespace()
        _common.mark_retry(SimpleNamespace(is_multiplexed=True), txn, b"aborted-id")
        assert txn._multiplexed_session_previous_transaction_id == b"aborted-id"

    @pytest.mark.parametrize(("multiplexed", "retry_of"), [(False, b"aborted-id"), (True, None)])
    def test_first_attempts_and_regular_sessions_are_left_alone(
        self, multiplexed: bool, retry_of: bytes | None
    ) -> None:
        txn = SimpleNamespace()
        _common.mark_retry(SimpleNamespace(is_multiplexed=multiplexed), txn, retry_of)
        assert not hasattr(txn, "_multiplexed_session_previous_transaction_id")

    def test_transaction_id_comes_from_the_client_transaction(self, lifecycle: Lifecycle) -> None:
        txn, wrapper = lifecycle.wrap()
        assert wrapper.transaction_id is None  # nothing ran yet
        txn._transaction_id = b"begun"
        assert wrapper.transaction_id == b"begun"

    async def test_retry_loop_passes_the_aborted_id_to_the_next_attempt(self) -> None:
        class Attempt:
            def __init__(self, transaction_id: bytes, abort: bool) -> None:
                self.transaction_id = transaction_id
                self.abort = abort
                self.rolled_back = False

            async def commit(self) -> None:
                if self.abort:
                    raise TransactionAbortedError("conflict", retry_delay=0)

            async def rollback(self) -> None:
                self.rolled_back = True

        class Backend:
            def __init__(self) -> None:
                self.attempts = [
                    Attempt(b"first", True),
                    Attempt(b"second", True),
                    Attempt(b"third", False),
                ]
                self.retry_of: list[bytes | None] = []

            async def begin(self, options=None, *, retry_of=None):
                self.retry_of.append(retry_of)
                return self.attempts[len(self.retry_of) - 1]

        async def work(txn) -> str:
            return "done"

        backend = Backend()
        assert await _common.retry_transaction(backend, work, None, 5.0) == "done"
        assert backend.retry_of == [None, b"first", b"second"]
        assert [attempt.rolled_back for attempt in backend.attempts] == [True, True, False]


def _answer(index: int) -> SimpleNamespace:
    return SimpleNamespace(
        status=SimpleNamespace(code=0, message=""), indexes=[index], commit_timestamp=None
    )


class TestBatchWriteStreamFailure:
    """Groups answered before the stream breaks were committed: the error says which."""

    async def test_native_error_carries_the_answers_received(self) -> None:
        class Groups:
            def group(self) -> SimpleNamespace:
                return SimpleNamespace()

            async def batch_write(self, **kwargs):
                async def stream():
                    yield _answer(0)
                    yield _answer(1)
                    raise gexc.ServiceUnavailable("stream broke")

                return stream()

        class Context:
            async def __aenter__(self) -> Groups:
                return Groups()

            async def __aexit__(self, *exc_info) -> None:
                return None

        backend = NativeBackend(config())
        backend._database = SimpleNamespace(mutation_groups=Context)

        with pytest.raises(OperationalError) as raised:
            await backend.batch_write([[], [], []])

        partial = raised.value.partial_batch_results
        assert partial is not None
        assert [r.indexes for r in partial] == [(0,), (1,)]
        assert all(r.ok for r in partial)

    async def test_threaded_error_carries_the_answers_received(self) -> None:
        class Groups:
            def group(self) -> SimpleNamespace:
                return SimpleNamespace()

            def batch_write(self, **kwargs):
                yield _answer(0)
                raise gexc.ServiceUnavailable("stream broke")

        class Context:
            def __enter__(self) -> Groups:
                return Groups()

            def __exit__(self, *exc_info) -> None:
                return None

        backend = ThreadedBackend(config())
        backend._executor = ThreadPoolExecutor(max_workers=1)
        backend._database = SimpleNamespace(mutation_groups=Context)
        try:
            with pytest.raises(OperationalError) as raised:
                await backend.batch_write([[], []])
        finally:
            backend._executor.shutdown()

        partial = raised.value.partial_batch_results
        assert partial is not None
        assert [r.indexes for r in partial] == [(0,)]

    async def test_a_failure_before_any_answer_leaves_it_unset(self) -> None:
        class Groups:
            def group(self) -> SimpleNamespace:
                return SimpleNamespace()

            async def batch_write(self, **kwargs):
                raise gexc.ServiceUnavailable("no answer")

        class Context:
            async def __aenter__(self) -> Groups:
                return Groups()

            async def __aexit__(self, *exc_info) -> None:
                return None

        backend = NativeBackend(config())
        backend._database = SimpleNamespace(mutation_groups=Context)

        with pytest.raises(OperationalError) as raised:
            await backend.batch_write([[]])

        assert raised.value.partial_batch_results is None


class BlockingTxn:
    """A synchronous client transaction whose first statement waits for a signal.

    Like the client, it only gets a transaction id when that statement returns.
    """

    def __init__(self) -> None:
        self.started = threading.Event()
        self.proceed = threading.Event()
        self.events: list[str] = []
        self.committed = None
        self.rolled_back = False
        self._transaction_id: bytes | None = None

    def execute_update(self, sql, params=None, param_types=None, request_options=None):
        self.started.set()
        self.proceed.wait(5)
        self._transaction_id = b"txn"
        self.events.append("statement finished")
        return 1

    def rollback(self):
        self.events.append(f"rollback of {self._transaction_id!r}")
        self.rolled_back = True


def open_threaded(max_workers: int = 2, **database) -> ThreadedBackend:
    backend = ThreadedBackend(config())
    backend._executor = ThreadPoolExecutor(max_workers=max_workers)
    backend._database = SimpleNamespace(sessions_manager=None, _spanner_api=None, **database)
    return backend


class TestThreadedCancellation:
    @staticmethod
    async def _cancelled_statement(backend: ThreadedBackend):
        txn = BlockingTxn()
        released = asyncio.Event()
        seen: list[list[str]] = []

        async def release() -> None:
            seen.append(list(txn.events))
            released.set()

        wrapper = _ThreadedReadWrite(backend, txn, None, release)
        task = asyncio.create_task(wrapper.execute_update("UPDATE t SET a = 1 WHERE TRUE"))
        await asyncio.to_thread(txn.started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return txn, wrapper, released, seen

    async def test_rollback_after_a_cancelled_statement_runs_after_it(self) -> None:
        backend = open_threaded()
        txn, wrapper, released, seen = await self._cancelled_statement(backend)

        await asyncio.wait_for(wrapper.rollback(), 1)  # does not wait for the statement
        assert txn.events == []
        txn.proceed.set()
        await asyncio.wait_for(released.wait(), 5)

        # The rollback saw the transaction the statement began, and the session
        # went back to the pool after both.
        assert txn.events == ["statement finished", "rollback of b'txn'"]
        assert seen == [txn.events]
        await backend.close()

    async def test_a_timeout_returns_within_its_budget(self) -> None:
        backend = open_threaded()
        txn = BlockingTxn()

        async def release() -> None:
            pass

        wrapper = _ThreadedReadWrite(backend, txn, None, release)
        loop = asyncio.get_running_loop()
        started = loop.time()
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.1):
                try:
                    await wrapper.execute_update("UPDATE t SET a = 1 WHERE TRUE")
                except BaseException:
                    await wrapper.rollback()  # what retry_transaction and the pool do
                    raise
        assert loop.time() - started < 1
        txn.proceed.set()
        await backend.close()

    async def test_a_session_released_during_a_statement_waits_for_it(self) -> None:
        backend = open_threaded()
        txn, wrapper, released, seen = await self._cancelled_statement(backend)

        await asyncio.wait_for(wrapper._finish(), 1)  # what a cancelled commit runs
        assert not released.is_set()
        txn.proceed.set()
        await asyncio.wait_for(released.wait(), 5)

        assert seen == [["statement finished"]]  # released after it, not rolled back
        await backend.close()

    async def test_close_fails_queued_calls_with_interface_error(self) -> None:
        backend = open_threaded(max_workers=1)
        busy, proceed = threading.Event(), threading.Event()

        def block() -> str:
            busy.set()
            proceed.wait(5)
            return "done"

        running = asyncio.create_task(backend._run(block))
        await asyncio.to_thread(busy.wait, 5)
        queued = asyncio.create_task(backend._run(lambda: "never"))
        await asyncio.sleep(0)

        await backend.close()
        proceed.set()

        with pytest.raises(InterfaceError, match="closed"):
            await queued
        assert await running == "done"

    async def test_a_caller_cancellation_stays_a_cancellation(self) -> None:
        backend = open_threaded(max_workers=1)
        busy, proceed = threading.Event(), threading.Event()

        def block() -> None:
            busy.set()
            proceed.wait(5)

        task = asyncio.create_task(backend._run(block))
        await asyncio.to_thread(busy.wait, 5)
        task.cancel()
        await backend.close()  # the backend closes before the task resumes
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await task


class TestSessionRelease:
    @pytest.mark.parametrize("kind", ["native", "threaded"])
    async def test_failed_release_does_not_hide_a_commit(
        self, kind: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        lifecycle = Lifecycle(kind)

        async def failing_release() -> None:
            raise InterfaceError("the backend is closed")

        lifecycle.release = failing_release  # type: ignore[method-assign]
        txn, wrapper = lifecycle.wrap()
        wrapper.buffer([Mutation.insert("t", ["id"], [(1,)])])

        result = await wrapper.commit()

        assert result.commit_timestamp == STAMP
        assert txn.committed == STAMP
        assert "could not release the session" in caplog.text


class TestAdminChannel:
    @staticmethod
    def admin_database(closed: list[str], *, is_async: bool) -> dict:
        async def aclose() -> None:
            closed.append("admin")

        def close() -> None:
            closed.append("admin")

        transport = SimpleNamespace(close=aclose if is_async else close)
        client = SimpleNamespace(_database_admin_api=SimpleNamespace(transport=transport))
        return {"_instance": SimpleNamespace(_client=client)}

    async def test_threaded_close_closes_the_admin_channel(self) -> None:
        closed: list[str] = []
        backend = open_threaded(**self.admin_database(closed, is_async=False))
        await backend.close()
        assert closed == ["admin"]

    async def test_native_close_closes_the_admin_channel(self) -> None:
        closed: list[str] = []
        backend = NativeBackend(config())
        backend._database = SimpleNamespace(
            close=_noop, _spanner_api=None, **self.admin_database(closed, is_async=True)
        )
        await backend.close()
        assert closed == ["admin"]

    def test_a_database_without_ddl_has_no_admin_channel(self) -> None:
        database = SimpleNamespace(_instance=SimpleNamespace(_client=SimpleNamespace()))
        assert _common.close_admin_transport(database) is None


class TestInsertCommits:
    async def test_inserts_commit_in_a_begun_transaction_that_retries(self) -> None:
        class Attempt:
            def __init__(self, abort: bool) -> None:
                self.abort = abort
                self.transaction_id = b"id"
                self.buffered: list[Mutation] = []

            def buffer(self, mutations) -> None:
                self.buffered.extend(mutations)

            async def commit(self) -> CommitResult:
                if self.abort:
                    raise TransactionAbortedError("conflict", retry_delay=0)
                return CommitResult(commit_timestamp=dt.datetime(2026, 1, 1, tzinfo=dt.UTC))

            async def rollback(self) -> None:
                pass

        attempts = [Attempt(True), Attempt(False)]
        begun: list[tuple[TransactionOptions | None, bytes | None]] = []

        class Backend:
            async def begin(self, options=None, *, retry_of=None):
                begun.append((options, retry_of))
                return attempts.pop(0) if attempts else None

        first, second = attempts
        options = TransactionOptions(transaction_tag="load", priority="high")
        mutations = [Mutation.insert("t", ["a"], [(1,)])]
        result = await _common.commit_in_transaction(Backend(), mutations, options)
        assert result.commit_timestamp == dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
        assert first.buffered == mutations
        assert second.buffered == mutations
        # Every attempt gets the options; the retry names the aborted transaction.
        assert begun == [(options, None), (options, b"id")]

    async def test_threaded_inserts_are_encoded_in_the_pool(self) -> None:
        encoded_in: list[str] = []

        class Txn:
            committed = None
            rolled_back = False

            def insert(self, table, columns, values) -> None:
                encoded_in.append(threading.current_thread().name)

        backend = open_threaded()
        wrapper = _ThreadedReadWrite(backend, Txn(), None, release=None)
        await wrapper.buffer_in_pool([Mutation.insert("t", ["a"], [(1,)])])
        await backend.close()
        assert len(encoded_in) == 1
        assert encoded_in[0] != threading.current_thread().name
        assert wrapper.has_writes

    @pytest.mark.parametrize("backend_class", [NativeBackend, ThreadedBackend])
    @pytest.mark.parametrize(
        ("mutations", "begun"),
        [
            ([Mutation.insert("t", ["a"], [(1,)])], True),
            ([Mutation.update("t", ["a"], [(1,)]), Mutation.insert("t", ["a"], [(2,)])], True),
            ([Mutation.insert_or_update("t", ["a"], [(1,)])], False),
            ([Mutation.delete("t", [(1,)])], False),
        ],
        ids=["insert", "mixed", "upsert", "delete"],
    )
    async def test_only_inserts_avoid_blind_writes(
        self, backend_class, mutations, begun: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        routed: list[str] = []

        async def commit_in_transaction(backend, mutations, options, **kwargs) -> CommitResult:
            routed.append("begun")
            return CommitResult()

        class Batch:
            committed = None

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> None:
                routed.append("blind")

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc) -> None:
                routed.append("blind")

            def __getattr__(self, name):
                return lambda *args: None

        monkeypatch.setattr(_common, "commit_in_transaction", commit_in_transaction)
        backend = backend_class(config())
        backend._executor = ThreadPoolExecutor(max_workers=1)
        backend._database = SimpleNamespace(batch=lambda **kwargs: Batch())
        try:
            await backend.commit_mutations(mutations)
        finally:
            backend._executor.shutdown()
        assert routed == ["begun" if begun else "blind"]


class TestMutationRows:
    @pytest.mark.parametrize("row", [(1, 2, 3), (1,)], ids=["long", "short"])
    def test_a_row_needs_one_value_per_column(self, row) -> None:
        with pytest.raises(ValueError, match="row 1 has"):
            Mutation.insert("t", ["a", "b"], [(0, 0), row])

    def test_column_types_cannot_change_after_validation(self) -> None:
        declared = {"a": param_types.FLOAT64}
        mutation = Mutation.insert("t", ["a"], [(1,)], column_types=declared)
        declared["b"] = param_types.NUMERIC
        assert dict(mutation.column_types or {}) == {"a": param_types.FLOAT64}
        with pytest.raises(TypeError):
            mutation.column_types["b"] = param_types.NUMERIC  # type: ignore[index]

    def test_untyped_rows_are_sent_whole(self) -> None:
        sent: list[list[list[object]]] = []
        target = SimpleNamespace(insert=lambda table, columns, rows: sent.append(rows))
        _common.apply_mutations(target, [Mutation.insert("t", ["a", "b"], [(1, b"x")])])
        assert sent == [[[1, base64.b64encode(b"x")]]]
