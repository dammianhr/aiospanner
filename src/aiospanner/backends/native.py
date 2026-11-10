"""Backend on the asyncio client of ``google-cloud-spanner``.

This is the only module allowed to import ``google.cloud.spanner_v1.AsyncClient``
or anything under ``google.cloud.spanner_v1._async``. The upstream asyncio API
is marked experimental; keeping it here lets
:class:`~aiospanner.backends.threaded.ThreadedBackend` replace it without
changes elsewhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, TypeVar

from google.api_core import exceptions as gexc
from google.cloud.spanner_v1.types import Type

from aiospanner.backends import _common
from aiospanner.backends._common import raise_batch_status, translating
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
from aiospanner.errors import InterfaceError, ProgrammingError
from aiospanner.params import prepare_params, row_normalizer

__all__ = ["NativeBackend"]

T = TypeVar("T")


class NativeBackend(Backend):
    """Backend that uses ``google.cloud.spanner_v1.AsyncClient``.

    Sessions are managed by the client (multiplexed sessions by default), and
    reads stream through the client's ``StreamedResultSet``, which assembles
    rows across ``PartialResultSet`` chunks.
    """

    def __init__(self, config: DatabaseConfig) -> None:
        super().__init__(config)
        self._database: Any = None
        self._lock = asyncio.Lock()

    @property
    def database(self) -> Any:
        """The client ``Database`` object.

        Raises:
            InterfaceError: If the backend is not open.
        """
        if self._database is None:
            raise InterfaceError("the backend is not open; call open() first")
        return self._database

    async def open(self) -> None:
        """Create the client and resolve the database. Idempotent."""
        async with self._lock:
            if self._database is not None:
                return
            from google.cloud.spanner_v1 import AsyncClient

            with translating():
                client = AsyncClient(**_common.client_kwargs(self.config))
                instance = client.instance(self.config.path.instance)
                self._database = await instance.database(
                    self.config.path.database, database_role=self.config.database_role
                )

    async def close(self) -> None:
        """Stop session maintenance and close the gRPC channel. Idempotent."""
        async with self._lock:
            database, self._database = self._database, None
            if database is None:
                return
            try:
                await database.close()
            finally:
                result = _common.close_transport(database)
                if inspect.isawaitable(result):
                    await result

    async def execute_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        options: ReadOptions | None = None,
    ) -> ResultSet:
        """Run a query in a single-use read-only transaction."""
        values, types = prepare_params(params, param_types)
        kwargs = options.snapshot_kwargs() if options else {}
        with translating():
            async with self.database.snapshot(**kwargs) as snapshot:
                streamed = await snapshot.execute_sql(
                    sql,
                    params=values,
                    param_types=types,
                    request_options=_common.read_request_options(options),
                )
                rows = [row async for row in streamed]
                return _common.result_set(streamed.fields, rows)

    async def stream_query(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        options: ReadOptions | None = None,
    ) -> AsyncIterator[tuple[Any, ...]]:
        """Stream query rows from a single-use read-only transaction."""
        values, types = prepare_params(params, param_types)
        kwargs = options.snapshot_kwargs() if options else {}
        with translating():
            async with self.database.snapshot(**kwargs) as snapshot:
                streamed = await snapshot.execute_sql(
                    sql,
                    params=values,
                    param_types=types,
                    request_options=_common.read_request_options(options),
                )
                normalize: Callable[[Sequence[Any]], tuple[Any, ...]] | None = None
                async for row in streamed:
                    if normalize is None:  # the metadata arrives with the first row
                        normalize = row_normalizer(_common.field_types(streamed.fields))
                    yield normalize(row)

    def read_only_transaction(
        self, options: ReadOptions | None = None
    ) -> AbstractAsyncContextManager[ReadOnlyTransaction]:
        """Open a multi-use read-only snapshot."""
        return self._read_only(options)

    @asynccontextmanager
    async def _read_only(self, options: ReadOptions | None) -> AsyncIterator[ReadOnlyTransaction]:
        if options is not None and options.is_bounded:
            raise ProgrammingError(
                "max_staleness and min_read_timestamp are only valid for single-use reads"
            )
        kwargs = options.snapshot_kwargs() if options else {}
        with translating():
            async with self.database.snapshot(multi_use=True, **kwargs) as snapshot:
                yield _NativeReadOnly(snapshot, options)

    async def begin(self, options: TransactionOptions | None = None) -> ReadWriteTransaction:
        """Start an interactive read-write transaction on a client-managed session."""
        from google.cloud.spanner_v1._async.database_sessions_manager import TransactionType

        manager = self.database.sessions_manager
        with translating():
            session = await manager.get_session(TransactionType.READ_WRITE)
        txn = session.transaction()
        _common.configure_transaction(txn, options)
        return _NativeReadWrite(txn, options, release=lambda: manager.put_session(session))

    async def run_in_transaction(
        self,
        fn: TransactionFn[T],
        options: TransactionOptions | None = None,
        *,
        timeout: float | None = None,
    ) -> T:
        """Run ``fn`` with the client's retry loop, which keeps lock priority across retries."""
        kwargs = _common.run_in_transaction_kwargs(options)
        kwargs["timeout_secs"] = (
            timeout if timeout is not None else _common.DEFAULT_TRANSACTION_TIMEOUT
        )

        returned = False

        async def unit_of_work(txn: Any) -> T:
            nonlocal returned
            returned = False
            value = await fn(_NativeReadWrite(txn, options, release=None, managed=True))
            returned = True
            return value

        with translating():
            try:
                result: T = await self.database.run_in_transaction(unit_of_work, **kwargs)
            except ValueError as exc:
                if not returned:
                    raise  # raised by fn itself
                # fn returned, so the error comes from the commit the client runs:
                # it reports state errors, such as a transaction whose only
                # statement failed and never began, with ValueError.
                raise InterfaceError(f"cannot commit: {exc}") from exc
            return result

    async def commit_mutations(
        self, mutations: Sequence[Mutation], options: TransactionOptions | None = None
    ) -> CommitResult:
        """Apply mutations atomically in one blind-write commit."""
        with translating():
            async with self.database.batch(**_common.batch_kwargs(options)) as batch:
                _common.apply_mutations(batch, mutations)
            return CommitResult(commit_timestamp=batch.committed)

    async def batch_write(
        self,
        groups: Sequence[Sequence[Mutation]],
        options: TransactionOptions | None = None,
    ) -> list[BatchWriteResult]:
        """Apply independent mutation groups with ``BatchWrite``."""
        results: list[BatchWriteResult] = []
        with translating():
            async with self.database.mutation_groups() as mutation_groups:
                for group in groups:
                    _common.apply_mutations(mutation_groups.group(), group)
                kwargs: dict[str, Any] = {}
                req = _common.commit_request_options(options)
                if req is not None:
                    kwargs["request_options"] = req
                if options is not None and options.exclude_txn_from_change_streams:
                    kwargs["exclude_txn_from_change_streams"] = True
                responses = await mutation_groups.batch_write(**kwargs)
                if hasattr(responses, "__aiter__"):
                    async for response in responses:
                        results.append(_common.batch_write_result(response))
                else:
                    results.extend(_common.batch_write_result(response) for response in responses)
        return results

    async def execute_partitioned_dml(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
    ) -> int:
        """Run partitioned DML and return the lower bound of affected rows."""
        values, types = prepare_params(params, param_types)
        with translating():
            count = await self.database.execute_partitioned_dml(
                sql, params=values, param_types=types
            )
        return int(count)

    async def update_ddl(self, statements: Sequence[str]) -> None:
        """Apply schema statements and wait for the long-running operation."""
        if not statements:
            return
        with translating():
            operation = await self.database.update_ddl(list(statements))
            await operation.result()


class _NativeReadOnly(ReadOnlyTransaction):
    def __init__(self, snapshot: Any, options: ReadOptions | None) -> None:
        self._snapshot = snapshot
        self._options = options

    async def execute_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> ResultSet:
        values, types = prepare_params(params, param_types)
        with translating():
            streamed = await self._snapshot.execute_sql(
                sql,
                params=values,
                param_types=types,
                request_options=_common.read_request_options(self._options, request_tag),
            )
            rows = [row async for row in streamed]
            return _common.result_set(streamed.fields, rows)


class _NativeReadWrite(ReadWriteTransaction):
    """Wraps a client ``Transaction``.

    In managed mode the client's ``run_in_transaction`` owns commit and
    rollback, and ``Aborted`` must reach its retry loop untranslated.
    """

    def __init__(
        self,
        txn: Any,
        options: TransactionOptions | None,
        *,
        release: Any,
        managed: bool = False,
    ) -> None:
        self._txn = txn
        self._options = options
        self._release = release
        self._managed = managed
        self._used = False
        self._writes = False
        self._done = False

    @property
    def has_writes(self) -> bool:
        return self._writes

    def _check_open(self) -> None:
        if self._done:
            raise InterfaceError("the transaction has already ended")

    async def execute_sql(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> ResultSet:
        self._check_open()
        values, types = prepare_params(params, param_types)
        self._used = True
        with translating(keep_aborted=self._managed):
            streamed = await self._txn.execute_sql(
                sql,
                params=values,
                param_types=types,
                request_options=_common.statement_request_options(self._options, request_tag),
            )
            rows = [row async for row in streamed]
        result = _common.result_set(streamed.fields, rows)
        stats = getattr(streamed, "stats", None)
        if stats is not None and "row_count_exact" in stats:
            result.row_count = int(stats.row_count_exact)
            self._writes = True
        return result

    async def execute_update(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        param_types: Mapping[str, Type] | None = None,
        *,
        request_tag: str | None = None,
    ) -> int:
        self._check_open()
        values, types = prepare_params(params, param_types)
        self._used = True
        with translating(keep_aborted=self._managed):
            count = await self._txn.execute_update(
                sql,
                params=values,
                param_types=types,
                request_options=_common.statement_request_options(self._options, request_tag),
            )
        self._writes = True
        return int(count)

    async def batch_update(self, statements: Sequence[Statement]) -> list[int]:
        self._check_open()
        prepared = []
        for statement in statements:
            values, types = prepare_params(statement.params, statement.param_types)
            prepared.append((statement.sql, values or {}, types or {}))
        self._used = True
        with translating(keep_aborted=self._managed):
            status, counts = await self._txn.batch_update(
                prepared, request_options=_common.statement_request_options(self._options)
            )
        if counts:
            self._writes = True
        raise_batch_status(status, len(counts), keep_aborted=self._managed)
        return [int(count) for count in counts]

    def buffer(self, mutations: Sequence[Mutation]) -> None:
        self._check_open()
        if mutations:
            self._used = True
            self._writes = True
            _common.apply_mutations(self._txn, mutations)

    async def commit(self) -> CommitResult:
        if self._managed:
            raise InterfaceError("run_in_transaction commits the transaction itself")
        self._check_open()
        try:
            if not self._used:
                return CommitResult()
            kwargs: dict[str, Any] = {}
            req = _common.commit_request_options(self._options)
            if req is not None:
                kwargs["request_options"] = req
            if self._options is not None and self._options.max_commit_delay is not None:
                kwargs["max_commit_delay"] = self._options.max_commit_delay
            with translating():
                try:
                    timestamp = await self._txn.commit(**kwargs)
                except ValueError as exc:
                    # The client reports state errors, such as a transaction whose
                    # only statement failed and never began, with ValueError.
                    raise InterfaceError(f"cannot commit: {exc}") from exc
            return CommitResult(commit_timestamp=timestamp)
        finally:
            await self._finish()

    async def rollback(self) -> None:
        if self._managed:
            raise InterfaceError("run_in_transaction rolls the transaction back itself")
        if self._done:
            return
        try:
            if self._used and self._txn.committed is None and not self._txn.rolled_back:
                # Rollback is best effort: an aborted or expired transaction is
                # already gone on the server, and Spanner releases its locks.
                with contextlib.suppress(gexc.GoogleAPICallError, ValueError):
                    await self._txn.rollback()
        finally:
            await self._finish()

    async def _finish(self) -> None:
        self._done = True
        if self._release is not None:
            release, self._release = self._release, None
            await release()
