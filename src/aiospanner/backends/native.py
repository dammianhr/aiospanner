"""Backend on the asyncio client of ``google-cloud-spanner``.

This is the only module allowed to import ``google.cloud.spanner_v1.AsyncClient``
or anything under ``google.cloud.spanner_v1._async``. The upstream asyncio API
is marked experimental; keeping it here lets
:class:`~aiospanner.backends.threaded.ThreadedBackend` replace it without
changes elsewhere.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, TypeVar

from google.api_core import exceptions as gexc
from google.auth import exceptions as auth_exc
from google.cloud.spanner_v1.types import Type

from aiospanner.backends import _common
from aiospanner.backends._common import translating
from aiospanner.backends.base import (
    DEFAULT_TRANSACTION_TIMEOUT,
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
                try:
                    result = _common.close_transport(database)
                    if inspect.isawaitable(result):
                        await result
                finally:  # one channel failing to close must not keep the other open
                    result = _common.close_admin_transport(database)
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
        values, types = prepare_params(params, param_types, self.config.dialect)
        kwargs = options.snapshot_kwargs() if options else {}
        with translating():
            async with self.database.snapshot(**kwargs) as snapshot:
                with _common.decoding_results():
                    streamed = await snapshot.execute_sql(
                        sql,
                        params=values,
                        param_types=types,
                        request_options=_common.read_request_options(options),
                        **_common.call_kwargs(options),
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
        values, types = prepare_params(params, param_types, self.config.dialect)
        kwargs = options.snapshot_kwargs() if options else {}
        with translating():
            async with self.database.snapshot(**kwargs) as snapshot:
                with _common.decoding_results():
                    streamed = await snapshot.execute_sql(
                        sql,
                        params=values,
                        param_types=types,
                        request_options=_common.read_request_options(options),
                        **_common.call_kwargs(options),
                    )
                    rows = aiter(streamed)
                normalize: Callable[[Sequence[Any]], tuple[Any, ...]] | None = None
                while True:
                    with _common.decoding_results():
                        try:
                            row = await anext(rows)
                        except StopAsyncIteration:
                            break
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
        kwargs = _common.multi_use_snapshot_kwargs(options)
        checkout = self.database.snapshot(**kwargs)
        with translating():
            snapshot = await checkout.__aenter__()
        # The block runs outside translating(): its statements translate their own
        # errors, and an exception raised by the caller propagates untouched.
        try:
            yield _NativeReadOnly(snapshot, options, self.config.dialect)
        except BaseException as exc:
            with translating():
                await checkout.__aexit__(type(exc), exc, exc.__traceback__)
            raise
        with translating():
            await checkout.__aexit__(None, None, None)

    async def begin(
        self,
        options: TransactionOptions | None = None,
        *,
        retry_of: bytes | None = None,
    ) -> ReadWriteTransaction:
        """Start an interactive read-write transaction on a client-managed session."""
        from google.cloud.spanner_v1._async.database_sessions_manager import TransactionType

        manager = self.database.sessions_manager
        with translating():
            session = await manager.get_session(TransactionType.READ_WRITE)
        txn = session.transaction()
        _common.configure_transaction(txn, options)
        _common.mark_retry(session, txn, retry_of)
        return _NativeReadWrite(
            txn,
            options,
            release=lambda: manager.put_session(session),
            dialect=self.config.dialect,
        )

    async def run_in_transaction(
        self,
        fn: TransactionFn[T],
        options: TransactionOptions | None = None,
        *,
        timeout: float | None = None,
    ) -> T:
        """Run ``fn`` with the client's retry loop, which keeps lock priority across retries."""
        kwargs = _common.run_in_transaction_kwargs(options)
        kwargs["timeout_secs"] = timeout if timeout is not None else DEFAULT_TRANSACTION_TIMEOUT

        returned = False
        raised: BaseException | None = None

        async def unit_of_work(txn: Any) -> T:
            nonlocal returned, raised
            returned, raised = False, None
            try:
                value = await fn(
                    _NativeReadWrite(
                        txn,
                        options,
                        release=None,
                        managed=True,
                        dialect=self.config.dialect,
                    )
                )
            except gexc.Aborted:
                raise  # the client's retry loop handles it
            except BaseException as exc:
                raised = exc
                raise
            returned = True
            return value

        try:
            result: T = await self.database.run_in_transaction(unit_of_work, **kwargs)
        except BaseException as exc:
            if exc is raised:
                raise  # raised by fn: propagate it untouched, as the threaded backend does
            if isinstance(exc, ValueError) and returned:
                # fn returned, so the error comes from the commit the client runs:
                # it reports state errors, such as a transaction whose only
                # statement failed and never began, with ValueError.
                raise InterfaceError(f"cannot commit: {exc}") from exc
            with translating():
                raise  # a client error: begin, commit or the last abort
            raise  # not a client error: translating() let it through
        return result

    async def commit_mutations(
        self, mutations: Sequence[Mutation], options: TransactionOptions | None = None
    ) -> CommitResult:
        """Apply mutations atomically in one commit.

        Mutations with an insert commit in a begun transaction, which Spanner
        applies once even when the client resends the commit; the others go
        out as a blind write, which applies the same rows when it is resent.
        """
        if any(mutation.kind == "insert" for mutation in mutations):
            return await _common.commit_in_transaction(self, mutations, options)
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
        try:
            with translating():
                async with self.database.mutation_groups() as mutation_groups:
                    for group in groups:
                        _common.apply_mutations(mutation_groups.group(), group)
                    responses = await mutation_groups.batch_write(
                        **_common.batch_write_kwargs(options)
                    )
                    if hasattr(responses, "__aiter__"):
                        async for response in responses:
                            results.append(_common.batch_write_result(response))
                    else:
                        results.extend(
                            _common.batch_write_result(response) for response in responses
                        )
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
        with translating():
            count = await self.database.execute_partitioned_dml(
                sql, params=values, param_types=types
            )
        return int(count)

    async def update_ddl(self, statements: Sequence[str], *, timeout: float | None = None) -> None:
        """Apply schema statements and wait for the long-running operation."""
        if not statements:
            return
        with translating():
            operation = await self.database.update_ddl(list(statements))
            try:
                await operation.result(timeout=timeout)
            except TimeoutError as exc:
                raise _common.ddl_timed_out(timeout) from exc


class _NativeReadOnly(ReadOnlyTransaction):
    def __init__(
        self, snapshot: Any, options: ReadOptions | None, dialect: str = "googlesql"
    ) -> None:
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
        with translating(), _common.decoding_results():
            streamed = await self._snapshot.execute_sql(
                sql,
                params=values,
                param_types=types,
                request_options=_common.read_request_options(self._options, request_tag),
                **_common.call_kwargs(self._options),
            )
            rows = [row async for row in streamed]
        return _common.result_set(streamed.fields, rows)


class _NativeReadWrite(_common.BaseReadWrite):
    """Wraps a client ``Transaction``.

    In managed mode the client's ``run_in_transaction`` owns commit and
    rollback, and ``Aborted`` must reach its retry loop untranslated.
    """

    _rollback_errors = (
        gexc.GoogleAPICallError,
        gexc.RetryError,
        auth_exc.GoogleAuthError,
        ValueError,
    )

    def __init__(
        self,
        txn: Any,
        options: TransactionOptions | None,
        *,
        release: Any,
        managed: bool = False,
        dialect: str = "googlesql",
    ) -> None:
        super().__init__(txn, options, release, dialect)
        self._managed = managed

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
        with translating(keep_aborted=self._managed), _common.decoding_results():
            streamed = await self._txn.execute_sql(
                sql,
                params=values,
                param_types=types,
                request_options=self._statement_options(request_tag),
                **self._call_kwargs(),
            )
            rows = [row async for row in streamed]
        result = _common.result_set(streamed.fields, rows)
        return self._record_result(result, getattr(streamed, "stats", None))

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
        with translating(keep_aborted=self._managed):
            count = await self._txn.execute_update(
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
        with translating(keep_aborted=self._managed):
            status, counts = await self._txn.batch_update(
                prepared, request_options=self._statement_options(), **self._call_kwargs()
            )
        return self._record_batch(status, counts, keep_aborted=self._managed)

    async def commit(self) -> CommitResult:
        if self._managed:
            raise InterfaceError("run_in_transaction commits the transaction itself")
        return await super().commit()

    async def rollback(self) -> None:
        if self._managed:
            raise InterfaceError("run_in_transaction rolls the transaction back itself")
        await super().rollback()

    async def _client_commit(self, kwargs: dict[str, Any]) -> Any:
        with translating():
            return await self._txn.commit(**kwargs)

    async def _client_rollback(self) -> None:
        await self._txn.rollback()
