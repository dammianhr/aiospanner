"""SQLAlchemy types for Spanner.

Generic SQLAlchemy types (``Integer``, ``String``, ``DateTime``, ``JSON``,
``Uuid``, ``ARRAY``...) work as is: the dialect adapts them to the
implementations below, which declare the Spanner parameter type of their
values. The upper-case classes name Spanner types explicitly, for models that
want the exact column type.

``TIME`` and ``INTERVAL`` have no Spanner column type and fail to compile.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, cast

from google.cloud.spanner_v1 import param_types
from google.cloud.spanner_v1.types import Type
from sqlalchemy import types as sqltypes
from sqlalchemy.engine.interfaces import Dialect
from sqlalchemy.sql.operators import OperatorClass
from sqlalchemy.sql.type_api import TypeEngine

from aiospanner.params import postgresql_param_type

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
    "Vector",
    "spanner_param_type",
]

STRING_MAX_LENGTH = 2_621_440
"""Largest ``STRING(N)`` length; longer columns use ``STRING(MAX)``."""

BYTES_MAX_LENGTH = 10_485_760
"""Largest ``BYTES(N)`` length; longer columns use ``BYTES(MAX)``."""


class INT64(sqltypes.BigInteger):
    """Spanner ``INT64``."""

    __visit_name__ = "INT64"


class FLOAT64(sqltypes.Double[float]):
    """Spanner ``FLOAT64``."""

    __visit_name__ = "FLOAT64"


class FLOAT32(sqltypes.Float[float]):
    """Spanner ``FLOAT32``."""

    __visit_name__ = "FLOAT32"


class NUMERIC(sqltypes.Numeric[Any]):
    """Spanner ``NUMERIC``: 38 digits of precision, 9 of scale."""

    __visit_name__ = "NUMERIC"


class STRING(sqltypes.String):
    """Spanner ``STRING(N)``, or ``STRING(MAX)`` without a length."""

    __visit_name__ = "STRING"


class BYTES(sqltypes.LargeBinary):
    """Spanner ``BYTES(N)``, or ``BYTES(MAX)`` without a length."""

    __visit_name__ = "BYTES"


class BOOL(sqltypes.Boolean):
    """Spanner ``BOOL``."""

    __visit_name__ = "BOOL"


class DATE(sqltypes.Date):
    """Spanner ``DATE``."""

    __visit_name__ = "DATE"


class TIMESTAMP(sqltypes.DateTime):
    """Spanner ``TIMESTAMP``, an absolute point in time.

    Args:
        timezone: ``True`` (default) returns aware UTC datetimes; ``False``
            returns naive datetimes in UTC.
    """

    __visit_name__ = "TIMESTAMP"

    def __init__(self, timezone: bool = True) -> None:
        super().__init__(timezone=timezone)


class JSON(sqltypes.JSON):
    """Spanner ``JSON``."""

    __visit_name__ = "JSON"


class UUID(sqltypes.Uuid[Any]):
    """Spanner native ``UUID``."""

    __visit_name__ = "UUID"


class ARRAY(sqltypes.ARRAY[Any]):
    """Spanner ``ARRAY<T>``. Spanner has no multi-dimensional arrays.

    Args:
        item_type: Element type.
    """

    __visit_name__ = "ARRAY"

    def __init__(self, item_type: TypeEngine[Any] | type[TypeEngine[Any]]) -> None:
        super().__init__(item_type, dimensions=1)


class Vector(sqltypes.TypeEngine[list[float]]):
    """An embedding column: ``ARRAY<FLOAT32>(vector_length=>N)``.

    Values bind from lists, tuples or numpy arrays and load as ``list[float]``.

    Args:
        dimensions: Vector length, required by vector indexes.
        element: ``"FLOAT32"`` (recommended by Spanner for vector indexes) or ``"FLOAT64"``.
    """

    __visit_name__ = "VECTOR"
    cache_ok = True
    # IS [NOT] NULL, and the comparisons SQLAlchemy itself builds on columns
    # (corresponding_column, ORM aliasing). Spanner cannot compare arrays: a
    # query that does fails there, not here.
    operator_classes = OperatorClass.BASE | OperatorClass.COMPARISON

    def __init__(self, dimensions: int, element: str = "FLOAT32") -> None:
        if dimensions < 1:
            raise ValueError("a vector needs at least one dimension")
        element = element.upper()
        if element not in ("FLOAT32", "FLOAT64"):
            raise ValueError("element must be FLOAT32 or FLOAT64")
        self.dimensions = dimensions
        self.element = element

    @property
    def python_type(self) -> type[list[float]]:
        """Vectors load as ``list[float]``."""
        return list

    def get_dbapi_type(self, dbapi: Any) -> Type:
        """Bind as ``ARRAY<FLOAT32>`` or ``ARRAY<FLOAT64>``."""
        element = param_types.FLOAT32 if self.element == "FLOAT32" else param_types.FLOAT64
        return cast(Type, param_types.Array(element))

    def bind_processor(self, dialect: Dialect) -> Any:
        """Convert lists, tuples and numpy arrays to ``list[float]`` and check the length."""

        def process(value: Any) -> Any:
            if value is None:
                return None
            tolist = getattr(value, "tolist", None)
            values = tolist() if callable(tolist) else list(value)
            if len(values) != self.dimensions:
                raise ValueError(
                    f"expected a vector of {self.dimensions} dimensions, got {len(values)}"
                )
            return [float(v) for v in values]

        return process


# ---------------------------------------------------------------------------
# Implementations the dialect adapts generic types to. Each declares the Spanner
# parameter type of its values through get_dbapi_type().


class _Int(sqltypes.BigInteger):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.INT64


class _Float64(sqltypes.Double[float]):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.FLOAT64


class _Float32(sqltypes.Float[float]):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.FLOAT32


class _Numeric(sqltypes.Numeric[Any]):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.NUMERIC


class _String(sqltypes.String):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.STRING


class _Enum(sqltypes.Enum):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.STRING


class _Bytes(sqltypes.LargeBinary):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.BYTES

    def bind_processor(self, dialect: Dialect) -> Any:
        return None

    def result_processor(self, dialect: Dialect, coltype: object) -> Any:
        return None


class _Bool(sqltypes.Boolean):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.BOOL


class _Date(sqltypes.Date):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.DATE


class _DateTime(sqltypes.DateTime):
    """Spanner timestamps are absolute.

    Naive values bind as UTC, and columns declared without ``timezone=True``
    load as naive UTC datetimes.
    """

    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.TIMESTAMP

    def result_processor(self, dialect: Dialect, coltype: object) -> Any:
        if self.timezone:
            return None

        def process(value: Any) -> Any:
            if isinstance(value, dt.datetime) and value.tzinfo is not None:
                aware = value.astimezone(dt.UTC)
                return dt.datetime(
                    aware.year,
                    aware.month,
                    aware.day,
                    aware.hour,
                    aware.minute,
                    aware.second,
                    aware.microsecond,
                )
            return value

        return process


class _JSON(sqltypes.JSON):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.JSON


class _Uuid(sqltypes.Uuid[Any]):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.UUID


class _Array(sqltypes.ARRAY[Any]):
    def get_dbapi_type(self, dbapi: Any) -> Type | None:
        return spanner_param_type(self)


_SCALAR_PARAM_TYPES: dict[type[TypeEngine[Any]], Type] = {
    FLOAT32: param_types.FLOAT32,
    sqltypes.Integer: param_types.INT64,
    sqltypes.Double: param_types.FLOAT64,
    sqltypes.Float: param_types.FLOAT64,
    sqltypes.Numeric: param_types.NUMERIC,
    sqltypes.Enum: param_types.STRING,
    sqltypes.String: param_types.STRING,
    sqltypes.LargeBinary: param_types.BYTES,
    sqltypes.Boolean: param_types.BOOL,
    sqltypes.DateTime: param_types.TIMESTAMP,
    sqltypes.Date: param_types.DATE,
    sqltypes.JSON: param_types.JSON,
    sqltypes.Uuid: param_types.UUID,
}


def spanner_param_type(type_: TypeEngine[Any], postgresql: bool = False) -> Type | None:
    """Return the Spanner parameter type of a SQLAlchemy type.

    Args:
        type_: A SQLAlchemy type, generic or Spanner-specific. Type decorators
            resolve to their implementation type.
        postgresql: Whether the database uses the PostgreSQL dialect, which
            annotates ``NUMERIC`` and ``JSON`` parameters.

    Returns:
        The Spanner type, or ``None`` when it cannot be determined.
    """
    if isinstance(type_, sqltypes.TypeDecorator):
        return spanner_param_type(type_.impl_instance, postgresql)
    if isinstance(type_, Vector):
        return type_.get_dbapi_type(None)
    if isinstance(type_, sqltypes.ARRAY):
        element = spanner_param_type(type_.item_type, postgresql)
        return None if element is None else cast(Type, param_types.Array(element))
    if postgresql and isinstance(type_, sqltypes.REAL):
        return param_types.FLOAT32  # `real` is FLOAT32 on PostgreSQL databases
    for cls in type(type_).__mro__:
        found = _SCALAR_PARAM_TYPES.get(cls)
        if found is not None:
            return postgresql_param_type(found) if postgresql else found
    return None


colspecs: dict[type[TypeEngine[Any]], type[TypeEngine[Any]]] = {
    sqltypes.Integer: _Int,
    sqltypes.Float: _Float64,
    sqltypes.Double: _Float64,
    FLOAT32: _Float32,
    sqltypes.Numeric: _Numeric,
    sqltypes.String: _String,
    sqltypes.Enum: _Enum,
    sqltypes.LargeBinary: _Bytes,
    sqltypes.Boolean: _Bool,
    sqltypes.Date: _Date,
    sqltypes.DateTime: _DateTime,
    sqltypes.JSON: _JSON,
    sqltypes.Uuid: _Uuid,
    sqltypes.ARRAY: _Array,
}
