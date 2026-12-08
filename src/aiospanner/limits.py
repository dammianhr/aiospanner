"""Spanner commit limits and the batching that keeps writes under them.

A single commit accepts at most 80,000 mutations and 100 MiB. Every column
value written by an insert, update, ``insert_or_update`` or replace counts as
one mutation, and so does every secondary index entry it touches. A delete
counts as one mutation whatever the number of columns, plus one for each
secondary index entry of each deleted row. See
https://cloud.google.com/spanner/quotas#limits-for-creating-reading-updating-and-deleting-data.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = [
    "MAX_COMMIT_BYTES",
    "MAX_MUTATIONS_PER_COMMIT",
    "BatchLimits",
    "estimate_size",
    "plan_batches",
]

MAX_MUTATIONS_PER_COMMIT = 80_000
MAX_COMMIT_BYTES = 100 * 1024 * 1024

_EIGHT_BYTE_TYPES = frozenset({int, float, dt.date, dt.datetime})


@dataclass(frozen=True, slots=True)
class BatchLimits:
    """Limits used to split a write into commits.

    Attributes:
        max_mutations: Mutations allowed per commit. Defaults to 80% of the
            Spanner limit, which leaves room for index entries that the caller
            did not declare.
        max_bytes: Approximate payload size allowed per commit, at most the
            Spanner limit of 100 MiB. Defaults to 80% of that limit.
        max_rows: Hard cap on rows per commit, regardless of the other limits.
        index_mutations_per_row: Secondary index entries written per row, added
            to the column count of every row.
    """

    max_mutations: int = int(MAX_MUTATIONS_PER_COMMIT * 0.8)
    max_bytes: int = int(MAX_COMMIT_BYTES * 0.8)
    max_rows: int = 20_000
    index_mutations_per_row: int = 0

    def __post_init__(self) -> None:
        if self.max_mutations < 1 or self.max_bytes < 1 or self.max_rows < 1:
            raise ValueError("batch limits must be positive")
        if self.max_mutations > MAX_MUTATIONS_PER_COMMIT:
            raise ValueError(f"max_mutations cannot exceed {MAX_MUTATIONS_PER_COMMIT}")
        if self.max_bytes > MAX_COMMIT_BYTES:
            raise ValueError(f"max_bytes cannot exceed {MAX_COMMIT_BYTES}")
        if self.index_mutations_per_row < 0:
            raise ValueError("index_mutations_per_row cannot be negative")


def estimate_size(value: Any) -> int:
    """Estimate the encoded size of a value in bytes.

    Args:
        value: A Python value about to be written.

    Returns:
        An upper-bound estimate: the UTF-8 length of a string, the base64 size
        of bytes, 8 bytes for fixed-size scalars, the sum of the elements for
        arrays and the JSON text length for mappings.
    """
    if value is None or isinstance(value, bool):
        return 1
    if isinstance(value, int | float | dt.date | dt.datetime):
        return 8
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, bytes | bytearray | memoryview):
        return len(value) * 4 // 3 + 4  # sent base64-encoded
    if isinstance(value, decimal.Decimal | uuid.UUID):
        return len(str(value))
    if isinstance(value, Mapping):
        return len(json.dumps(value, default=str))
    if isinstance(value, list | tuple):
        if _EIGHT_BYTE_TYPES.issuperset(map(type, value)):
            return 8 * len(value) + 2  # an embedding: no need to size each element
        return sum(estimate_size(item) for item in value) + 2
    nbytes = getattr(value, "nbytes", None)
    if isinstance(nbytes, int):
        return nbytes
    return len(str(value))


def plan_batches(
    rows: Sequence[Sequence[Any]],
    column_count: int,
    limits: BatchLimits | None = None,
) -> Iterator[Sequence[Sequence[Any]]]:
    """Split rows into consecutive batches that each fit in one commit.

    Args:
        rows: The rows to write, each a sequence of column values.
        column_count: Columns written per row.
        limits: The limits to respect. Defaults to :class:`BatchLimits()`.

    Yields:
        Slices of ``rows`` in their original order.

    Raises:
        ValueError: If a single row exceeds the limits on its own.
    """
    limits = limits or BatchLimits()
    per_row_mutations = column_count + limits.index_mutations_per_row
    if per_row_mutations > limits.max_mutations:
        raise ValueError(
            f"one row needs {per_row_mutations} mutations, above the limit of "
            f"{limits.max_mutations}"
        )
    start = 0
    mutations = 0
    size = 0
    for index, row in enumerate(rows):
        row_size = sum(estimate_size(value) for value in row)
        if row_size > limits.max_bytes:
            raise ValueError(
                f"row {index} is about {row_size} bytes, above the limit of {limits.max_bytes}"
            )
        full = (
            mutations + per_row_mutations > limits.max_mutations
            or size + row_size > limits.max_bytes
            or index - start >= limits.max_rows
        )
        if full and index > start:
            yield rows[start:index]
            start, mutations, size = index, 0, 0
        mutations += per_row_mutations
        size += row_size
    if start < len(rows):
        yield rows[start:]
