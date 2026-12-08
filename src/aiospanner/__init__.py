"""Unofficial async Cloud Spanner toolkit.

aiospanner provides a SQLAlchemy 2.1 asyncio dialect (``spanner+aiospanner``) for
GoogleSQL and PostgreSQL-dialect databases, an async DB-API, vector search and a
data API for mutations, ``BatchWrite`` and partitioned DML, all on top of the
official ``google-cloud-spanner`` client.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

from aiospanner.backends.base import (
    BatchWriteResult,
    Column,
    CommitResult,
    Mutation,
    ReadOnlyTransaction,
    ReadOptions,
    ReadWriteTransaction,
    ResultSet,
    Statement,
    TransactionOptions,
)
from aiospanner.config import DatabaseConfig, DatabasePath
from aiospanner.database import Database, WriteResult
from aiospanner.errors import (
    ConfigurationError,
    DatabaseError,
    DataError,
    Error,
    IntegrityError,
    InterfaceError,
    InternalError,
    InvalidVectorQueryError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    TransactionAbortedError,
)
from aiospanner.limits import BatchLimits

try:
    __version__ = version("aiospanner")
except PackageNotFoundError:  # pragma: no cover - only when running from a source tree
    __version__ = "0.0.0"

__all__ = [
    "BatchLimits",
    "BatchWriteResult",
    "Column",
    "CommitResult",
    "ConfigurationError",
    "DataError",
    "Database",
    "DatabaseConfig",
    "DatabaseError",
    "DatabasePath",
    "Error",
    "IntegrityError",
    "InterfaceError",
    "InternalError",
    "InvalidVectorQueryError",
    "Mutation",
    "NotSupportedError",
    "OperationalError",
    "ProgrammingError",
    "ReadOnlyTransaction",
    "ReadOptions",
    "ReadWriteTransaction",
    "ResultSet",
    "Statement",
    "TransactionAbortedError",
    "TransactionOptions",
    "WriteResult",
    "__version__",
]
