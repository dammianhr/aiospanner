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
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar, overload

from sqlalchemy import exc
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker

from aiospanner.backends.base import DEFAULT_TRANSACTION_TIMEOUT
from aiospanner.errors import TransactionAbortedError, backoff_delay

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

    Args:
        target: An ``async_sessionmaker`` (``fn`` receives an ``AsyncSession``)
            or an ``AsyncEngine`` (``fn`` receives an ``AsyncConnection``).
        fn: The unit of work.
        timeout: Seconds after which the last abort is raised instead of retried.
        max_attempts: Optional cap on attempts.

    Returns:
        What ``fn`` returned in the attempt that committed.

    Raises:
        sqlalchemy.exc.DBAPIError: Wrapping :class:`~aiospanner.errors.TransactionAbortedError`
            when the retries run out; any other error from ``fn`` immediately.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            if isinstance(target, AsyncEngine):
                async with target.begin() as connection:
                    return await fn(connection)
            async with target() as session, session.begin():
                return await fn(session)
        except Exception as error:
            aborted = is_aborted(error)
            if aborted is None or (max_attempts is not None and attempt >= max_attempts):
                raise
            delay = (
                aborted.retry_delay
                if aborted.retry_delay is not None
                else backoff_delay(attempt - 1)
            )
            if loop.time() + delay > deadline:
                raise
            await asyncio.sleep(delay)
