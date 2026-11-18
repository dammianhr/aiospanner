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
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from google.cloud.spanner_v1 import JsonObject, TypeCode, param_types
from google.cloud.spanner_v1.types import Type

__all__ = [
    "infer_param_type",
    "prepare_params",
    "row_normalizer",
    "to_spanner_value",
    "value_normalizer",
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

_PLAIN_TYPES = frozenset({int, float, bool, str, type(None), decimal.Decimal, dt.date, uuid.UUID})
"""Exact types the client sends as they are. ``datetime`` is not one of them:
naive values need a time zone."""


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
        # An embedding has hundreds of elements, so an array of plain values is
        # copied in one step. Elements declared JSON still become JsonObject.
        if _PLAIN_TYPES.issuperset(map(type, value)) and (
            element_type is None or element_type.code != TypeCode.JSON
        ):
            return list(value)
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


def value_normalizer(spanner_type: Type | None) -> Callable[[Any], Any] | None:
    """Return the function that converts the values of a column type, if any.

    Reading a type costs far more than converting a value, so results resolve
    the converter of each column once instead of inspecting the type per value.

    Args:
        spanner_type: The column type from the result set metadata.

    Returns:
        A function for ``BYTES`` (base64 to ``bytes``), ``JSON`` (to plain Python
        objects) and ``ARRAY`` (to ``list``, converting the elements that need
        it). ``None`` for types the client already returns as plain values.
    """
    if spanner_type is None:
        return None
    code = spanner_type.code
    if code == TypeCode.BYTES:
        return _bytes_value
    if code == TypeCode.JSON:
        return _json_value
    if code == TypeCode.ARRAY:
        convert = value_normalizer(spanner_type.array_element_type)
        if convert is None:
            return _list_value

        def _array_value(value: Any) -> Any:
            return None if value is None else [convert(item) for item in value]

        return _array_value
    return None


def row_normalizer(
    field_types: Sequence[Type | None],
) -> Callable[[Sequence[Any]], tuple[Any, ...]]:
    """Build the function that normalizes the rows of one result set.

    Args:
        field_types: The type of each column, in order.

    Returns:
        A function from a row as returned by the client to a tuple of plain
        Python values. It is ``tuple`` itself when no column needs conversion,
        which is the common case.
    """
    converters = [
        (index, convert)
        for index, convert in enumerate(map(value_normalizer, field_types))
        if convert is not None
    ]
    if not converters:
        return tuple

    def normalize(row: Sequence[Any]) -> tuple[Any, ...]:
        values = list(row)
        for index, convert in converters:
            values[index] = convert(values[index])
        return tuple(values)

    return normalize


def _bytes_value(value: Any) -> Any:
    return None if value is None else base64.b64decode(value)


def _list_value(value: Any) -> Any:
    return value if value is None or type(value) is list else list(value)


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
