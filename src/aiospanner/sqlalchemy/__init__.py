"""SQLAlchemy 2.1 asyncio dialect for Spanner.

Create an engine with the ``spanner+aiospanner`` URL scheme::

    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine(
        "spanner+aiospanner:///projects/p/instances/i/databases/d"
    )

Add ``?dialect=postgresql`` to the URL for a database created with the
PostgreSQL interface.
"""

from __future__ import annotations

from aiospanner.sqlalchemy.dialect import SpannerDialect
from aiospanner.sqlalchemy.graph import (
    GraphEdgeJSON,
    GraphElementJSON,
    GraphNodeJSON,
    gql,
    graph_table,
    quote_identifier,
)
from aiospanner.sqlalchemy.hints import force_index, statement_hint
from aiospanner.sqlalchemy.postgresql import SpannerPGDialect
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
from aiospanner.sqlalchemy.vector import (
    approx_cosine_distance,
    approx_dot_product,
    approx_euclidean_distance,
    cosine_distance,
    dot_product,
    euclidean_distance,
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
    "GraphEdgeJSON",
    "GraphElementJSON",
    "GraphNodeJSON",
    "SpannerDialect",
    "SpannerPGDialect",
    "Vector",
    "approx_cosine_distance",
    "approx_dot_product",
    "approx_euclidean_distance",
    "cosine_distance",
    "dot_product",
    "euclidean_distance",
    "force_index",
    "gql",
    "graph_table",
    "is_aborted",
    "quote_identifier",
    "run_transaction",
    "statement_hint",
]
