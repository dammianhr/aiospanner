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
import datetime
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
    "Binary",
    "DataError",
    "DatabaseError",
    "Date",
    "DateFromTicks",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "StatementKind",
    "Time",
    "TimeFromTicks",
    "Timestamp",
    "TimestampFromTicks",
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


Date = datetime.date
"""PEP 249 constructor of a ``DATE`` value: ``Date(year, month, day)``."""

Time = datetime.time
"""PEP 249 constructor of a time of day: ``Time(hour, minute, second)``.

Spanner has no ``TIME`` type, so a ``time`` value cannot be bound as a parameter;
the name exists because PEP 249 requires it. Store a time of day as a string or
an integer.
"""

Timestamp = datetime.datetime
"""PEP 249 constructor of a ``TIMESTAMP`` value: ``Timestamp(year, month, day, hour,
minute, second)``. A value without a time zone is sent as UTC."""

Binary = bytes
"""PEP 249 constructor of a ``BYTES`` value: ``Binary(b"...")``."""


def DateFromTicks(ticks: float) -> datetime.date:
    """Return the UTC date of a count of seconds since the epoch.

    Args:
        ticks: Seconds since 1970-01-01 00:00:00 UTC, as ``time.time()`` returns.

    Returns:
        The date, in UTC.
    """
    return datetime.datetime.fromtimestamp(ticks, datetime.UTC).date()


def TimeFromTicks(ticks: float) -> datetime.time:
    """Return the UTC time of day of a count of seconds since the epoch.

    Args:
        ticks: Seconds since 1970-01-01 00:00:00 UTC, as ``time.time()`` returns.

    Returns:
        The time of day, in UTC. Spanner cannot store it: see :data:`Time`.
    """
    return datetime.datetime.fromtimestamp(ticks, datetime.UTC).time()


def TimestampFromTicks(ticks: float) -> datetime.datetime:
    """Return the UTC timestamp of a count of seconds since the epoch.

    Args:
        ticks: Seconds since 1970-01-01 00:00:00 UTC, as ``time.time()`` returns.

    Returns:
        A ``datetime`` with the UTC time zone.
    """
    return datetime.datetime.fromtimestamp(ticks, datetime.UTC)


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
