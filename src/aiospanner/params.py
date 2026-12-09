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

PostgreSQL-dialect databases annotate ``NUMERIC`` and ``JSON`` parameters
(``PG_NUMERIC`` and ``PG_JSONB``), so inference takes the dialect of the
database.
"""

from __future__ import annotations

import base64
import datetime as dt
import decimal
import json
import math
import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from google.cloud.spanner_v1 import JsonObject, TypeAnnotationCode, TypeCode, param_types
from google.cloud.spanner_v1.types import Type

from aiospanner.errors import DataError

__all__ = [
    "infer_param_type",
    "postgresql_param_type",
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
    (bytearray, param_types.BYTES),
    (memoryview, param_types.BYTES),
    (decimal.Decimal, param_types.NUMERIC),
    (dt.datetime, param_types.TIMESTAMP),  # before date: datetime is a date subclass
    (dt.date, param_types.DATE),
    (uuid.UUID, param_types.UUID),
    (JsonObject, param_types.JSON),
)

_PLAIN_TYPES = frozenset({int, float, bool, str, type(None), decimal.Decimal, dt.date, uuid.UUID})
"""Exact types the client sends as they are. ``datetime`` is not one of them:
naive values need a time zone."""

_FLOAT_CODES = frozenset({TypeCode.FLOAT64, TypeCode.FLOAT32})

_NUMERIC_SCALE = 9
"""Digits after the decimal point that a ``NUMERIC`` value keeps."""
_NUMERIC_QUANTUM = decimal.Decimal(1).scaleb(-_NUMERIC_SCALE)
_NUMERIC_CONTEXT = decimal.Context(prec=38, rounding=decimal.ROUND_HALF_UP)
"""Rounding for ``NUMERIC`` values, independent of the caller's decimal context:
38 digits of precision, as ``NUMERIC`` has, and half away from zero."""


def _is_pg_numeric(spanner_type: Type | None) -> bool:
    return (
        spanner_type is not None and spanner_type.type_annotation == TypeAnnotationCode.PG_NUMERIC
    )


def postgresql_param_type(spanner_type: Type) -> Type:
    """Give ``NUMERIC`` and ``JSON`` the annotation a PostgreSQL-dialect database expects.

    Args:
        spanner_type: A parameter type.

    Returns:
        ``PG_NUMERIC`` for ``NUMERIC``, ``PG_JSONB`` for ``JSON`` and the type
        itself for any other. A PostgreSQL-dialect database rejects the plain
        ``JSON`` type and misreads a plain ``NUMERIC``.
    """
    if spanner_type.code == TypeCode.NUMERIC:
        return param_types.PG_NUMERIC
    if spanner_type.code == TypeCode.JSON:
        return param_types.PG_JSONB
    return spanner_type


def infer_param_type(value: Any, dialect: str = "googlesql") -> Type | None:
    """Infer the Spanner type of a Python value.

    Args:
        value: A Python value. Lists and tuples become ``ARRAY`` typed by their
            first non-null element; ``dict`` becomes ``JSON``; numpy arrays of
            ``float32`` become ``ARRAY<FLOAT32>``.
        dialect: ``"postgresql"`` types ``Decimal`` as ``PG_NUMERIC`` and
            ``dict`` as ``PG_JSONB``, as a PostgreSQL-dialect database requires.

    Returns:
        The Spanner type, or ``None`` when it cannot be inferred (``None`` or an
        empty or all-null array). Spanner then infers it from the statement.
    """
    if value is None:
        return None
    numpy_type = _numpy_array_type(value)
    if numpy_type is not None:
        return numpy_type
    postgresql = dialect == "postgresql"
    if isinstance(value, Mapping):
        return param_types.PG_JSONB if postgresql else param_types.JSON
    for py_type, spanner_type in _SCALAR_TYPES:
        if isinstance(value, py_type):
            return postgresql_param_type(spanner_type) if postgresql else spanner_type
    if isinstance(value, list | tuple):
        element = next((item for item in value if item is not None), None)
        element_type = infer_param_type(element, dialect)
        if element_type is None:
            return None
        return cast(Type, param_types.Array(element_type))
    numpy_scalar = _numpy_scalar(value)
    if numpy_scalar is not None:
        return infer_param_type(numpy_scalar, dialect)
    return None


def to_spanner_value(value: Any, spanner_type: Type | None = None) -> Any:
    """Convert a Python value to what the Spanner client expects.

    Args:
        value: The Python value.
        spanner_type: The declared parameter type, if known.

    Returns:
        The converted value: base64 for ``BYTES``, ``JsonObject`` for ``JSON``
        values given as ``dict`` or ``list``, plain ``list`` for numpy arrays,
        and aware UTC ``datetime`` for naive datetimes. Under a declared
        ``FLOAT64`` or ``FLOAT32`` type an ``int`` becomes a ``float``, and under
        a declared ``NUMERIC`` type a ``float`` becomes a ``Decimal`` rounded
        half away from zero to 9 decimal places from the float's shortest
        decimal representation, which can differ from ``CAST(x AS NUMERIC)``
        in the last digit; arrays of those types convert their elements the
        same way. The client would otherwise send the number in a form Spanner
        rejects. Pass a ``Decimal`` to get exact values, or an error instead
        of rounding. Under ``PG_NUMERIC`` a ``float`` becomes the ``Decimal`` of
        its shortest representation without rounding: the client rejects more
        than 9 decimals, and PostgreSQL ``numeric`` accepts larger values only
        as text, so send those as ``str``.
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
    if isinstance(value, JsonObject):
        return value  # may hold an array, which dict() would turn into an object
    if isinstance(value, Mapping):
        return JsonObject(dict(value))
    if isinstance(value, dt.datetime) and value.tzinfo is None:
        return value.replace(tzinfo=dt.UTC)
    element_type = (
        spanner_type.array_element_type if code == TypeCode.ARRAY and spanner_type else None
    )
    element_code = element_type.code if element_type is not None else None
    exact = _is_pg_numeric(spanner_type) or _is_pg_numeric(element_type)
    numpy_list = _numpy_tolist(value)
    if numpy_list is not None:
        return _coerce_numbers(numpy_list, set(map(type, numpy_list)), element_code, exact)
    if isinstance(value, list | tuple):
        # An embedding has hundreds of elements, so an array of plain values is
        # copied in one step. Elements declared JSON still become JsonObject.
        kinds = set(map(type, value))
        if _PLAIN_TYPES.issuperset(kinds) and element_code != TypeCode.JSON:
            return _coerce_numbers(value, kinds, element_code, exact)
        return [to_spanner_value(item, element_type) for item in value]
    numpy_scalar = _numpy_scalar(value)
    if numpy_scalar is not None:
        value = numpy_scalar
    return _coerce_number(value, code, exact)


def _coerce_number(value: Any, code: TypeCode | None, exact: bool = False) -> Any:
    """Give a number the Python type that the client encodes as ``code`` expects.

    The client sends an ``int`` as a decimal string and a ``float`` as a JSON
    number. Spanner parses a ``FLOAT64`` or ``FLOAT32`` parameter only from a
    number and a ``NUMERIC`` parameter only from a string, so an ``int`` bound
    to a float type or a ``float`` bound to ``NUMERIC`` is rejected unless it
    is converted first. ``bool`` is left alone: it is an ``int`` subclass, but
    not a number to Spanner. With ``exact`` (``PG_NUMERIC``) a ``float`` keeps
    all the digits of its shortest representation instead of being rounded.
    """
    kind = type(value)
    if kind is decimal.Decimal and not exact and code in (None, TypeCode.NUMERIC):
        return _check_numeric(value)
    if kind is int and code in _FLOAT_CODES:
        return float(value)
    if kind is float and code == TypeCode.NUMERIC:
        return _float_to_numeric(value, exact)
    return value


def _coerce_numbers(
    values: Sequence[Any], kinds: set[type], element_code: TypeCode | None, exact: bool = False
) -> list[Any]:
    """Apply :func:`_coerce_number` to the plain elements of an array.

    Args:
        values: The elements, all of plain types.
        kinds: The types present in ``values``, already computed by the caller.
        element_code: The declared element type code, or ``None``.
        exact: Whether the elements are ``PG_NUMERIC``, which is never rounded.

    Returns:
        A new list. Without anything to convert it is a plain copy, the fast
        path for embeddings.
    """
    if (
        (element_code in _FLOAT_CODES and int in kinds)
        or (element_code == TypeCode.NUMERIC and float in kinds)
        or (decimal.Decimal in kinds and not exact and element_code in (None, TypeCode.NUMERIC))
    ):
        return [_coerce_number(item, element_code, exact) for item in values]
    return list(values)


def _check_numeric(value: decimal.Decimal) -> decimal.Decimal:
    """Return a ``Decimal`` that a ``NUMERIC`` parameter accepts, or raise.

    The client rejects a ``Decimal`` with more than 9 decimals and one that is
    not finite with a bare ``ValueError`` or ``TypeError``. Trailing zeros do
    not count: ``1.5000000000`` is ``1.500000000``.

    Args:
        value: The ``Decimal`` bound to a ``NUMERIC`` parameter.

    Returns:
        ``value``, or the same number with 9 decimals when only trailing zeros
        exceeded the scale.

    Raises:
        DataError: If ``value`` is ``NaN`` or infinite, or has more than 9
            significant decimals.
    """
    if not value.is_finite():
        raise DataError(f"NUMERIC has no value for {value}")
    sign, digits, exponent = value.as_tuple()
    if isinstance(exponent, int) and exponent < -_NUMERIC_SCALE:
        # Drop the excess digits only if they are zeros, rebuilding the tuple so that
        # no context precision rounds the value and the notation stays positional.
        excess = -_NUMERIC_SCALE - exponent
        kept, dropped = digits[:-excess], digits[-excess:]
        if any(dropped):
            raise DataError(
                f"NUMERIC keeps {_NUMERIC_SCALE} decimals and {value} has more: "
                "round the Decimal first"
            )
        return decimal.Decimal((sign, kept or (0,), -_NUMERIC_SCALE))
    return value


def _float_to_numeric(value: float, exact: bool = False) -> decimal.Decimal | float:
    """Convert a ``float`` bound to ``NUMERIC`` to a ``Decimal``.

    The conversion starts from the shortest decimal that round-trips the float
    (its ``repr``), so ``0.1`` stays ``0.1`` instead of its binary expansion.
    Digits past the ninth decimal place are rounded half away from zero; the
    client would reject them otherwise. Rounding from the shortest
    representation can differ from ``CAST(x AS NUMERIC)``, which rounds the
    exact binary value, in the last digit (``1.5e-9`` gives ``0.000000002``
    here and ``0.000000001`` there). ``NaN`` and infinities have no
    ``NUMERIC`` value and are returned unchanged for Spanner to reject. With
    ``exact`` (a ``PG_NUMERIC`` parameter) nothing is rounded.
    """
    if not math.isfinite(value):
        return value
    # Building a Decimal from a string is exact and ignores the context.
    number = decimal.Decimal(repr(value))
    exponent = number.as_tuple().exponent
    if not exact and isinstance(exponent, int) and exponent < -_NUMERIC_SCALE:
        number = number.quantize(_NUMERIC_QUANTUM, context=_NUMERIC_CONTEXT)
    return number


def prepare_params(
    params: Mapping[str, Any] | None,
    declared_types: Mapping[str, Type] | None = None,
    dialect: str = "googlesql",
) -> tuple[dict[str, Any] | None, dict[str, Type] | None]:
    """Convert values and complete parameter types for a statement.

    Declared types win; the rest are inferred from the values.

    Args:
        params: Parameter values by name: without the ``@`` prefix in GoogleSQL,
            ``p1``, ``p2``... for the ``$1``, ``$2``... of a PostgreSQL dialect.
        declared_types: Types known from the compiled statement.
        dialect: The database dialect, for the types inferred from values.

    Returns:
        The converted values and the types, each ``None`` when empty.
    """
    if not params:
        return None, None
    declared = declared_types or {}
    values: dict[str, Any] = {}
    types: dict[str, Type] = {}
    for name, value in params.items():
        spanner_type = declared.get(name) or infer_param_type(value, dialect)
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
        objects), ``ARRAY`` (to ``list``, converting the elements that need it)
        and ``STRUCT`` (a list of field values, converting the fields that need
        it, as in ``ARRAY<STRUCT<...>>`` results). ``None`` for types the client
        already returns as plain values.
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
    if code == TypeCode.STRUCT:
        fields = [value_normalizer(field.type_) for field in spanner_type.struct_type.fields]
        if not any(fields):
            return None

        def _struct_value(value: Any) -> Any:
            if value is None:
                return None
            return [
                item if convert is None else convert(item)
                for item, convert in zip(value, fields, strict=False)
            ]

        return _struct_value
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
