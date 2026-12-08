"""Async DB-API for Spanner, modelled on PEP 249 with coroutine methods.

It is the driver behind the ``spanner+aiospanner`` SQLAlchemy dialect, and can
be used directly::

    from aiospanner import dbapi

    conn = await dbapi.connect(path="projects/p/instances/i/databases/d")
    cur = conn.cursor()
    await cur.execute("SELECT @x AS x", {"x": 1})
    print(await cur.fetchall())
    await conn.close()

On a PostgreSQL-dialect database (``dialect="postgresql"``) the parameters are
``$1``, ``$2``, and a cursor takes a sequence or a mapping keyed ``p1``, ``p2``::

    conn = await dbapi.connect(path="projects/p/instances/i/databases/d", dialect="postgresql")
    await conn.cursor().execute("SELECT $1 AS x", (1,))
"""

from __future__ import annotations

import dataclasses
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
    backend: Backend | str | None = None,
    **options: Any,
) -> AsyncConnection:
    """Open a connection.

    Pass exactly one of ``config``, ``path`` or ``backend``.

    Args:
        config: A complete configuration. Connections with equal settings in the
            same event loop share one backend.
        path: A database resource name; ``options`` complete the configuration.
        backend: An open backend owned by the caller, for example the one of an
            :class:`aiospanner.Database`. The connection never closes it. A
            backend name (``"native"`` or ``"threaded"``) is taken as the
            ``backend`` option instead.
        **options: :class:`~aiospanner.config.DatabaseConfig` fields other than
            ``path``, such as ``credentials`` or ``client_options``. With
            ``path`` they complete the configuration; with ``config`` they
            replace its fields.

    Returns:
        The connection, in transactional (non-autocommit) mode.

    Raises:
        InterfaceError: If not exactly one source is given, if an option is not
            a :class:`~aiospanner.config.DatabaseConfig` field, or if options are
            combined with a backend object.
        ConfigurationError: If the path or the value of an option is invalid.
    """
    if isinstance(backend, str):
        options["backend"] = backend
        backend = None
    if sum(x is not None for x in (config, path, backend)) != 1:
        raise InterfaceError("pass exactly one of config, path or backend")
    if backend is not None:
        if options:
            raise InterfaceError(
                f"options {sorted(options)} cannot be combined with backend: "
                "the backend is already configured"
            )
        return AsyncConnection(backend)
    try:
        if config is None:
            assert path is not None
            config = DatabaseConfig.from_path(path, **options)
        elif options:
            config = dataclasses.replace(config, **options)
    except TypeError as exc:
        raise InterfaceError(f"invalid connection option: {exc}") from exc
    shared = await _registry.acquire(config)
    return AsyncConnection(shared, release=_registry.release, forget=_registry.forget)
