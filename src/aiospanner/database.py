"""The data API: queries, transactions, mutations, partitioned DML and DDL.

:class:`Database` is the entry point for work that does not need an ORM, and
for the bulk operations that SQL is a poor fit for: blind writes with
mutations, ``BatchWrite``, partitioned DML and schema changes.

Example:
    ```python
    from aiospanner import Database

    async with Database.from_path("projects/p/instances/i/databases/d") as db:
        await db.insert_or_update("singers", ["id", "name"], [(1, "Ada"), (2, "Grace")])
        rows = await db.execute("SELECT id, name FROM singers WHERE id > @min", {"min": 0})
        print(rows.mappings())
    ```
"""

from __future__ import annotations

import asyncio
import datetime as dt
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self, TypeVar

from google.cloud.spanner_v1.types import Type

from aiospanner.backends import create_backend
from aiospanner.backends.base import (
    Backend,
    BatchWriteResult,
    CommitResult,
    Mutation,
    MutationKind,
    ReadOnlyTransaction,
    ReadOptions,
    ReadWriteTransaction,
    ResultSet,
    TransactionFn,
    TransactionOptions,
)
from aiospanner.config import DatabaseConfig, DatabasePath
from aiospanner.errors import DatabaseError, Error, TransactionAbortedError
from aiospanner.limits import BatchLimits, plan_batches

__all__ = ["Database", "WriteResult"]

T = TypeVar("T")


@dataclass(slots=True)
class WriteResult:
    """The outcome of a batched mutation write.

    Attributes:
        rows: Rows written or deleted.
        commits: Commits used. Each commit is atomic; the write as a whole is
            atomic only when ``commits == 1``.
        commit_timestamps: Commit timestamp of each commit, in order.
    """

    rows: int = 0
    commits: int = 0
    commit_timestamps: list[dt.datetime | None] = field(default_factory=list)


class Database:
    """Async access to one Spanner database.

    Create it with :meth:`from_path` (or wrap an existing backend), then use it
    as an async context manager or call :meth:`open` and :meth:`close`.

    Args:
        backend: The backend to use. The :class:`Database` owns it unless
            ``owns_backend`` is false.
        owns_backend: Whether :meth:`close` also closes the backend. Set it to
            false when the backend is shared, for example with a SQLAlchemy engine.
    """

    def __init__(self, backend: Backend, *, owns_backend: bool = True) -> None:
        self._backend = backend
        self._owns_backend = owns_backend

    @classmethod
    def from_path(
        cls,
        path: str | DatabasePath,
        *,
        backend: str = "native",
        **options: Any,
    ) -> Database:
        """Build an unopened database for a resource name.

        Args:
            path: ``projects/<p>/instances/<i>/databases/<d>``.
            backend: ``"native"`` (default) or ``"threaded"``.
            **options: Other :class:`~aiospanner.config.DatabaseConfig` fields,
                such as ``emulator_host``, ``credentials`` or ``database_role``.

        Returns:
            The database. Open it before use.

        Raises:
            aiospanner.errors.ConfigurationError: If the path or the value of an
                option is invalid.
            TypeError: If ``options`` names a field that ``DatabaseConfig`` does not have.
        """
        config = DatabaseConfig.from_path(path, backend=backend, **options)
        return cls(create_backend(config))

    @property
    def backend(self) -> Backend:
        """The backend, for sharing with the SQLAlchemy dialect."""
        return self._backend

    @property
    def path(self) -> DatabasePath:
        """The database resource name."""
        return self._backend.config.path

    async def open(self) -> Self:
        """Open the backend. Idempotent.

        Returns:
            This database, for chaining.

        Raises:
            aiospanner.errors.OperationalError: If ``google.auth`` raises while the
                client is created, such as when no credentials are found (no
                Application Default Credentials and no ``credentials`` in the
                configuration); the ``google.auth`` exception is kept as
                ``__cause__``.
            aiospanner.errors.ConfigurationError: If ``SPANNER_EMULATOR_HOST``
                contradicts the configured emulator host.
        """
        await self._backend.open()
        return self

    async def close(self) -> None:
        """Close the backend if this database owns it. Idempotent."""
        if self._owns_backend:
            await self._backend.close()

    async def __aenter__(self) -> Self:
        return await self.open()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def ping(self) -> None:
        """Run ``SELECT 1`` to check connectivity.

        Raises:
            aiospanner.errors.OperationalError: If Spanner is unreachable, or if
                the call raises a ``google.auth`` exception directly.
            aiospanner.errors.ProgrammingError: If the caller is denied access
                (missing IAM permission or database role) or the database does
                not exist.
        """
        await self._backend.execute_query("SELECT 1")

    # ------------------------------------------------------------------ reads
    async def execute(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        param_types: Mapping[str, Type] | None = None,
        options: ReadOptions | None = None,
    ) -> ResultSet:
        """Run a query in a single-use read-only transaction.

        Args:
            sql: The query, with ``@name`` parameters (``$1`` on a PostgreSQL-dialect
                database, with the values under ``p1``).
            params: Parameter values by name.
            param_types: Explicit parameter types; others are inferred from the values.
            options: Staleness, tag and priority.

        Returns:
            The materialized result.
        """
        return await self._backend.execute_query(sql, params, param_types, options)

    def stream(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        param_types: Mapping[str, Type] | None = None,
        options: ReadOptions | None = None,
    ) -> AsyncIterator[tuple[Any, ...]]:
        """Stream the rows of a query without materializing the result.

        Args:
            sql: The query, with ``@name`` parameters (``$1`` on a PostgreSQL-dialect
                database, with the values under ``p1``).
            params: Parameter values by name.
            param_types: Explicit parameter types.
            options: Staleness, tag and priority.

        Returns:
            An async iterator of row tuples. It holds a read-only snapshot open
            until it is exhausted or closed. To stop before the end, wrap it in
            ``contextlib.aclosing()`` or call ``aclose()``: abandoning it leaves
            the snapshot to the garbage collector.
        """
        return self._backend.stream_query(sql, params, param_types, options)

    def snapshot(
        self, options: ReadOptions | None = None
    ) -> AbstractAsyncContextManager[ReadOnlyTransaction]:
        """Open a multi-use read-only snapshot: every query sees the same timestamp.

        Args:
            options: Exact staleness or read timestamp; bounded staleness is not
                allowed for multi-use snapshots.

        Returns:
            An async context manager yielding the snapshot.
        """
        return self._backend.read_only_transaction(options)

    # ------------------------------------------------------------- read-write
    async def run_in_transaction(
        self,
        fn: TransactionFn[T],
        *,
        options: TransactionOptions | None = None,
        timeout: float | None = None,
    ) -> T:
        """Run ``fn`` in a read-write transaction, retrying it when Spanner aborts.

        ``fn`` can run more than once, so it must not have side effects outside
        the transaction.

        Args:
            fn: Coroutine function receiving the transaction. It must not commit.
            options: Tag, priority, isolation and commit options.
            timeout: Seconds before the last abort is raised. Defaults to 120.

        Returns:
            What ``fn`` returned in the attempt that committed.
        """
        return await self._backend.run_in_transaction(fn, options, timeout=timeout)

    def transaction(
        self,
        options: TransactionOptions | None = None,
        *,
        retry_of: bytes | None = None,
    ) -> AbstractAsyncContextManager[ReadWriteTransaction]:
        """Open a read-write transaction that commits on exit and rolls back on error.

        Unlike :meth:`run_in_transaction`, an abort is not retried: it is raised
        as :class:`~aiospanner.errors.TransactionAbortedError`.

        Args:
            options: Tag, priority, isolation and commit options.
            retry_of: The ``transaction_id`` of the
                :class:`~aiospanner.errors.TransactionAbortedError` this
                transaction retries, so Spanner raises its lock priority.

        Returns:
            An async context manager yielding the transaction.
        """
        return self._transaction(options, retry_of)

    @asynccontextmanager
    async def _transaction(
        self, options: TransactionOptions | None, retry_of: bytes | None
    ) -> AsyncIterator[ReadWriteTransaction]:
        txn = await self._backend.begin(options, retry_of=retry_of)
        try:
            try:
                yield txn
                await txn.commit()
            except TransactionAbortedError as exc:
                exc.transaction_id = txn.transaction_id
                raise
        except BaseException:
            await txn.rollback()
            raise

    # -------------------------------------------------------------- mutations
    async def apply(
        self, mutations: Sequence[Mutation], *, options: TransactionOptions | None = None
    ) -> CommitResult:
        """Apply mutations atomically in one commit.

        Args:
            mutations: The mutations; together they must fit in one commit.
            options: Tag, priority and commit options.

        Returns:
            The commit result.
        """
        return await self._backend.commit_mutations(mutations, options)

    async def insert(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        **kwargs: Any,
    ) -> WriteResult:
        """Insert rows with mutations; see :meth:`write` for the options."""
        return await self.write("insert", table, columns, rows, **kwargs)

    async def update(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        **kwargs: Any,
    ) -> WriteResult:
        """Update existing rows with mutations; see :meth:`write` for the options."""
        return await self.write("update", table, columns, rows, **kwargs)

    async def insert_or_update(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        **kwargs: Any,
    ) -> WriteResult:
        """Upsert rows with mutations; see :meth:`write` for the options."""
        return await self.write("insert_or_update", table, columns, rows, **kwargs)

    async def replace(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        **kwargs: Any,
    ) -> WriteResult:
        """Replace rows with mutations; see :meth:`write` for the options."""
        return await self.write("replace", table, columns, rows, **kwargs)

    async def write(
        self,
        kind: MutationKind,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        *,
        atomic: bool = False,
        limits: BatchLimits | None = None,
        concurrency: int = 1,
        options: TransactionOptions | None = None,
        column_types: Mapping[str, Type] | None = None,
    ) -> WriteResult:
        """Write rows with mutations, split into commits that fit Spanner's limits.

        Args:
            kind: ``insert``, ``update``, ``insert_or_update`` or ``replace``.
            table: Table name.
            columns: Column names, in the order of each row's values.
            rows: Row values.
            atomic: Require a single commit. Raises instead of splitting when
                the rows do not fit.
            limits: Batch limits; declare ``index_mutations_per_row`` when the
                table has secondary indexes.
            concurrency: Commits in flight at once.
            options: Tag, priority and commit options for every commit.
            column_types: Spanner types of some or all columns, by name, as in
                :class:`~aiospanner.Mutation`. Declare them for ``FLOAT64``
                columns written from ``int`` values and ``NUMERIC`` columns
                written from ``float`` values.

        Returns:
            Rows written, commits used and their timestamps.

        Raises:
            ValueError: If ``kind`` is ``"delete"`` (use :meth:`delete`), ``concurrency``
                is below 1, a single row exceeds ``limits``, or ``atomic`` is true and
                the rows need more than one commit.
            aiospanner.errors.Error: If a commit fails. No further commit starts
                and the commits in flight finish. When the write was split into
                several commits, the error has a note with the counts and its
                ``partial_result`` is the :class:`WriteResult` of the commits
                that were applied. Exceptions of other types only get the note.
                With ``concurrency`` above 1 the applied commits are not
                necessarily the first ones, so resume from the count only when
                ``concurrency`` is 1. If several commits fail, the error of the
                earliest batch is raised.
            asyncio.CancelledError: If the calling task is cancelled. The
                commits in flight are cancelled too, their outcome is unknown,
                and nothing is reported.
        """
        if kind == "delete":
            raise ValueError("use delete() to delete rows")
        if not rows:
            return WriteResult()
        batches = list(plan_batches(rows, len(columns), limits))
        if atomic and len(batches) > 1:
            raise ValueError(
                f"{len(rows)} rows need {len(batches)} commits; atomic=True allows only one"
            )
        mutations = [
            Mutation(kind, table, tuple(columns), batch, column_types=column_types)
            for batch in batches
        ]
        return await self._commit_each(mutations, [len(b) for b in batches], concurrency, options)

    async def delete(
        self,
        table: str,
        keys: Sequence[Sequence[Any]],
        *,
        limits: BatchLimits | None = None,
        concurrency: int = 1,
        options: TransactionOptions | None = None,
    ) -> WriteResult:
        """Delete rows by primary key with mutations.

        Args:
            table: Table name.
            keys: Primary keys, each a sequence of key column values.
            limits: Batch limits.
            concurrency: Commits in flight at once.
            options: Tag, priority and commit options for every commit.

        Returns:
            Keys deleted, commits used and their timestamps.

        Raises:
            ValueError: If ``concurrency`` is below 1 or a single key exceeds ``limits``.
            aiospanner.errors.Error: If a commit fails; see :meth:`write`.
        """
        if not keys:
            return WriteResult()
        batches = list(plan_batches(keys, 1, limits))
        mutations = [Mutation.delete(table, batch) for batch in batches]
        return await self._commit_each(mutations, [len(b) for b in batches], concurrency, options)

    async def delete_all(self, table: str, *, options: TransactionOptions | None = None) -> None:
        """Delete every row of a table in one commit.

        For large tables, prefer ``execute_partitioned_dml("DELETE FROM t WHERE TRUE")``,
        which is not bound by the mutation limit.

        Args:
            table: Table name.
            options: Tag, priority and commit options.
        """
        await self._backend.commit_mutations([Mutation.delete(table, all_keys=True)], options)

    async def _commit_each(
        self,
        mutations: Sequence[Mutation],
        sizes: Sequence[int],
        concurrency: int,
        options: TransactionOptions | None,
    ) -> WriteResult:
        if concurrency < 1:
            raise ValueError("concurrency must be at least 1")
        semaphore = asyncio.Semaphore(concurrency)
        failed = False

        async def _commit(mutation: Mutation) -> CommitResult | None:
            nonlocal failed
            async with semaphore:
                if failed:
                    return None  # a commit already failed: start no more
                try:
                    return await self._backend.commit_mutations([mutation], options)
                except BaseException:
                    failed = True
                    raise

        # Commits in flight are not cancelled when one fails: a cancelled commit
        # may or may not have been applied, and the caller needs to know which were.
        outcomes = await asyncio.gather(*(_commit(m) for m in mutations), return_exceptions=True)
        applied = WriteResult()
        for size, outcome in zip(sizes, outcomes, strict=True):
            if outcome is None or isinstance(outcome, BaseException):
                continue  # not started, or failed
            applied.rows += size
            applied.commits += 1
            applied.commit_timestamps.append(outcome.commit_timestamp)
        error = next((o for o in outcomes if isinstance(o, BaseException)), None)
        if error is None:
            return applied
        if len(mutations) > 1:
            error.add_note(
                f"{applied.commits} of {len(mutations)} commits ({applied.rows} rows) "
                "were applied before this error"
            )
            if isinstance(error, Error):
                error.partial_result = applied
        raise error

    async def batch_write(
        self,
        groups: Sequence[Sequence[Mutation]],
        *,
        options: TransactionOptions | None = None,
        raise_on_error: bool = True,
    ) -> list[BatchWriteResult]:
        """Apply independent mutation groups with ``BatchWrite``.

        Each group is atomic on its own, but groups can commit in any order and
        some may fail while others succeed. Use it for high-throughput loads of
        unrelated rows.

        ``BatchWrite`` has no replay protection: Spanner can apply a group more
        than once. Write groups that are safe to repeat, with ``insert_or_update``
        or ``replace`` rather than ``insert``, which fails on the second
        application. See https://cloud.google.com/spanner/docs/batch-write#limitations.

        Args:
            groups: Mutation groups.
            options: Priority and change-stream options.
            raise_on_error: Raise when any group failed.

        Returns:
            One result per response; each covers one or more groups.

        Raises:
            DatabaseError: If ``raise_on_error`` and a group failed. The message
                lists the failed group indexes.
            Error: If the response stream breaks. Its ``partial_batch_results``
                holds the responses received before the failure, which say what
                was committed, or ``None`` if none had arrived.
        """
        results = await self._backend.batch_write(groups, options)
        failed = [r for r in results if not r.ok]
        if failed and raise_on_error:
            indexes = sorted(i for r in failed for i in r.indexes)
            raise DatabaseError(f"BatchWrite failed for groups {indexes}: {failed[0].message}")
        return results

    # -------------------------------------------------------------- bulk DML
    async def execute_partitioned_dml(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        param_types: Mapping[str, Type] | None = None,
    ) -> int:
        """Run partitioned DML: an ``UPDATE`` or ``DELETE`` applied partition by partition.

        It is not atomic and may apply more than once to a row, so the statement
        must be idempotent. It is not bound by the mutation limit.

        Args:
            sql: An ``UPDATE`` or ``DELETE`` statement.
            params: Parameter values by name.
            param_types: Explicit parameter types.

        Returns:
            A lower bound of the rows modified.
        """
        return await self._backend.execute_partitioned_dml(sql, params, param_types)

    async def update_ddl(self, statements: Sequence[str], *, timeout: float | None = None) -> None:
        """Apply schema statements in one operation and wait for it.

        Args:
            statements: DDL statements. Spanner applies them in order; a failure
                leaves the earlier ones applied.
            timeout: Seconds to wait for the operation. ``None`` waits until it
                ends.

        Raises:
            aiospanner.errors.OperationalError: If the wait times out. The
                schema change keeps running on Spanner and may still finish.
        """
        if timeout is None:
            await self._backend.update_ddl(statements)
        else:
            await self._backend.update_ddl(statements, timeout=timeout)
