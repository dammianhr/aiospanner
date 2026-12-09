"""Backend on the stable synchronous client, run in a bounded thread pool.

Use it when the experimental asyncio client is not an option. Every client call
runs in a dedicated :class:`~concurrent.futures.ThreadPoolExecutor`, so the event
loop never blocks; concurrency is bounded by ``DatabaseConfig.max_workers``.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import sys
import threading
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from functools import partial
from typing import Any, TypeVar, cast

from google.cloud.spanner_v1.types import Type

from aiospanner.backends import _common
from aiospanner.backends._common import translating
from aiospanner.backends.base import (
    Backend,
    BatchWriteResult,
    CommitResult,
    Mutation,
    ReadOnlyTransaction,
    ReadOptions,
    ReadWriteTransaction,
    ResultSet,
    Statement,
    TransactionFn,
    TransactionOptions,
)
from aiospanner.config import DatabaseConfig
from aiospanner.errors import Error, InterfaceError
from aiospanner.params import prepare_params, row_normalizer

__all__ = ["ThreadedBackend"]

T = TypeVar("T")

_STREAM_CHUNK = 500
_logger = logging.getLogger("aiospanner")


def _log_detached_failure(future: Future[Any]) -> None:
    if not future.cancelled() and future.exception() is not None:
        _logger.error("a detached rollback or session release failed", exc_info=future.exception())


class ThreadedBackend(Backend):
    """Backend that runs ``google.cloud.spanner_v1.Client`` in a thread pool."""

    def __init__(self, config: DatabaseConfig) -> None:
        super().__init__(config)
        self._database: Any = None
        self._executor: ThreadPoolExecutor | None = None
        self._lock = asyncio.Lock()

    @property
    def database(self) -> Any:
        """The synchronous client ``Database`` object.

        Raises:
            InterfaceError: If the backend is not open.
        """
        if self._database is None:
            raise InterfaceError("the backend is not open; call open() first")
        return self._database

    async def _run(self, fn: Callable[..., T], *args: Any) -> T:
        executor = self._executor
        if executor is None:
            raise InterfaceError("the backend is not open; call open() first")
        loop = asyncio.get_running_loop()
        try:
            with translating():
                return await loop.run_in_executor(executor, partial(fn, *args))
        except (asyncio.CancelledError, ValueError) as exc:
            # close() cancels the calls still queued, and closes the channel of
            # those running, which then fail with "closed channel". Report both
            # as a closed backend, unless the caller itself was cancelled.
            task = asyncio.current_task()
            cancelled_by_caller = task is not None and task.cancelling() > 0
            if self._executor is executor or cancelled_by_caller:
                raise
            raise InterfaceError("the backend was closed during the call") from exc

    def _detach(self, fn: Callable[[], Any]) -> None:
        """Run ``fn`` in the thread pool without waiting; log what it raises."""
        executor = self._executor
        if executor is None:
            return  # closed: the client's session pool is gone too
        try:
            future = executor.submit(fn)
        except RuntimeError:
            return  # shut down concurrently
        future.add_done_callback(_log_detached_failure)

    async def open(self) -> None:
        """Create the thread pool and the client. Idempotent."""
        async with self._lock:
            if self._database is not None:
                return
            kwargs = _common.client_kwargs(self.config)  # validate before starting threads
            executor = ThreadPoolExecutor(
                max_workers=self.config.max_workers, thread_name_prefix="aiospanner"
            )
            self._executor = executor

            def _open() -> Any:
                from google.cloud.spanner_v1 import Client

                client = Client(**kwargs)
                instance = client.instance(self.config.path.instance)
                return instance.database(
                    self.config.path.database, database_role=self.config.database_role
                )

            try:
                self._database = await self._run(_open)
            except BaseException:
                # Do not leave worker threads behind when the client cannot be built.
                self._executor = None
                executor.shutdown(wait=False, cancel_futures=True)
                raise

    async def close(self) -> None:
        """Release sessions and shut the thread pool down. Idempotent."""
        async with self._lock:
            database, self._database = self._database, None
            executor = self._executor
            try:
                if database is not None:
                    # Database.close() joins the multiplexed-session maintenance
                    # thread, which only checks its stop event every 10 minutes.
                    # The thread is a daemon holding a weak reference, so setting
                    # the event and dropping the database is enough to stop it.
                    manager = getattr(database, "sessions_manager", None)
                    stop = getattr(manager, "_multiplexed_session_terminate_event", None)
                    if stop is not None:
                        stop.set()
                    # Closing a gRPC channel does not block, so it runs inline.
                    try:
                        _common.close_transport(database)
                    finally:  # one channel failing to close must not keep the other open
                        _common.close_admin_transport(database)
            finally:
                self._executor = None
                if executor is not None:
                    executor.shutdown(wait=False, cancel_futures=True)

    async def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        options: ReadOptions | None = None,
    ) -> ResultSet:
        """Run a query in a single-use read-only transaction."""
        values, types = prepare_params(params, param_types, self.config.dialect)
        kwargs = options.snapshot_kwargs() if options else {}
        database = self.database

        def _query() -> ResultSet:
            with database.snapshot(**kwargs) as snapshot:
                with _common.decoding_results():
                    streamed = snapshot.execute_sql(
                        sql,
                        params=values,
                        param_types=types,
                        request_options=_common.read_request_options(options),
                        **_common.call_kwargs(options),
                    )
                    rows = list(streamed)
                return _common.result_set(streamed.fields, rows)

        return await self._run(_query)

    async def stream_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        options: ReadOptions | None = None,
    ) -> AsyncIterator[tuple[Any, ...]]:
        """Stream query rows, fetching them from a worker thread in chunks."""
        values, types = prepare_params(params, param_types, self.config.dialect)
        kwargs = options.snapshot_kwargs() if options else {}
        database = self.database

        def _open() -> tuple[Any, Any, Any]:
            checkout = database.snapshot(**kwargs)
            snapshot = checkout.__enter__()
            try:
                with _common.decoding_results():
                    streamed = snapshot.execute_sql(
                        sql,
                        params=values,
                        param_types=types,
                        request_options=_common.read_request_options(options),
                        **_common.call_kwargs(options),
                    )
                    return checkout, streamed, iter(streamed)
            except BaseException:
                checkout.__exit__(*sys.exc_info())
                raise

        # A consumer cancelled while a chunk is being read leaves that thread
        # running: closing the snapshot waits for it instead of racing it.
        reading = threading.Lock()

        def _next_chunk() -> list[Any]:
            with reading, _common.decoding_results():
                return list(itertools.islice(rows, _STREAM_CHUNK))

        def _close() -> None:
            with reading:
                checkout.__exit__(None, None, None)

        checkout, streamed, rows = await self._run(_open)
        try:
            normalize: Callable[[Sequence[Any]], tuple[Any, ...]] | None = None
            while True:
                chunk = await self._run(_next_chunk)
                if not chunk:
                    break
                if normalize is None:  # the metadata arrives with the first row
                    normalize = row_normalizer(_common.field_types(streamed.fields))
                for row in chunk:
                    yield normalize(row)
        finally:
            await self._run(_close)

    def read_only_transaction(
        self, options: ReadOptions | None = None
    ) -> AbstractAsyncContextManager[ReadOnlyTransaction]:
        """Open a multi-use read-only snapshot."""
        return self._read_only(options)

    @asynccontextmanager
    async def _read_only(self, options: ReadOptions | None) -> AsyncIterator[ReadOnlyTransaction]:
        kwargs = _common.multi_use_snapshot_kwargs(options)  # validates before connecting
        checkout = self.database.snapshot(**kwargs)
        snapshot = await self._run(checkout.__enter__)
        try:
            yield _ThreadedReadOnly(self, snapshot, options, self.config.dialect)
        finally:
            await self._run(checkout.__exit__, None, None, None)

    async def begin(
        self,
        options: TransactionOptions | None = None,
        *,
        retry_of: bytes | None = None,
    ) -> ReadWriteTransaction:
        """Start an interactive read-write transaction on a client-managed session."""
        from google.cloud.spanner_v1.database_sessions_manager import TransactionType

        manager = self.database.sessions_manager
        session = await self._run(manager.get_session, TransactionType.READ_WRITE)
        txn = session.transaction()
        _common.configure_transaction(txn, options)
        _common.mark_retry(session, txn, retry_of)
        return _ThreadedReadWrite(
            self,
            txn,
            options,
            lambda: self._run(manager.put_session, session),
            self.config.dialect,
        )

    async def run_in_transaction(
        self,
        fn: TransactionFn[T],
        options: TransactionOptions | None = None,
        *,
        timeout: float | None = None,
    ) -> T:
        """Run ``fn`` in a read-write transaction, retrying the whole unit on abort."""
        return await _common.retry_transaction(self, fn, options, timeout)

    async def commit_mutations(
        self, mutations: Sequence[Mutation], options: TransactionOptions | None = None
    ) -> CommitResult:
        """Apply mutations atomically in one commit.

        Mutations with an insert commit in a begun transaction, which Spanner
        applies once even when the client resends the commit; the others go
        out as a blind write, which applies the same rows when it is resent.
        """
        if any(mutation.kind == "insert" for mutation in mutations):
            return await _common.commit_in_transaction(
                self, mutations, options, buffer=_buffer_in_pool
            )
        database = self.database
        kwargs = _common.batch_kwargs(options)

        def _commit() -> CommitResult:
            with database.batch(**kwargs) as batch:
                _common.apply_mutations(batch, mutations)
            return CommitResult(commit_timestamp=batch.committed)

        return await self._run(_commit)

    async def batch_write(
        self,
        groups: Sequence[Sequence[Mutation]],
        options: TransactionOptions | None = None,
    ) -> list[BatchWriteResult]:
        """Apply independent mutation groups with ``BatchWrite``."""
        database = self.database
        kwargs = _common.batch_write_kwargs(options)

        results: list[BatchWriteResult] = []

        def _write() -> None:
            with database.mutation_groups() as mutation_groups:
                for group in groups:
                    _common.apply_mutations(mutation_groups.group(), group)
                for response in mutation_groups.batch_write(**kwargs):
                    results.append(_common.batch_write_result(response))

        try:
            await self._run(_write)
        except Error as error:
            # Groups answered before the stream failed were committed: keep what is known.
            error.partial_batch_results = results or None
            raise
        return results

    async def execute_partitioned_dml(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
    ) -> int:
        """Run partitioned DML and return the lower bound of affected rows."""
        values, types = prepare_params(params, param_types, self.config.dialect)
        count = await self._run(
            partial(self.database.execute_partitioned_dml, sql, params=values, param_types=types)
        )
        return int(count)

    async def update_ddl(self, statements: Sequence[str], *, timeout: float | None = None) -> None:
        """Apply schema statements and wait for the long-running operation."""
        if not statements:
            return
        database = self.database

        def _ddl() -> None:
            operation = database.update_ddl(list(statements))
            try:
                # Without a timeout, keep the client's own polling limit.
                operation.result() if timeout is None else operation.result(timeout=timeout)
            except TimeoutError as exc:
                raise _common.ddl_timed_out(timeout) from exc

        await self._run(_ddl)


class _ThreadedReadOnly(ReadOnlyTransaction):
    def __init__(
        self,
        backend: ThreadedBackend,
        snapshot: Any,
        options: ReadOptions | None,
        dialect: str = "googlesql",
    ) -> None:
        self._backend = backend
        self._snapshot = snapshot
        self._options = options
        self._dialect = dialect

    async def execute_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> ResultSet:
        values, types = prepare_params(params, param_types, self._dialect)

        def _query() -> ResultSet:
            with _common.decoding_results():
                streamed = self._snapshot.execute_sql(
                    sql,
                    params=values,
                    param_types=types,
                    request_options=_common.read_request_options(self._options, request_tag),
                    **_common.call_kwargs(self._options),
                )
                rows = list(streamed)
            return _common.result_set(streamed.fields, rows)

        return await self._backend._run(_query)


async def _buffer_in_pool(txn: ReadWriteTransaction, mutations: Sequence[Mutation]) -> None:
    # The client encodes mutations to protobuf as they are added: keep that off
    # the event loop, as the blind-write commit does.
    await cast(_ThreadedReadWrite, txn).buffer_in_pool(mutations)


class _ThreadedReadWrite(_common.BaseReadWrite):
    """Wraps a synchronous client ``Transaction``; every call runs in the thread pool.

    Cancelling the task that awaits a call does not stop the worker thread
    running it. Every call to the client transaction holds ``_busy``, so the
    rollback and the session release that follow a cancelled statement run
    after it: the client begins the transaction inline with the first
    statement, and a rollback that ran first would find no transaction to roll
    back. They run as a detached job in the thread pool, so a timeout or a
    cancellation returns at once instead of waiting for the statement. A commit
    still waits, because it reports the outcome.

    A task cancelled in the microseconds between a worker taking the statement
    and the statement taking ``_busy`` can still let the rollback go first;
    Spanner then aborts the idle transaction and releases its locks.
    """

    def __init__(
        self,
        backend: ThreadedBackend,
        txn: Any,
        options: TransactionOptions | None,
        release: Callable[[], Any],
        dialect: str = "googlesql",
    ) -> None:
        super().__init__(txn, options, release, dialect)
        self._backend = backend
        self._busy = threading.Lock()

    async def _call(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        def locked() -> T:
            with self._busy:
                return fn(*args, **kwargs)

        return await self._backend._run(locked)

    async def buffer_in_pool(self, mutations: Sequence[Mutation]) -> None:
        """Like :meth:`buffer`, encoding the mutations in the thread pool."""
        self._check_open()
        if mutations:
            self._used = True
            self._writes = True
            await self._call(_common.apply_mutations, self._txn, mutations)

    async def rollback(self) -> None:
        if self._done or not self._busy.locked():
            await super().rollback()
            return
        self._detach_finish(rollback=True)

    async def _finish(self) -> None:
        if self._release is not None and self._busy.locked():
            self._detach_finish(rollback=False)
            return
        await super()._finish()

    def _detach_finish(self, *, rollback: bool) -> None:
        """End the transaction after the running call, without waiting for it."""
        self._done = True
        release, self._release = self._release, None
        loop = asyncio.get_running_loop()

        def when_idle() -> None:
            try:
                with self._busy:
                    txn = self._txn
                    if rollback and self._used and txn.committed is None and not txn.rolled_back:
                        with contextlib.suppress(Exception):  # best effort, as in rollback()
                            txn.rollback()
            finally:
                if release is not None:
                    with contextlib.suppress(RuntimeError):  # the loop is closed
                        asyncio.run_coroutine_threadsafe(_common.release_session(release), loop)

        self._backend._detach(when_idle)

    async def execute_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> ResultSet:
        self._check_open()
        values, types = prepare_params(params, param_types, self._dialect)
        self._used = True

        def _query() -> tuple[ResultSet, Any]:
            with _common.decoding_results():
                streamed = self._txn.execute_sql(
                    sql,
                    params=values,
                    param_types=types,
                    request_options=self._statement_options(request_tag),
                    **self._call_kwargs(),
                )
                rows = list(streamed)
            return _common.result_set(streamed.fields, rows), getattr(streamed, "stats", None)

        result, stats = await self._call(_query)
        return self._record_result(result, stats)

    async def execute_update(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> int:
        self._check_open()
        values, types = prepare_params(params, param_types, self._dialect)
        self._used = True
        count = await self._call(
            self._txn.execute_update,
            sql,
            params=values,
            param_types=types,
            request_options=self._statement_options(request_tag),
            **self._call_kwargs(),
        )
        self._writes = True
        return int(count)

    async def batch_update(self, statements: Sequence[Statement]) -> list[int]:
        self._check_open()
        prepared = _common.prepare_statements(statements, self._dialect)
        self._used = True
        status, counts = await self._call(
            self._txn.batch_update,
            prepared,
            request_options=self._statement_options(),
            **self._call_kwargs(),
        )
        return self._record_batch(status, counts)

    async def _client_commit(self, kwargs: dict[str, Any]) -> Any:
        return await self._call(self._txn.commit, **kwargs)

    async def _client_rollback(self) -> None:
        await self._call(self._txn.rollback)
