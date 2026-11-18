import datetime as dt
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from google.api_core import exceptions as gexc
from google.cloud.spanner_v1 import RequestOptions

from aiospanner import (
    DatabaseConfig,
    InterfaceError,
    Mutation,
    ProgrammingError,
    ReadOptions,
    Statement,
    TransactionAbortedError,
    TransactionOptions,
)
from aiospanner.backends import _common, threaded
from aiospanner.backends.native import NativeBackend, _NativeReadWrite
from aiospanner.backends.threaded import ThreadedBackend, _ThreadedReadWrite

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

    async def execute_update(self, sql, params=None, param_types=None, request_options=None):
        self.sent.append(request_options)
        return 1

    async def batch_update(self, statements, request_options=None):
        self.sent.append(request_options)
        return SimpleNamespace(code=0), [1] * len(statements)


class SyncTxn:
    """Records the request options the threaded transaction wrapper sends."""

    def __init__(self) -> None:
        self.sent: list[RequestOptions | None] = []

    def execute_update(self, sql, params=None, param_types=None, request_options=None):
        self.sent.append(request_options)
        return 1

    def batch_update(self, statements, request_options=None):
        self.sent.append(request_options)
        return SimpleNamespace(code=0), [1] * len(statements)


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
            raise RuntimeError("no credentials")

        monkeypatch.setattr(threaded, "ThreadPoolExecutor", RecordingExecutor)
        monkeypatch.setattr(spanner_v1, "Client", failing_client)
        backend = ThreadedBackend(config())

        with pytest.raises(RuntimeError, match="no credentials"):
            await backend.open()

        assert len(created) == 1
        assert created[0]._shutdown
        with pytest.raises(InterfaceError, match="not open"):
            await backend.execute_query("SELECT 1")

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
