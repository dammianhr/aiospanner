"""Async DB-API for Spanner, modelled on PEP 249 with coroutine methods.

It is the driver behind the ``spanner+aiospanner`` SQLAlchemy dialect, and can
be used directly::

    from aiospanner import dbapi

    conn = await dbapi.connect(path="projects/p/instances/i/databases/d")
    cur = conn.cursor()
    await cur.execute("SELECT @x AS x", {"x": 1})
    print(await cur.fetchall())
    await conn.close()
"""

from __future__ import annotations

from typing import Any

from google.cloud.spanner_v1 import TypeCode

from aiospanner.backends import Backend
from aiospanner.config import DatabaseConfig, DatabasePath
from aiospanner.dbapi import _registry
from aiospanner.dbapi._statements import StatementKind, classify, split_statements
from aiospanner.dbapi.connection import AsyncConnection, AsyncCursor
from aiospanner.errors import (
    DatabaseError,
    DataError,
    Error,
    IntegrityError,
    InterfaceError,
    InternalError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    TransactionAbortedError,
    Warning,
)

__all__ = [
    "BINARY",
    "DATETIME",
    "NUMBER",
    "ROWID",
    "STRING",
    "AsyncConnection",
    "AsyncCursor",
    "DataError",
    "DatabaseError",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "StatementKind",
    "TransactionAbortedError",
    "Warning",
    "apilevel",
    "classify",
    "connect",
    "paramstyle",
    "split_statements",
    "threadsafety",
]

apilevel = "2.0"
threadsafety = 1
paramstyle = "named"


class _TypeObject:
    def __init__(self, *codes: object) -> None:
        self._codes = frozenset(codes)

    def __eq__(self, other: object) -> bool:
        return other in self._codes

    def __hash__(self) -> int:
        return hash(self._codes)


STRING = _TypeObject(TypeCode.STRING, TypeCode.JSON, TypeCode.UUID)
BINARY = _TypeObject(TypeCode.BYTES)
NUMBER = _TypeObject(TypeCode.INT64, TypeCode.FLOAT64, TypeCode.FLOAT32, TypeCode.NUMERIC)
DATETIME = _TypeObject(TypeCode.TIMESTAMP, TypeCode.DATE)
ROWID = _TypeObject()


async def connect(
    *,
    config: DatabaseConfig | None = None,
    path: str | DatabasePath | None = None,
    backend: Backend | None = None,
    **options: Any,
) -> AsyncConnection:
    """Open a connection.

    Pass exactly one of ``config``, ``path`` or ``backend``.

    Args:
        config: A complete configuration. Connections with equal settings in the
            same event loop share one backend.
        path: A database resource name; ``options`` complete the configuration.
        backend: An open backend owned by the caller, for example the one of an
            :class:`aiospanner.Database`. The connection never closes it.
        **options: :class:`~aiospanner.config.DatabaseConfig` fields used with ``path``.

    Returns:
        The connection, in transactional (non-autocommit) mode.

    Raises:
        InterfaceError: If not exactly one source is given.
    """
    if sum(x is not None for x in (config, path, backend)) != 1:
        raise InterfaceError("pass exactly one of config, path or backend")
    if backend is not None:
        return AsyncConnection(backend)
    if config is None:
        assert path is not None
        config = DatabaseConfig.from_path(path, **options)
    shared = await _registry.acquire(config)
    return AsyncConnection(shared, release=_registry.release)
