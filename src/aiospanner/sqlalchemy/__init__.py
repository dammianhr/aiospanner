"""SQLAlchemy 2.1 asyncio dialect for Spanner.

Create an engine with the ``spanner+aiospanner`` URL scheme::

    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(
        "spanner+aiospanner:///projects/p/instances/i/databases/d"
    )
"""

from __future__ import annotations

from aiospanner.sqlalchemy.dialect import SpannerDialect
from aiospanner.sqlalchemy.hints import force_index, statement_hint
from aiospanner.sqlalchemy.retry import is_aborted, run_transaction
from aiospanner.sqlalchemy.types import (
    ARRAY,
    BOOL,
    BYTES,
    DATE,
    FLOAT32,
    FLOAT64,
    INT64,
    JSON,
    NUMERIC,
    STRING,
    TIMESTAMP,
    UUID,
    Vector,
)

__all__ = [
    "ARRAY",
    "BOOL",
    "BYTES",
    "DATE",
    "FLOAT32",
    "FLOAT64",
    "INT64",
    "JSON",
    "NUMERIC",
    "STRING",
    "TIMESTAMP",
    "UUID",
    "SpannerDialect",
    "Vector",
    "force_index",
    "is_aborted",
    "run_transaction",
    "statement_hint",
]
