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

__all__ = ["acquire", "release"]


@dataclass(slots=True)
class _Entry:
    backend: Backend
    refs: int
    lock: asyncio.Lock


_ENTRIES: dict[tuple[object, ...], _Entry] = {}


def _key(config: DatabaseConfig) -> tuple[object, ...]:
    return (
        id(asyncio.get_running_loop()),
        str(config.path),
        config.backend,
        config.emulator_host,
        id(config.credentials) if config.credentials is not None else None,
        config.database_role,
        config.max_workers,
        tuple(sorted((k, repr(v)) for k, v in config.client_options.items())),
    )


async def acquire(config: DatabaseConfig) -> Backend:
    """Return an open backend for a configuration, creating it on first use.

    Args:
        config: The connection configuration.

    Returns:
        The shared, open backend. Pair every call with :func:`release`.
    """
    key = _key(config)
    entry = _ENTRIES.get(key)
    if entry is None:
        entry = _ENTRIES[key] = _Entry(create_backend(config), 0, asyncio.Lock())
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
                async with entry.lock:
                    await backend.close()
            return
