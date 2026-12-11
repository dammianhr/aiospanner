"""Async DB-API connection and cursor on top of a backend.

The interface mirrors PEP 249 with coroutine methods, the shape SQLAlchemy's
``AsyncAdapt_dbapi_connection`` expects. Statements are routed by kind:

- Queries run in a single-use read-only transaction in autocommit mode, in a
  multi-use snapshot when the connection is read-only, and in the read-write
  transaction otherwise.
- DML runs in the read-write transaction. In autocommit mode each statement
  runs in its own transaction, retried on abort, or as partitioned DML when
  ``autocommit_dml_mode`` is ``"partitioned_non_atomic"``.
- DDL is buffered and applied with one ``update_ddl`` call at commit or before
  the next non-DDL statement. Spanner cannot apply DDL and DML atomically, so
  DDL after DML in the same transaction raises :class:`ProgrammingError`.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from types import TracebackType
from typing import Any, Literal, Self, TypeVar

from google.cloud.spanner_v1.types import Type

from aiospanner.backends.base import (
    Backend,
    Priority,
    ReadOnlyTransaction,
    ReadOptions,
    ReadWriteTransaction,
    ResultSet,
    Statement,
    TransactionOptions,
)
from aiospanner.dbapi._statements import StatementKind, classify, split_statements
from aiospanner.errors import Error, InterfaceError, ProgrammingError, TransactionAbortedError

__all__ = ["AsyncConnection", "AsyncCursor"]

T = TypeVar("T")

AutocommitDmlMode = Literal["transactional", "partitioned_non_atomic"]
IsolationLevel = Literal["serializable", "repeatable_read"]

_BATCH_DML_CHUNK = 500
_MAX_RETRY_DELAY = 1.0  # seconds; caps the wait of the retry after DDL


async def _wait_for(exc: TransactionAbortedError) -> None:
    """Wait the delay Spanner asked for before a retry, capped at one second."""
    if exc.retry_delay:
        await asyncio.sleep(min(exc.retry_delay, _MAX_RETRY_DELAY))


def _named_parameters(
    parameters: Mapping[str, Any] | Sequence[Any] | None, dialect: str
) -> dict[str, Any]:
    """Return the parameters of a statement by name.

    A PostgreSQL-dialect statement refers to its parameters as ``$1``, ``$2``...,
    which Spanner receives under the names ``p1``, ``p2``...: a sequence is
    numbered that way.

    Raises:
        ProgrammingError: For a sequence on a GoogleSQL database, or for
            anything else that is not a mapping or a sequence.
    """
    if parameters is None:
        return {}
    if isinstance(parameters, Mapping):
        return dict(parameters)
    if dialect == "postgresql":
        if isinstance(parameters, Sequence) and not isinstance(parameters, str | bytes | bytearray):
            return {f"p{position}": value for position, value in enumerate(parameters, 1)}
        raise ProgrammingError(
            "pass the parameters of a PostgreSQL-dialect statement as a sequence, "
            "or as a mapping with the keys p1, p2..."
        )
    raise ProgrammingError("aiospanner uses named parameters: pass a mapping")


class AsyncConnection:
    """An async DB-API connection to one Spanner database.

    Args:
        backend: An open backend.
        release: Coroutine function called once on :meth:`close` to release the
            backend, or ``None`` when the caller owns it.
        forget: Plain function called instead of ``release`` by :meth:`terminate`,
            which cannot await.
    """

    def __init__(self, backend: Backend, *, release: Any = None, forget: Any = None) -> None:
        self._backend = backend
        self._release = release
        self._forget = forget
        self._autocommit = False
        self._read_only = False
        self._staleness: ReadOptions | None = None
        self.request_priority: Priority | None = None
        """Priority of the requests and commits of later transactions."""
        self.transaction_tag: str | None = None
        """Tag applied to the next read-write transaction."""
        self.isolation_level: IsolationLevel | None = None
        """Isolation of the next read-write transaction (``None`` is Spanner's default)."""
        self.autocommit_dml_mode: AutocommitDmlMode = "transactional"
        """How autocommit DML runs: one transaction each, or partitioned DML."""
        self.retry_of: bytes | None = None
        """Id of an aborted transaction that the next read-write transaction retries.

        Set it to :attr:`~aiospanner.TransactionAbortedError.transaction_id`
        before running the unit of work again, so Spanner raises the lock
        priority of the retry. Set it after rolling back the aborted
        transaction: it is used by the next read-write transaction, and
        cleared when the next commit or rollback ends the unit of work.
        """
        self.replay_commit = True
        """Whether ``commit()`` runs the first transaction after DDL again when Spanner aborts it.

        Only the DML of a transaction that opened after DDL and ran nothing else is run again,
        once, and only if every statement affects the same number of rows. A retry loop that
        counts attempts, such as ``run_transaction``, turns it off.
        """
        self._txn: ReadWriteTransaction | None = None
        self._snapshot_cm: AbstractAsyncContextManager[ReadOnlyTransaction] | None = None
        self._snapshot: ReadOnlyTransaction | None = None
        self._ddl: list[str] = []
        self._aborted: TransactionAbortedError | None = None
        # Set when DDL was applied and no statement ran since: Cloud Spanner can
        # abort the first transaction after a schema change.
        self._after_ddl = False
        # The DML of a transaction that opened right after DDL and has run nothing
        # else, each with the row count it reported, kept to run again if Cloud
        # Spanner aborts its commit. ``None`` once a statement that returns rows
        # ran, or when the transaction did not open after DDL.
        self._replay: list[tuple[Callable[[ReadWriteTransaction], Awaitable[Any]], Any]] | None = (
            None
        )
        self._closed = False

    @property
    def backend(self) -> Backend:
        """The backend this connection runs on."""
        return self._backend

    @property
    def dialect(self) -> str:
        """The SQL dialect of the database: ``"googlesql"`` or ``"postgresql"``."""
        config = getattr(self._backend, "config", None)
        return str(getattr(config, "dialect", "googlesql"))

    @property
    def in_transaction(self) -> bool:
        """Whether a transaction, snapshot or DDL batch is pending."""
        return self._txn is not None or self._snapshot is not None or bool(self._ddl)

    @property
    def autocommit(self) -> bool:
        """Whether every statement commits on its own."""
        return self._autocommit

    @autocommit.setter
    def autocommit(self, value: bool) -> None:
        if value != self._autocommit and self.in_transaction:
            raise ProgrammingError("cannot change autocommit while a transaction is pending")
        self._autocommit = value

    @property
    def read_only(self) -> bool:
        """Whether transactions are read-only snapshots."""
        return self._read_only

    @read_only.setter
    def read_only(self, value: bool) -> None:
        if value != self._read_only and self.in_transaction:
            raise ProgrammingError("cannot change read_only while a transaction is pending")
        self._read_only = value

    @property
    def staleness(self) -> ReadOptions | None:
        """Staleness of read-only reads; ``None`` reads strongly."""
        return self._staleness

    @staleness.setter
    def staleness(self, value: ReadOptions | Mapping[str, Any] | None) -> None:
        if value is not None and not isinstance(value, ReadOptions):
            value = ReadOptions(**dict(value))
        if value != self._staleness and self._snapshot is not None:
            raise ProgrammingError("cannot change staleness while a snapshot is open")
        self._staleness = value

    def cursor(self) -> AsyncCursor:
        """Return a new cursor."""
        self._check_open()
        return AsyncCursor(self)

    def _check_open(self) -> None:
        if self._closed:
            raise InterfaceError("the connection is closed")

    def _transaction_options(self) -> TransactionOptions:
        return TransactionOptions(
            transaction_tag=self.transaction_tag,
            priority=self.request_priority,
            isolation_level=self.isolation_level,
        )

    def _read_options(self, request_tag: str | None) -> ReadOptions | None:
        base = self._staleness
        if base is None and request_tag is None and self.request_priority is None:
            return None
        return ReadOptions(
            exact_staleness=base.exact_staleness if base else None,
            max_staleness=base.max_staleness if base else None,
            read_timestamp=base.read_timestamp if base else None,
            min_read_timestamp=base.min_read_timestamp if base else None,
            request_tag=request_tag,
            priority=self.request_priority,
            timeout=base.timeout if base else None,
        )

    async def _read_write(self) -> ReadWriteTransaction:
        if self._aborted is not None:
            raise self._aborted
        if self._txn is None:
            retry_of, self.retry_of = self.retry_of, None
            self._txn = await self._backend.begin(self._transaction_options(), retry_of=retry_of)
        return self._txn

    async def _read_only_snapshot(self) -> ReadOnlyTransaction:
        if self._snapshot is None:
            cm = self._backend.read_only_transaction(self._read_options(None))
            self._snapshot = await cm.__aenter__()
            self._snapshot_cm = cm
        return self._snapshot

    async def _guard(self, operation: Awaitable[T]) -> T:
        try:
            return await operation
        except TransactionAbortedError as exc:
            if self._txn is not None:
                exc.transaction_id = self._txn.transaction_id
            self._aborted = exc
            raise

    async def _run_read_write(
        self,
        statement: Callable[[ReadWriteTransaction], Awaitable[T]],
        *,
        replayable: bool = False,
    ) -> T:
        """Run a statement in the read-write transaction.

        Cloud Spanner can abort the first transaction after a schema change
        ("Database schema probably changed during transaction, retry may
        succeed"). When the first read-write statement after this connection
        applied DDL opened its transaction, nothing was read or written in it
        yet, so an abort is retried once in a new transaction, after the delay
        Spanner asked for. Any other abort reaches the caller.

        Spanner can also abort the commit of that transaction. A transaction
        that opened after DDL and has run only DML without ``THEN RETURN``
        (``replayable``) keeps its statements with the row counts they reported,
        so :meth:`commit` can run them again once in a new transaction.
        """
        after_ddl, self._after_ddl = self._after_ddl, False
        opens = self._txn is None
        if opens:
            self._replay = [] if after_ddl else None
        inherited = self.retry_of
        txn = await self._read_write()
        try:
            result = await self._guard(statement(txn))
        except TransactionAbortedError as exc:
            if not (after_ddl and opens):
                raise
            self._aborted = None
            aborted, self._txn = self._txn, None
            if aborted is not None:
                # The transaction is gone; the retry does not depend on it.
                with contextlib.suppress(Error):
                    await aborted.rollback()
            # A statement that began its transaction inline and aborted leaves
            # no id; keep the one the caller asked this unit to retry.
            self.retry_of = exc.transaction_id or inherited
            await _wait_for(exc)
            txn = await self._read_write()
            result = await self._guard(statement(txn))
        if self._replay is not None:
            if replayable:
                self._replay.append((statement, result))
            else:
                self._replay = None
        return result

    async def flush_ddl(self) -> None:
        """Apply buffered DDL now.

        Raises:
            ProgrammingError: If the open read-write transaction already wrote.
        """
        if not self._ddl:
            return
        if self._txn is not None:
            if self._txn.has_writes:
                self._ddl.clear()
                raise ProgrammingError(
                    "Spanner cannot apply DDL and DML in one transaction; "
                    "commit the DML before running DDL"
                )
            txn, self._txn = self._txn, None
            await txn.rollback()
        statements, self._ddl = self._ddl, []
        await self._backend.update_ddl(statements)
        self._after_ddl = True

    async def commit(self) -> None:
        """Apply buffered DDL and commit the read-write transaction.

        Raises:
            ProgrammingError: If buffered DDL follows DML in the same transaction.
                The DML is rolled back.
            TransactionAbortedError: If Spanner aborted the transaction. Roll
                back and retry the whole unit of work.
        """
        self._check_open()
        try:
            if self._aborted is not None:
                raise self._aborted
            await self.flush_ddl()
            if self._txn is not None:
                txn, self._txn = self._txn, None
                replay, self._replay = self._replay, None
                try:
                    await txn.commit()
                except TransactionAbortedError as exc:
                    exc.transaction_id = txn.transaction_id
                    if not replay or not self.replay_commit:
                        raise
                    await self._replay_commit(txn, replay, exc)
        finally:
            await self._end()

    async def _replay_commit(
        self,
        aborted: ReadWriteTransaction,
        statements: list[tuple[Callable[[ReadWriteTransaction], Awaitable[Any]], Any]],
        exc: TransactionAbortedError,
    ) -> None:
        """Run the DML of a transaction again after Spanner aborted its commit.

        Only a transaction that opened after DDL and ran DML without
        ``THEN RETURN`` comes here. The statements run once, in a new
        transaction, after the delay Spanner asked for. The caller saw the row
        count of each one, so a statement that affects another number of rows
        now does not commit: the transaction is rolled back and the original
        abort reaches the caller, who runs the unit of work again. A second
        abort of the commit reaches the caller as well.
        """
        with contextlib.suppress(Error):
            await aborted.rollback()  # the transaction is gone; the retry does not depend on it
        self.retry_of = exc.transaction_id
        await _wait_for(exc)
        txn = await self._read_write()
        changed = False
        try:
            for statement, seen in statements:
                if await self._guard(statement(txn)) != seen:
                    changed = True
                    break
            if not changed:
                self._txn = None
                await txn.commit()
        except TransactionAbortedError as again:
            again.transaction_id = txn.transaction_id
            raise
        if changed:
            raise exc  # the open transaction is rolled back when the unit of work ends

    async def rollback(self) -> None:
        """Discard buffered DDL and roll the transaction back."""
        if self._closed:
            return
        self._ddl.clear()
        await self._end()

    async def _end(self) -> None:
        self._aborted = None
        self._replay = None
        self.retry_of = None  # unused by this unit of work: later ones are unrelated
        txn, self._txn = self._txn, None
        cm, self._snapshot_cm = self._snapshot_cm, None
        self._snapshot = None
        try:
            if txn is not None:
                await txn.rollback()
        finally:
            if cm is not None:
                await cm.__aexit__(None, None, None)

    async def close(self) -> None:
        """Roll back and release the backend. Idempotent."""
        if self._closed:
            return
        try:
            await self.rollback()
        finally:
            self._closed = True
            release, self._release = self._release, None
            self._forget = None
            if release is not None:
                await release(self._backend)

    def terminate(self) -> None:
        """Mark the connection closed without awaiting. Idempotent.

        For callers that cannot run a coroutine, such as a connection pool
        discarding a connection outside the event loop. An open transaction is
        not rolled back: Spanner releases its locks when the transaction idles
        out. The reference to a shared backend is dropped; if it was the last
        one, the backend closes in the background.
        """
        if self._closed:
            return
        self._closed = True
        self._txn = None
        self._snapshot = None
        self._snapshot_cm = None
        self._ddl.clear()
        forget, self._forget = self._forget, None
        self._release = None
        if forget is not None:
            forget(self._backend)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()


class AsyncCursor:
    """An async DB-API cursor. Results are fully fetched at ``execute``."""

    arraysize: int = 1

    def __init__(self, connection: AsyncConnection) -> None:
        self._connection = connection
        self._rows: collections.deque[tuple[Any, ...]] = collections.deque()
        self._types: dict[str, Type] = {}
        self.description: list[tuple[Any, ...]] | None = None
        self.rowcount: int = -1
        self.lastrowid: None = None
        self.request_tag: str | None = None
        """Request tag for the next statement, cleared after it runs."""
        self.statement_kind: StatementKind | None = None
        """Kind of the next statement, set by the dialect; cleared after it runs."""
        self.single_use_read: bool = False
        """Run the next query in its own read-only transaction, outside any open one."""

    @property
    def connection(self) -> AsyncConnection:
        """The connection that created this cursor."""
        return self._connection

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def setinputsizes(self, sizes: Mapping[str, Type | None] | None = None) -> None:
        """Declare Spanner types for the parameters of the next statement.

        Args:
            sizes: Parameter types by name. ``None`` values are ignored.
        """
        self._types = {name: t for name, t in (sizes or {}).items() if t is not None}

    async def setoutputsize(self, size: int, column: int | None = None) -> None:
        """Do nothing; required by PEP 249."""

    def _take_statement_state(
        self,
    ) -> tuple[dict[str, Type], str | None, StatementKind | None, bool]:
        state = (self._types, self.request_tag, self.statement_kind, self.single_use_read)
        self._types, self.request_tag, self.statement_kind = {}, None, None
        self.single_use_read = False
        self._rows.clear()
        self.description = None
        self.rowcount = -1
        return state

    def _set_result(self, result: ResultSet) -> None:
        self.description = [
            (c.name, c.type.code if c.type is not None else None, None, None, None, None, None)
            for c in result.columns
        ] or None
        self._rows = collections.deque(result.rows)
        self.rowcount = result.row_count if result.row_count is not None else len(result.rows)

    async def execute(
        self, operation: str, parameters: Mapping[str, Any] | Sequence[Any] | None = None
    ) -> None:
        """Execute a statement.

        Args:
            operation: SQL with ``@name`` parameters, or ``$1``, ``$2``...
                on a PostgreSQL-dialect database.
            parameters: Parameter values by name. On a PostgreSQL-dialect
                database a mapping uses the keys ``p1``, ``p2``..., and a
                sequence is numbered in that way.

        Raises:
            InterfaceError: If the connection is closed.
            ProgrammingError: For positional parameters on a GoogleSQL database,
                DML or DDL on a read-only connection, or DDL after DML in one
                transaction.
            TransactionAbortedError: When Spanner aborts the transaction. The
                first read-write statement after this connection applied DDL is
                retried once first, when it opened its transaction.
        """
        conn = self._connection
        conn._check_open()
        types, request_tag, kind, single_use = self._take_statement_state()
        dialect = conn.dialect
        params = _named_parameters(parameters, dialect) or None
        kind = kind or classify(operation, dialect)
        backend = conn.backend

        if kind is StatementKind.DDL:
            if conn.read_only:
                raise ProgrammingError("a read-only connection cannot run DDL")
            statements = split_statements(operation, dialect)
            if conn.autocommit:
                await conn.flush_ddl()
                await backend.update_ddl(statements)
                conn._after_ddl = True
            else:
                conn._ddl.extend(statements)
            return

        await conn.flush_ddl()

        if kind is StatementKind.QUERY:
            if conn.autocommit or single_use:
                result = await backend.execute_query(
                    operation, params, types, conn._read_options(request_tag)
                )
            elif conn.read_only:
                snapshot = await conn._read_only_snapshot()
                result = await snapshot.execute_sql(
                    operation, params, types, request_tag=request_tag
                )
            else:
                result = await conn._run_read_write(
                    lambda txn: txn.execute_sql(operation, params, types, request_tag=request_tag)
                )
            self._set_result(result)
            return

        if conn.read_only:
            raise ProgrammingError("a read-only transaction cannot run DML")
        returning = kind is StatementKind.DML_RETURNING

        if conn.autocommit:
            conn._after_ddl = False  # autocommit DML retries every abort already
            if not returning and conn.autocommit_dml_mode == "partitioned_non_atomic":
                self.rowcount = await backend.execute_partitioned_dml(operation, params, types)
                return

            async def unit_of_work(txn: ReadWriteTransaction) -> ResultSet:
                if returning:
                    return await txn.execute_sql(operation, params, types, request_tag=request_tag)
                count = await txn.execute_update(operation, params, types, request_tag=request_tag)
                return ResultSet(row_count=count)

            result = await backend.run_in_transaction(unit_of_work, conn._transaction_options())
        elif returning:
            result = await conn._run_read_write(
                lambda txn: txn.execute_sql(operation, params, types, request_tag=request_tag)
            )
        else:
            count = await conn._run_read_write(
                lambda txn: txn.execute_update(operation, params, types, request_tag=request_tag),
                replayable=True,
            )
            result = ResultSet(row_count=count)
        if returning:
            self._set_result(result)
        else:
            self.rowcount = result.row_count if result.row_count is not None else -1

    async def executemany(
        self, operation: str, seq_of_parameters: Sequence[Mapping[str, Any] | Sequence[Any]]
    ) -> None:
        """Execute a statement once per parameter set.

        DML without ``THEN RETURN`` runs as batch DML, in chunks of 500
        statements; anything else runs statement by statement.

        Args:
            operation: SQL with ``@name`` parameters, or ``$1``, ``$2``... on a
                PostgreSQL-dialect database.
            seq_of_parameters: One mapping (or, on a PostgreSQL-dialect
                database, sequence) of parameter values per execution.
        """
        conn = self._connection
        conn._check_open()
        types, request_tag, kind, _ = self._take_statement_state()
        dialect = conn.dialect
        kind = kind or classify(operation, dialect)
        if kind is not StatementKind.DML:
            total = 0
            rows: list[tuple[Any, ...]] = []
            for parameters in seq_of_parameters:
                await self.setinputsizes(types)
                self.statement_kind = kind
                self.request_tag = request_tag
                await self.execute(operation, parameters)
                total += max(self.rowcount, 0)
                rows.extend(self._rows)
            self._rows = collections.deque(rows)
            self.rowcount = total
            return
        if conn.read_only:
            raise ProgrammingError("a read-only transaction cannot run DML")
        await conn.flush_ddl()
        statements = [
            Statement(operation, _named_parameters(p, dialect), types) for p in seq_of_parameters
        ]
        if not statements:
            self.rowcount = 0
            return

        async def run_batches(txn: ReadWriteTransaction) -> int:
            total = 0
            for start in range(0, len(statements), _BATCH_DML_CHUNK):
                counts = await txn.batch_update(statements[start : start + _BATCH_DML_CHUNK])
                total += sum(counts)
            return total

        if conn.autocommit:
            conn._after_ddl = False
            self.rowcount = await conn.backend.run_in_transaction(
                run_batches, conn._transaction_options()
            )
        else:
            self.rowcount = await conn._run_read_write(run_batches, replayable=True)

    async def fetchone(self) -> tuple[Any, ...] | None:
        """Return the next row, or ``None`` when there are no more."""
        return self._rows.popleft() if self._rows else None

    async def fetchmany(self, size: int | None = None) -> list[tuple[Any, ...]]:
        """Return up to ``size`` rows (``arraysize`` by default)."""
        count = min(size or self.arraysize, len(self._rows))
        return [self._rows.popleft() for _ in range(count)]

    async def fetchall(self) -> list[tuple[Any, ...]]:
        """Return every remaining row."""
        rows = list(self._rows)
        self._rows.clear()
        return rows

    async def nextset(self) -> None:
        """Spanner returns one result set per statement; always ``None``."""
        return

    async def close(self) -> None:
        """Discard pending rows."""
        self._rows.clear()
