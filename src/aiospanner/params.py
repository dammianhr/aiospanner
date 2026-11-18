"""Conversion of Python values to Spanner parameters and of results back to Python.

The official client has two behaviours that callers should not need to know:

- ``BYTES`` parameters must be sent base64-encoded, and ``BYTES`` results come
  back base64-encoded. aiospanner encodes and decodes them, so applications
  always see raw ``bytes``.
- ``JSON`` results come back as ``JsonObject``. aiospanner returns plain
  ``dict``, ``list`` and scalar values.

Values are typed by the SQLAlchemy compiler when they come from compiled
statements. For text statements and the data API, :func:`infer_param_type`
infers the type from the Python value.
"""

from __future__ import annotations

import base64
import datetime as dt
import decimal
import json
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, cast

from google.cloud.spanner_v1 import JsonObject, TypeCode, param_types
from google.cloud.spanner_v1.types import Type

__all__ = [
    "infer_param_type",
    "normalize_row",
    "normalize_value",
    "prepare_params",
    "to_spanner_value",
]

_SCALAR_TYPES: tuple[tuple[type, Type], ...] = (
    (bool, param_types.BOOL),  # before int: bool is an int subclass
    (int, param_types.INT64),
    (float, param_types.FLOAT64),
    (str, param_types.STRING),
    (bytes, param_types.BYTES),
    (decimal.Decimal, param_types.NUMERIC),
    (dt.datetime, param_types.TIMESTAMP),  # before date: datetime is a date subclass
    (dt.date, param_types.DATE),
    (uuid.UUID, param_types.UUID),
    (JsonObject, param_types.JSON),
)


def infer_param_type(value: Any) -> Type | None:
    """Infer the Spanner type of a Python value.

    Args:
        value: A Python value. Lists and tuples become ``ARRAY`` typed by their
            first non-null element; ``dict`` becomes ``JSON``; numpy arrays of
            ``float32`` become ``ARRAY<FLOAT32>``.

    Returns:
        The Spanner type, or ``None`` when it cannot be inferred (``None`` or an
        empty or all-null array). Spanner then infers it from the statement.
    """
    if value is None:
        return None
    numpy_type = _numpy_array_type(value)
    if numpy_type is not None:
        return numpy_type
    if isinstance(value, Mapping):
        return param_types.JSON
    for py_type, spanner_type in _SCALAR_TYPES:
        if isinstance(value, py_type):
            return spanner_type
    if isinstance(value, list | tuple):
        element = next((item for item in value if item is not None), None)
        element_type = infer_param_type(element)
        if element_type is None:
            return None
        return cast(Type, param_types.Array(element_type))
    numpy_scalar = _numpy_scalar(value)
    if numpy_scalar is not None:
        return infer_param_type(numpy_scalar)
    return None


def to_spanner_value(value: Any, spanner_type: Type | None = None) -> Any:
    """Convert a Python value to what the Spanner client expects.

    Args:
        value: The Python value.
        spanner_type: The declared parameter type, if known.

    Returns:
        The converted value: base64 for ``BYTES``, ``JsonObject`` for ``JSON``
        values given as ``dict`` or ``list``, plain ``list`` for numpy arrays,
        and aware UTC ``datetime`` for naive datetimes.
    """
    if value is None:
        return None
    code = spanner_type.code if spanner_type is not None else None
    if code == TypeCode.JSON:
        if isinstance(value, str | JsonObject):
            return value
        return JsonObject(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value))
    if isinstance(value, Mapping):
        return JsonObject(dict(value))
    if isinstance(value, dt.datetime) and value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    numpy_list = _numpy_tolist(value)
    if numpy_list is not None:
        return numpy_list
    if isinstance(value, list | tuple):
        element_type = (
            spanner_type.array_element_type if code == TypeCode.ARRAY and spanner_type else None
        )
        return [to_spanner_value(item, element_type) for item in value]
    numpy_scalar = _numpy_scalar(value)
    if numpy_scalar is not None:
        return numpy_scalar
    return value


def prepare_params(
    params: Mapping[str, Any] | None,
    declared_types: Mapping[str, Type] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Type] | None]:
    """Convert values and complete parameter types for a statement.

    Declared types win; the rest are inferred from the values.

    Args:
        params: Parameter values by name, without the ``@`` prefix.
        declared_types: Types known from the compiled statement.

    Returns:
        The converted values and the types, each ``None`` when empty.
    """
    if not params:
        return None, None
    declared = declared_types or {}
    values: dict[str, Any] = {}
    types: dict[str, Type] = {}
    for name, value in params.items():
        spanner_type = declared.get(name) or infer_param_type(value)
        if spanner_type is not None:
            types[name] = spanner_type
        values[name] = to_spanner_value(value, spanner_type)
    return values, types or None


def normalize_value(value: Any, spanner_type: Type | None) -> Any:
    """Convert a value returned by the client to a plain Python value.

    Args:
        value: The value as returned by ``google-cloud-spanner``.
        spanner_type: The column type from the result set metadata.

    Returns:
        ``bytes`` decoded from base64, ``JSON`` as plain Python objects, and
        arrays normalized element by element. Other values are returned unchanged.
    """
    if value is None or spanner_type is None:
        return value
    code = spanner_type.code
    if code == TypeCode.BYTES:
        return base64.b64decode(value)
    if code == TypeCode.JSON:
        return _json_value(value)
    if code == TypeCode.ARRAY:
        element_type = spanner_type.array_element_type
        if element_type.code in (TypeCode.BYTES, TypeCode.JSON, TypeCode.ARRAY):
            return [normalize_value(item, element_type) for item in value]
        return list(value)
    return value


def normalize_row(row: Sequence[Any], field_types: Sequence[Type | None]) -> tuple[Any, ...]:
    """Normalize every value of a result row.

    Args:
        row: The row as returned by the client.
        field_types: The type of each column, in order.

    Returns:
        The normalized row as a tuple.
    """
    return tuple(
        normalize_value(value, spanner_type)
        for value, spanner_type in zip(row, field_types, strict=True)
    )


def _json_value(value: Any) -> Any:
    if isinstance(value, JsonObject):
        serialized = value.serialize()
        return None if serialized is None else json.loads(serialized)
    if isinstance(value, str):
        return json.loads(value)
    return value


def _numpy_array_type(value: Any) -> Type | None:
    dtype = getattr(value, "dtype", None)
    if dtype is None or getattr(value, "ndim", None) != 1:
        return None
    kind, size = dtype.kind, dtype.itemsize
    if kind == "f":
        element = param_types.FLOAT32 if size == 4 else param_types.FLOAT64
        return cast(Type, param_types.Array(element))
    if kind in "iu":
        return cast(Type, param_types.Array(param_types.INT64))
    if kind == "b":
        return cast(Type, param_types.Array(param_types.BOOL))
    return None


def _numpy_tolist(value: Any) -> list[Any] | None:
    if getattr(value, "ndim", None) == 1 and callable(getattr(value, "tolist", None)):
        result = value.tolist()
        return result if isinstance(result, list) else None
    return None


def _numpy_scalar(value: Any) -> Any:
    module = type(value).__module__
    if module == "numpy" and callable(getattr(value, "item", None)):
        return value.item()
    return None
