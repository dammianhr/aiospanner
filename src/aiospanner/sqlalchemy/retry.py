"""Retrying a unit of work when Spanner aborts its transaction.

Spanner aborts read-write transactions to resolve lock conflicts, and expects
the client to run the whole transaction again. :func:`run_transaction` does
that for SQLAlchemy sessions and connections: it opens a fresh session for each
attempt, so no state from the aborted attempt leaks into the next one.

Example:
    ```python
    from aiospanner.sqlalchemy import run_transaction

    async def transfer(session: AsyncSession) -> None:
        source = await session.get(Account, 1)
        target = await session.get(Account, 2)
        source.balance -= 10
        target.balance += 10

    await run_transaction(session_factory, transfer)
    ```
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar, overload

from sqlalchemy import exc
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from aiospanner.backends.base import DEFAULT_TRANSACTION_TIMEOUT
from aiospanner.errors import TransactionAbortedError, _backoff_delay

__all__ = ["is_aborted", "run_transaction"]

T = TypeVar("T")


def is_aborted(error: BaseException) -> TransactionAbortedError | None:
    """Return the Spanner abort behind an exception, if any.

    Args:
        error: An exception raised by SQLAlchemy or by aiospanner.

    Returns:
        The :class:`~aiospanner.errors.TransactionAbortedError`, or ``None``.
    """
    if isinstance(error, TransactionAbortedError):
        return error
    if isinstance(error, exc.DBAPIError) and isinstance(error.orig, TransactionAbortedError):
        return error.orig
    return None


@overload
async def run_transaction(
    target: async_sessionmaker[AsyncSession],
    fn: Callable[[AsyncSession], Awaitable[T]],
    *,
    timeout: float = ...,
    max_attempts: int | None = ...,
) -> T: ...


@overload
async def run_transaction(
    target: AsyncEngine,
    fn: Callable[[AsyncConnection], Awaitable[T]],
    *,
    timeout: float = ...,
    max_attempts: int | None = ...,
) -> T: ...


async def run_transaction(
    target: async_sessionmaker[AsyncSession] | AsyncEngine,
    fn: Callable[[Any], Awaitable[T]],
    *,
    timeout: float = DEFAULT_TRANSACTION_TIMEOUT,
    max_attempts: int | None = None,
) -> T:
    """Run ``fn`` in a transaction and commit, retrying from scratch when Spanner aborts.

    ``fn`` may run more than once: it must not have side effects outside the
    database, and it must not commit.

    Each retry tells Spanner which transaction it replaces. Spanner then raises
    the lock priority of the retry, so a unit of work that lost a conflict is
    less likely to lose the next one.

    Args:
        target: A session factory such as an ``async_sessionmaker`` (``fn``
            receives a new ``AsyncSession`` on each attempt) or an
            ``AsyncEngine`` (``fn`` receives a new ``AsyncConnection``).
        fn: The unit of work.
        timeout: Seconds after which the last abort is raised instead of retried.
        max_attempts: Optional cap on attempts, at least 1.

    Returns:
        What ``fn`` returned in the attempt that committed.

    Raises:
        ValueError: If ``max_attempts`` is less than 1.
        sqlalchemy.exc.DBAPIError: Wrapping :class:`~aiospanner.errors.TransactionAbortedError`
            when the retries run out; any other error from ``fn`` immediately.
    """
    if max_attempts is not None and max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    attempt = 0
    retry_of: bytes | None = None
    while True:
        attempt += 1
        try:
            if isinstance(target, AsyncEngine):
                async with target.connect() as connection:
                    # This loop counts the attempts: the connection must not replay a commit.
                    await connection.execution_options(replay_commit=False, retry_of=retry_of)
                    async with connection.begin():
                        return await fn(connection)
            async with target() as session, session.begin():
                await _link_retry(session, retry_of)
                return await fn(session)
        except Exception as error:
            aborted = is_aborted(error)
            if aborted is None or (max_attempts is not None and attempt >= max_attempts):
                raise
            delay = (
                aborted.retry_delay
                if aborted.retry_delay is not None
                else _backoff_delay(attempt - 1)
            )
            if loop.time() + delay > deadline:
                raise
            await asyncio.sleep(delay)
            retry_of = aborted.transaction_id


async def _link_retry(session: AsyncSession, retry_of: bytes | None) -> None:
    """Make the transaction the session is about to start a retry of ``retry_of``.

    It also turns off the replay of an aborted commit, which this loop does itself.

    The option has to be on the connection before its transaction begins, so
    this takes the session's connection first. A session that routes to several
    engines has no single connection to take, and its retry stays unlinked.
    """
    with contextlib.suppress(exc.UnboundExecutionError):
        await session.connection(execution_options={"retry_of": retry_of, "replay_commit": False})
