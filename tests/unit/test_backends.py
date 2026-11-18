from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from google.cloud.spanner_v1 import RequestOptions

from aiospanner import DatabaseConfig, InterfaceError, Statement, TransactionOptions
from aiospanner.backends import threaded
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
