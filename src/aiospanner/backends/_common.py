"""Helpers shared by the backend implementations."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, TypeVar

from google.api_core import exceptions as gexc
from google.cloud.spanner_v1 import KeySet, RequestOptions
from google.cloud.spanner_v1 import TransactionOptions as PbTransactionOptions
from google.cloud.spanner_v1.types import Type

from aiospanner.backends.base import (
    Backend,
    BatchWriteResult,
    Column,
    Mutation,
    Priority,
    ReadOptions,
    ResultSet,
    TransactionFn,
    TransactionOptions,
)
from aiospanner.config import DatabaseConfig
from aiospanner.errors import TransactionAbortedError, backoff_delay, translate_error
from aiospanner.params import normalize_row, to_spanner_value

T = TypeVar("T")

DEFAULT_TRANSACTION_TIMEOUT = 120.0
"""Seconds a retried read-write transaction may run before the last abort is raised."""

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
    """Translate Spanner client errors to the aiospanner hierarchy.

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
    except (gexc.GoogleAPICallError, gexc.RetryError) as exc:
        raise translate_error(exc) from exc


def client_kwargs(config: DatabaseConfig) -> dict[str, Any]:
    """Build the keyword arguments for a Spanner ``Client``.

    Args:
        config: The connection configuration.

    Returns:
        Keyword arguments for ``Client`` or ``AsyncClient``.
    """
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
        rows = [[to_spanner_value(value) for value in row] for row in mutation.values]
        getattr(target, mutation.kind)(mutation.table, mutation.columns, rows)


def result_set(fields: Sequence[Any] | None, rows: Sequence[Sequence[Any]]) -> ResultSet:
    """Build a :class:`ResultSet` from client result metadata and rows."""
    columns = [Column(field.name, field.type_) for field in fields or ()]
    types: list[Type | None] = [column.type for column in columns]
    if not types and rows:
        types = [None] * len(rows[0])
    return ResultSet(columns=columns, rows=[normalize_row(row, types) for row in rows])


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
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (timeout if timeout is not None else DEFAULT_TRANSACTION_TIMEOUT)
    attempt = 0
    while True:
        txn = await backend.begin(options)
        try:
            result = await fn(txn)
            await txn.commit()
            return result
        except TransactionAbortedError as exc:
            await txn.rollback()
            delay = exc.retry_delay if exc.retry_delay is not None else backoff_delay(attempt)
            if loop.time() + delay > deadline:
                raise
            await asyncio.sleep(delay)
            attempt += 1
        except BaseException:
            await txn.rollback()
            raise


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
