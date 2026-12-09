"""Helpers shared by the backend implementations."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from abc import abstractmethod
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, TypeVar

from google.api_core import exceptions as gexc
from google.auth import exceptions as auth_exc
from google.cloud.spanner_v1 import KeySet, RequestOptions
from google.cloud.spanner_v1 import TransactionOptions as PbTransactionOptions
from google.cloud.spanner_v1.types import Type

from aiospanner.backends.base import (
    DEFAULT_TRANSACTION_TIMEOUT,
    Backend,
    BatchWriteResult,
    Column,
    CommitResult,
    Mutation,
    Priority,
    ReadOptions,
    ReadWriteTransaction,
    ResultSet,
    Statement,
    TransactionFn,
    TransactionOptions,
)
from aiospanner.config import EMULATOR_HOST_ENV, DatabaseConfig
from aiospanner.errors import (
    ConfigurationError,
    Error,
    InterfaceError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    TransactionAbortedError,
    _backoff_delay,
    translate_error,
)
from aiospanner.params import prepare_params, row_normalizer, to_spanner_value

T = TypeVar("T")

_logger = logging.getLogger("aiospanner")

_PRIORITIES: Mapping[Priority, Any] = {
    "low": RequestOptions.Priority.PRIORITY_LOW,
    "medium": RequestOptions.Priority.PRIORITY_MEDIUM,
    "high": RequestOptions.Priority.PRIORITY_HIGH,
}
_ISOLATION = {
    "serializable": PbTransactionOptions.IsolationLevel.SERIALIZABLE,
    "repeatable_read": PbTransactionOptions.IsolationLevel.REPEATABLE_READ,
}


@contextmanager
def translating(*, keep_aborted: bool = False) -> Iterator[None]:
    """Translate Spanner client and ``google-auth`` errors to the aiospanner hierarchy.

    Args:
        keep_aborted: Let ``google.api_core.exceptions.Aborted`` through untouched,
            so the client's own retry loop in ``run_in_transaction`` sees it.

    Yields:
        Nothing; wraps the block.
    """
    try:
        yield
    except gexc.Aborted as exc:
        if keep_aborted:
            raise
        raise translate_error(exc) from exc
    except (gexc.GoogleAPICallError, gexc.RetryError, auth_exc.GoogleAuthError) as exc:
        raise translate_error(exc) from exc


@contextmanager
def decoding_results() -> Iterator[None]:
    """Translate an ``OverflowError`` raised while the client runs or decodes a query.

    Wrap only the client calls that execute a query or iterate its results,
    never user code: an ``OverflowError`` raised by the caller must propagate
    untouched.

    Yields:
        Nothing; wraps the block.

    Raises:
        NotSupportedError: If the client raised ``OverflowError``; the original
            exception is kept as ``__cause__``.
    """
    try:
        yield
    except OverflowError as exc:
        # Change streams send an INT64-max read_timestamp the client converts to datetime: https://github.com/googleapis/google-cloud-python/issues/19127
        raise NotSupportedError(
            "google-cloud-spanner could not decode the query result; "
            "change stream queries are not supported through aiospanner"
        ) from exc


def client_kwargs(config: DatabaseConfig) -> dict[str, Any]:
    """Build the keyword arguments for a Spanner ``Client``.

    Args:
        config: The connection configuration.

    Returns:
        Keyword arguments for ``Client`` or ``AsyncClient``.

    Raises:
        ConfigurationError: If ``SPANNER_EMULATOR_HOST`` is present, even empty,
            and the configuration has no emulator host, or if it is non-empty
            and differs from the configured emulator host. The client reads the
            variable itself and ignores the configured host, so the connection
            would not go where the configuration says.
    """
    env_host = os.environ.get(EMULATOR_HOST_ENV)
    if env_host is not None:
        if not config.emulator_host:
            raise ConfigurationError(
                f"{EMULATOR_HOST_ENV} is set to {env_host!r} but the configuration has no "
                "emulator_host; google-cloud-spanner reads the variable directly, "
                f"so unset {EMULATOR_HOST_ENV} to reach Cloud Spanner"
            )
        if env_host and env_host != config.emulator_host:
            raise ConfigurationError(
                f"{EMULATOR_HOST_ENV} is set to {env_host!r} but the configuration has "
                f"emulator_host={config.emulator_host!r}; google-cloud-spanner reads the "
                f"variable first and ignores the configured host, so unset {EMULATOR_HOST_ENV} "
                "or make both the same"
            )
    kwargs: dict[str, Any] = {"project": config.path.project, **config.client_options}
    if config.emulator_host:
        from google.auth.credentials import AnonymousCredentials

        kwargs["credentials"] = AnonymousCredentials()
        kwargs["client_options"] = {"api_endpoint": config.emulator_host}
        kwargs.setdefault("disable_builtin_metrics", True)
    elif config.credentials is not None:
        kwargs["credentials"] = config.credentials
    return kwargs


def close_transport(database: Any) -> Any:
    """Close the gRPC transport of a client ``Database``, if it was ever created.

    The client has no public way to close its channel: ``Database.close()`` only
    stops session maintenance.

    Args:
        database: A client ``Database`` object, synchronous or asynchronous.

    Returns:
        What the transport's ``close()`` returned (an awaitable for the asyncio
        transport), or ``None`` when there is no transport to close.
    """
    api = getattr(database, "_spanner_api", None)
    closing = getattr(getattr(api, "transport", None), "close", None)
    return closing() if callable(closing) else None


def close_admin_transport(database: Any) -> Any:
    """Close the gRPC transport of the admin client a ``Database`` used for DDL.

    The client creates a separate database admin client, with its own channel,
    the first time it applies a schema change, and never closes it.

    Args:
        database: A client ``Database`` object, synchronous or asynchronous.

    Returns:
        What the transport's ``close()`` returned (an awaitable for the asyncio
        transport), or ``None`` when no admin client was created.
    """
    client = getattr(getattr(database, "_instance", None), "_client", None)
    api = getattr(client, "_database_admin_api", None)
    closing = getattr(getattr(api, "transport", None), "close", None)
    return closing() if callable(closing) else None


def request_options(
    *,
    request_tag: str | None = None,
    priority: Priority | None = None,
) -> RequestOptions | None:
    """Build ``RequestOptions`` for a statement, or ``None`` when nothing is set."""
    if request_tag is None and priority is None:
        return None
    options = RequestOptions()
    if request_tag is not None:
        options.request_tag = request_tag
    if priority is not None:
        options.priority = _PRIORITIES[priority]
    return options


def read_request_options(options: ReadOptions | None, request_tag: str | None = None) -> Any:
    """Request options for a read, merging a per-statement tag."""
    if options is None:
        return request_options(request_tag=request_tag)
    return request_options(
        request_tag=request_tag or options.request_tag, priority=options.priority
    )


def ddl_timed_out(timeout: float | None) -> OperationalError:
    """Return the error for a schema change that outlasted ``timeout``.

    Args:
        timeout: The seconds the caller waited.

    Returns:
        An :class:`OperationalError` that says the change keeps running. The
        caller raises it ``from`` the client's ``TimeoutError``.
    """
    return OperationalError(
        f"the schema change did not finish within {timeout} s; it keeps running on Spanner"
    )


def call_kwargs(options: ReadOptions | TransactionOptions | None) -> dict[str, Any]:
    """The ``timeout`` keyword of a client call, when the options set one."""
    if options is None or options.timeout is None:
        return {}
    return {"timeout": options.timeout}


def commit_request_options(options: TransactionOptions | None) -> RequestOptions | None:
    """Request options for a commit (priority only; the tag lives on the transaction)."""
    if options is None:
        return None
    return request_options(priority=options.priority)


def statement_request_options(
    options: TransactionOptions | None, request_tag: str | None = None
) -> RequestOptions | None:
    """Request options for a statement of a read-write transaction: its tag and the priority."""
    return request_options(
        request_tag=request_tag, priority=options.priority if options is not None else None
    )


def commit_kwargs(options: TransactionOptions | None) -> dict[str, Any]:
    """Keyword arguments for ``Transaction.commit()``."""
    kwargs: dict[str, Any] = {}
    req = commit_request_options(options)
    if req is not None:
        kwargs["request_options"] = req
    if options is not None and options.max_commit_delay is not None:
        kwargs["max_commit_delay"] = options.max_commit_delay
    return kwargs


def batch_write_kwargs(options: TransactionOptions | None) -> dict[str, Any]:
    """Keyword arguments for ``MutationGroups.batch_write()``."""
    kwargs: dict[str, Any] = {}
    req = commit_request_options(options)
    if req is not None:
        kwargs["request_options"] = req
    if options is not None and options.exclude_txn_from_change_streams:
        kwargs["exclude_txn_from_change_streams"] = True
    return kwargs


def multi_use_snapshot_kwargs(options: ReadOptions | None) -> dict[str, Any]:
    """Keyword arguments for a multi-use ``Database.snapshot()``.

    Raises:
        ProgrammingError: If the options ask for bounded staleness, which
            Spanner only allows in single-use reads.
    """
    if options is None:
        return {"multi_use": True}
    if options.is_bounded:
        raise ProgrammingError(
            "max_staleness and min_read_timestamp are only valid for single-use reads"
        )
    return {"multi_use": True, **options.snapshot_kwargs()}


def prepare_statements(
    statements: Sequence[Statement], dialect: str = "googlesql"
) -> list[tuple[str, dict[str, Any], dict[str, Type]]]:
    """Convert batch DML statements to the tuples ``Transaction.batch_update()`` takes."""
    prepared = []
    for statement in statements:
        values, types = prepare_params(statement.params, statement.param_types, dialect)
        prepared.append((statement.sql, values or {}, types or {}))
    return prepared


def mark_retry(session: Any, txn: Any, retry_of: bytes | None) -> None:
    """Tell Spanner that a client transaction retries an aborted one.

    A multiplexed session is shared by every transaction, so Spanner cannot
    tell a retry from an unrelated transaction unless the retry names the
    transaction it replaces. The client sets this in its own retry loop and
    has no public way to set it from outside, hence the private attribute.
    A regular session identifies the retry by itself when the retry runs in
    it, so nothing is set there.

    Args:
        session: The client session the transaction runs on.
        txn: The client ``Transaction``, not yet begun.
        retry_of: Id of the aborted transaction, or ``None`` for a first attempt.
    """
    if retry_of is not None and getattr(session, "is_multiplexed", False):
        txn._multiplexed_session_previous_transaction_id = retry_of


def configure_transaction(txn: Any, options: TransactionOptions | None) -> None:
    """Set tag, change-stream exclusion and isolation on a client transaction object."""
    if options is None:
        return
    if options.transaction_tag is not None:
        txn.transaction_tag = options.transaction_tag
    if options.exclude_txn_from_change_streams:
        txn.exclude_txn_from_change_streams = True
    if options.isolation_level is not None:
        txn.isolation_level = _ISOLATION[options.isolation_level]


def run_in_transaction_kwargs(options: TransactionOptions | None) -> dict[str, Any]:
    """Keyword arguments for the client's ``run_in_transaction``."""
    if options is None:
        return {}
    kwargs: dict[str, Any] = {}
    req = commit_request_options(options)
    if req is not None:
        kwargs["commit_request_options"] = req
    if options.transaction_tag is not None:
        kwargs["transaction_tag"] = options.transaction_tag
    if options.max_commit_delay is not None:
        kwargs["max_commit_delay"] = options.max_commit_delay
    if options.exclude_txn_from_change_streams:
        kwargs["exclude_txn_from_change_streams"] = True
    if options.isolation_level is not None:
        kwargs["isolation_level"] = _ISOLATION[options.isolation_level]
    return kwargs


def batch_kwargs(options: TransactionOptions | None) -> dict[str, Any]:
    """Keyword arguments for ``Database.batch()``."""
    if options is None:
        return {}
    kwargs: dict[str, Any] = {}
    req = commit_request_options(options)
    if options.transaction_tag is not None:
        req = req or RequestOptions()
        req.transaction_tag = options.transaction_tag
    if req is not None:
        kwargs["request_options"] = req
    if options.max_commit_delay is not None:
        kwargs["max_commit_delay"] = options.max_commit_delay
    if options.exclude_txn_from_change_streams:
        kwargs["exclude_txn_from_change_streams"] = True
    if options.isolation_level is not None:
        kwargs["isolation_level"] = _ISOLATION[options.isolation_level]
    return kwargs


def apply_mutations(target: Any, mutations: Sequence[Mutation]) -> None:
    """Add mutations to a client ``Batch``, ``Transaction`` or mutation group.

    Args:
        target: Any client object with ``insert``/``update``/``insert_or_update``/
            ``replace``/``delete`` methods.
        mutations: The mutations to add.
    """
    for mutation in mutations:
        if mutation.kind == "delete":
            keyset = (
                KeySet(all_=True)
                if mutation.all_keys
                else KeySet(keys=[[to_spanner_value(v) for v in key] for key in mutation.keys])
            )
            target.delete(mutation.table, keyset)
            continue
        declared = mutation.column_types
        if declared:
            types = [declared.get(column) for column in mutation.columns]
            rows = [
                [to_spanner_value(value, type_) for value, type_ in zip(row, types, strict=True)]
                for row in mutation.values
            ]
        else:
            rows = [[to_spanner_value(value) for value in row] for row in mutation.values]
        getattr(target, mutation.kind)(mutation.table, mutation.columns, rows)


def result_set(fields: Sequence[Any] | None, rows: Sequence[Sequence[Any]]) -> ResultSet:
    """Build a :class:`ResultSet` from client result metadata and rows."""
    columns = [Column(field.name, field.type_) for field in fields or ()]
    normalize = row_normalizer([column.type for column in columns])
    return ResultSet(columns=columns, rows=[normalize(row) for row in rows])


class _StatusCall:
    """Presents the status of a batch DML response as a failed gRPC call.

    ``ExecuteBatchDml`` reports a failed statement in the response body, not as
    an RPC error. The retry loop of ``google-cloud-spanner`` and
    :func:`aiospanner.errors.retry_delay_for` both look for the retry delay in
    the trailing metadata of ``errors[0]``, so the status is exposed that way.
    """

    def __init__(self, status: Any) -> None:
        self.status = status

    def trailing_metadata(self) -> tuple[tuple[str, bytes], ...]:
        for detail in getattr(self.status, "details", None) or ():
            if str(getattr(detail, "type_url", "")).endswith("google.rpc.RetryInfo"):
                return (("google.rpc.retryinfo-bin", detail.value),)
        return ()


def raise_batch_status(status: Any, executed: int, *, keep_aborted: bool = False) -> None:
    """Raise the error of a failed ``ExecuteBatchDml`` call, if any.

    Args:
        status: The ``google.rpc.Status`` returned by ``batch_update``.
        executed: How many statements succeeded before the failure.
        keep_aborted: Raise ``Aborted`` untranslated, for the client's retry loop.

    Raises:
        aiospanner.errors.Error: The translated error of the failed statement.
        google.api_core.exceptions.Aborted: When ``keep_aborted`` and Spanner aborted.
    """
    code = getattr(status, "code", 0) or 0
    if not code:
        return
    import grpc

    grpc_code = next((c for c in grpc.StatusCode if c.value[0] == code), grpc.StatusCode.UNKNOWN)
    message = f"batch DML statement {executed} failed: {getattr(status, 'message', '')}"
    error = gexc.from_grpc_status(grpc_code, message, errors=(_StatusCall(status),))
    if keep_aborted and isinstance(error, gexc.Aborted):
        raise error
    raise translate_error(error) from error


def field_types(fields: Sequence[Any] | None) -> list[Type | None]:
    """Column types from client result metadata."""
    return [field.type_ for field in fields or ()]


async def retry_transaction(
    backend: Backend,
    fn: TransactionFn[T],
    options: TransactionOptions | None,
    timeout: float | None,
) -> T:
    """Run ``fn`` in a read-write transaction, retrying the whole unit on abort.

    Args:
        backend: The backend that opens the transactions.
        fn: The unit of work. It receives the transaction and must not commit it.
        options: Transaction options applied to every attempt.
        timeout: Seconds before the last abort is raised instead of retried.

    Returns:
        The value returned by ``fn`` in the attempt that committed.

    Raises:
        TransactionAbortedError: When retries run past ``timeout``.
    """
    result, _commit = await _retry_unit(backend, fn, options, timeout)
    return result


async def commit_in_transaction(
    backend: Backend,
    mutations: Sequence[Mutation],
    options: TransactionOptions | None,
    buffer: Callable[[ReadWriteTransaction, Sequence[Mutation]], Awaitable[None]] | None = None,
) -> CommitResult:
    """Commit mutations in a transaction that begins before its commit.

    A blind-write commit carries its own single-use transaction, which Spanner
    does not protect from replays: when the client resends a commit whose
    response was lost, the mutations apply twice, and an insert then fails with
    ``ALREADY_EXISTS`` although its rows were written. The commit of a begun
    transaction applies once, at the cost of a ``BeginTransaction`` call.

    Args:
        backend: The backend that opens the transaction.
        mutations: The mutations to commit.
        options: Transaction options of the commit.
        buffer: Adds the mutations to a transaction; defaults to its
            ``buffer()``. The threaded backend encodes them in its thread pool.

    Returns:
        The commit timestamp.
    """

    async def unit(txn: ReadWriteTransaction) -> None:
        if buffer is None:
            txn.buffer(mutations)
        else:
            await buffer(txn, mutations)

    _result, commit = await _retry_unit(backend, unit, options, None)
    return commit


async def _retry_unit(
    backend: Backend,
    fn: TransactionFn[T],
    options: TransactionOptions | None,
    timeout: float | None,
) -> tuple[T, CommitResult]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (timeout if timeout is not None else DEFAULT_TRANSACTION_TIMEOUT)
    attempt = 0
    retry_of: bytes | None = None
    while True:
        txn = await backend.begin(options, retry_of=retry_of)
        try:
            result = await fn(txn)
            commit = await txn.commit()
            return result, commit
        except TransactionAbortedError as exc:
            retry_of = txn.transaction_id  # the next attempt inherits its lock priority
            await txn.rollback()
            delay = exc.retry_delay if exc.retry_delay is not None else _backoff_delay(attempt)
            if loop.time() + delay > deadline:
                raise
            await asyncio.sleep(delay)
            attempt += 1
        except BaseException:
            await txn.rollback()
            raise


async def release_session(release: Callable[[], Awaitable[Any]]) -> None:
    """Give a transaction's session back to its pool, logging instead of raising.

    The commit or rollback already decided the outcome: a session that cannot
    go back to its pool, such as after ``close()``, must not replace it.
    """
    try:
        await release()
    except Error as exc:
        _logger.warning("could not release the session of a transaction: %s", exc)
    except Exception:
        _logger.error("could not release the session of a transaction", exc_info=True)


def batch_write_result(response: Any) -> BatchWriteResult:
    """Convert a ``BatchWriteResponse`` to a :class:`BatchWriteResult`."""
    status = getattr(response, "status", None)
    code = getattr(status, "code", 0) or 0
    return BatchWriteResult(
        indexes=tuple(int(index) for index in getattr(response, "indexes", ())),
        ok=code == 0,
        message=getattr(status, "message", "") or "",
        commit_timestamp=getattr(response, "commit_timestamp", None) if code == 0 else None,
    )


class BaseReadWrite(ReadWriteTransaction):
    """State and lifecycle shared by the read-write transactions of both backends.

    Subclasses run the statements, and implement :meth:`_client_commit` and
    :meth:`_client_rollback` with their own way of calling the client.

    Args:
        txn: The client ``Transaction``.
        options: The options the transaction was started with.
        release: Coroutine function that gives the session back, called once
            when the transaction ends, or ``None`` when the caller keeps it.
        dialect: The dialect of the database, which types inferred parameters.
    """

    _rollback_errors: tuple[type[Exception], ...] = (Exception,)
    """Errors a best-effort rollback swallows."""

    def __init__(
        self,
        txn: Any,
        options: TransactionOptions | None,
        release: Callable[[], Awaitable[Any]] | None,
        dialect: str = "googlesql",
    ) -> None:
        self._txn = txn
        self._options = options
        self._release = release
        self._dialect = dialect
        self._used = False
        self._writes = False
        self._done = False

    @property
    def has_writes(self) -> bool:
        return self._writes

    @property
    def transaction_id(self) -> bytes | None:
        # The client keeps the id in a private attribute and exposes no accessor.
        transaction_id: bytes | None = getattr(self._txn, "_transaction_id", None)
        return transaction_id

    def _check_open(self) -> None:
        if self._done:
            raise InterfaceError("the transaction has already ended")

    def _statement_options(self, request_tag: str | None = None) -> RequestOptions | None:
        return statement_request_options(self._options, request_tag)

    def _call_kwargs(self) -> dict[str, Any]:
        return call_kwargs(self._options)

    def _record_result(self, result: ResultSet, stats: Any) -> ResultSet:
        """Set the row count of a DML statement run through ``execute_sql``."""
        if stats is not None and "row_count_exact" in stats:
            result.row_count = int(stats.row_count_exact)
            self._writes = True
        return result

    def _record_batch(
        self, status: Any, counts: Sequence[Any], *, keep_aborted: bool = False
    ) -> list[int]:
        """Return the row counts of a batch, raising the error of a failed statement."""
        if counts:
            self._writes = True
        raise_batch_status(status, len(counts), keep_aborted=keep_aborted)
        return [int(count) for count in counts]

    def buffer(self, mutations: Sequence[Mutation]) -> None:
        self._check_open()
        if mutations:
            self._used = True
            self._writes = True
            apply_mutations(self._txn, mutations)

    async def commit(self) -> CommitResult:
        self._check_open()
        try:
            if not self._used:
                return CommitResult()
            try:
                timestamp = await self._client_commit(commit_kwargs(self._options))
            except ValueError as exc:
                # The client reports state errors, such as a transaction whose
                # only statement failed and never began, with ValueError.
                raise InterfaceError(f"cannot commit: {exc}") from exc
            return CommitResult(commit_timestamp=timestamp)
        finally:
            await self._finish()

    async def rollback(self) -> None:
        if self._done:
            return
        try:
            if self._used and self._txn.committed is None and not self._txn.rolled_back:
                # Rollback is best effort: an aborted or expired transaction is
                # already gone on the server, and Spanner releases its locks.
                with contextlib.suppress(*self._rollback_errors):
                    await self._client_rollback()
        finally:
            await self._finish()

    @abstractmethod
    async def _client_commit(self, kwargs: dict[str, Any]) -> Any:
        """Commit the client transaction and return the commit timestamp."""

    @abstractmethod
    async def _client_rollback(self) -> None:
        """Roll the client transaction back."""

    async def _finish(self) -> None:
        self._done = True
        if self._release is not None:
            release, self._release = self._release, None
            await release_session(release)
