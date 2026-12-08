"""Backends shared by every DB-API connection to the same database.

A Spanner client keeps a gRPC channel and a multiplexed session per database,
so connections to the same database share one backend. The registry counts
references and closes the backend when the last connection closes. Entries are
keyed by event loop, because asyncio clients cannot move between loops.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from aiospanner.backends import Backend, create_backend
from aiospanner.config import DatabaseConfig

__all__ = ["acquire", "forget", "release"]


@dataclass(slots=True)
class _Entry:
    backend: Backend
    loop: asyncio.AbstractEventLoop
    refs: int
    lock: asyncio.Lock


_ENTRIES: dict[tuple[object, ...], _Entry] = {}
_CLOSING: set[asyncio.Task[None]] = set()


def _key(loop: asyncio.AbstractEventLoop, config: DatabaseConfig) -> tuple[object, ...]:
    # The loop object itself is part of the key: its id could be reused by a
    # later loop once this one is collected, but a live reference cannot.
    return (
        loop,
        str(config.path),
        config.backend,
        config.emulator_host,
        id(config.credentials) if config.credentials is not None else None,
        config.database_role,
        config.max_workers,
        config.dialect,
        tuple(sorted((k, repr(v)) for k, v in config.client_options.items())),
    )


def _drop_closed_loops() -> None:
    # A backend cannot be closed from another loop, so the entries of a loop
    # that ended without closing its connections are dropped as they are.
    for key in [key for key, entry in _ENTRIES.items() if entry.loop.is_closed()]:
        del _ENTRIES[key]


async def acquire(config: DatabaseConfig) -> Backend:
    """Return an open backend for a configuration, creating it on first use.

    Args:
        config: The connection configuration.

    Returns:
        The shared, open backend. Pair every call with :func:`release`.
    """
    _drop_closed_loops()
    loop = asyncio.get_running_loop()
    key = _key(loop, config)
    entry = _ENTRIES.get(key)
    if entry is None:
        entry = _ENTRIES[key] = _Entry(create_backend(config), loop, 0, asyncio.Lock())
    entry.refs += 1
    try:
        async with entry.lock:
            await entry.backend.open()
    except BaseException:
        await release(entry.backend)
        raise
    return entry.backend


async def release(backend: Backend) -> None:
    """Drop one reference to a shared backend; close it when none remain.

    Args:
        backend: A backend returned by :func:`acquire`.
    """
    for key, entry in list(_ENTRIES.items()):
        if entry.backend is backend:
            entry.refs -= 1
            if entry.refs <= 0:
                del _ENTRIES[key]
                await _close(entry)
            return


def forget(backend: Backend) -> None:
    """Drop one reference from code that cannot await, in any thread.

    The reference is dropped in the event loop of the backend. If it was the
    last one, the backend is closed there in a background task. When that loop
    is already closed nothing can close the backend, and its entry is removed.

    Args:
        backend: A backend returned by :func:`acquire`.
    """
    for key, entry in list(_ENTRIES.items()):
        if entry.backend is backend:
            try:
                entry.loop.call_soon_threadsafe(_forget_in_loop, key, entry)
            except RuntimeError:  # the loop is closed
                _ENTRIES.pop(key, None)
            return


def _forget_in_loop(key: tuple[object, ...], entry: _Entry) -> None:
    entry.refs -= 1
    if entry.refs <= 0 and _ENTRIES.get(key) is entry:
        del _ENTRIES[key]
        task = entry.loop.create_task(_close(entry))
        _CLOSING.add(task)
        task.add_done_callback(_closed)


def _closed(task: asyncio.Task[None]) -> None:
    _CLOSING.discard(task)
    if not task.cancelled():
        task.exception()  # closing is best effort; retrieve it so asyncio does not log it


async def _close(entry: _Entry) -> None:
    async with entry.lock:
        await entry.backend.close()
