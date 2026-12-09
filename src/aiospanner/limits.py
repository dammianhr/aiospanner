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
import math
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from google.cloud.spanner_v1.data_types import JsonObject

__all__ = [
    "MAX_COMMIT_BYTES",
    "MAX_MUTATIONS_PER_COMMIT",
    "BatchLimits",
    "estimate_size",
    "plan_batches",
]

MAX_MUTATIONS_PER_COMMIT = 80_000
MAX_COMMIT_BYTES = 100 * 1024 * 1024

# A timestamp is sent as RFC 3339 text: "2026-01-02T03:04:05.123456789Z".
_TIMESTAMP_LENGTH = 30
_DATE_LENGTH = 10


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


def _varint_size(number: int) -> int:
    return max(1, (number.bit_length() + 6) // 7)


def _framed(size: int) -> int:
    """Size of a message of ``size`` bytes as a field: tag, length and body."""
    return 1 + _varint_size(size) + size


def _string_value(length: int) -> int:
    return _framed(length)  # Value.string_value


_FLOAT_ONLY = frozenset({float})


def _all_finite_floats(values: Sequence[Any]) -> bool:
    # Exact types and one sum: about 3x faster than isinstance() per element on
    # a 768-float embedding, which matters because plan_batches runs on the
    # event loop. A sum that overflows only sends the list to the slow path.
    return _FLOAT_ONLY.issuperset(map(type, values)) and math.isfinite(sum(values))


def _value_size(value: Any) -> int:
    """Size of the protobuf ``Value`` that carries ``value`` in a mutation."""
    if value is None or isinstance(value, bool):
        return 2  # null_value or bool_value: tag and a one-byte varint
    if isinstance(value, float):
        if not math.isfinite(value):  # sent as text: NaN, Infinity or -Infinity
            return _string_value(3 if math.isnan(value) else 8 + (value < 0))
        return 9  # number_value: tag and a 64-bit double
    if isinstance(value, int):
        return _string_value(len(str(value)))  # INT64 travels as decimal text
    if isinstance(value, str):
        return _string_value(len(value.encode("utf-8")))
    if isinstance(value, bytes | bytearray | memoryview):
        return _string_value((len(value) + 2) // 3 * 4)  # base64 text
    if isinstance(value, dt.datetime):
        return _string_value(_TIMESTAMP_LENGTH)
    if isinstance(value, dt.date):
        return _string_value(_DATE_LENGTH)
    if isinstance(value, decimal.Decimal | uuid.UUID):
        return _string_value(len(str(value)))
    if isinstance(value, JsonObject):  # may hold an array or a scalar
        return _string_value(len((value.serialize() or "null").encode("utf-8")))
    if isinstance(value, Mapping):
        return _string_value(len(json.dumps(value, default=str).encode("utf-8")))
    if isinstance(value, list | tuple):
        if _all_finite_floats(value):
            elements = 11 * len(value)  # an embedding: each element is a framed double
        else:
            elements = sum(_framed(_value_size(item)) for item in value)
        return _framed(elements)  # list_value
    tolist = getattr(value, "tolist", None)
    if callable(tolist):  # a numpy array is sent as a list
        dtype = getattr(value, "dtype", None)
        if (
            getattr(value, "ndim", None) == 1
            and getattr(dtype, "kind", None) == "f"
            and math.isfinite(float(value.sum()))
        ):
            return _framed(11 * int(value.size))
        return _value_size(tolist())
    return _string_value(len(str(value).encode("utf-8")))


def estimate_size(value: Any) -> int:
    """Estimate the encoded size of a value in bytes.

    Args:
        value: A Python value about to be written.

    Returns:
        The size of the value in a mutation: the protobuf ``Value`` that
        carries it, with the tag and length that frame it in its row. Floats
        take 11 bytes, so a 768-dimension ``FLOAT64`` embedding takes about
        8.4 KB. Integers, timestamps, dates, numerics, UUIDs, bytes (as base64)
        and JSON travel as text and take their text length plus 2 or 3 bytes.
        Timestamps count as 30 characters, an upper bound.
    """
    return _framed(_value_size(value))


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
