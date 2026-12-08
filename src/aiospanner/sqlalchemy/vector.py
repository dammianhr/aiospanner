"""Vector distance functions for SQLAlchemy statements.

Exact functions (:class:`cosine_distance`, :class:`euclidean_distance`,
:class:`dot_product`) compute the distance over every row they see: a K-nearest
neighbors (KNN) search orders by one of them and takes a ``LIMIT``. Approximate
functions (:class:`approx_cosine_distance`, :class:`approx_euclidean_distance`,
:class:`approx_dot_product`) use a vector index for an approximate nearest
neighbors (ANN) search, and Spanner accepts them only as the sole ``ORDER BY``
key of a query with a ``LIMIT``, never wrapped in another expression::

    from sqlalchemy import select
    from aiospanner.sqlalchemy import approx_cosine_distance, cosine_distance, force_index

    knn = (
        select(docs.c.id)
        .where(docs.c.embedding.is_not(None))
        .order_by(cosine_distance(docs.c.embedding, query))
        .limit(5)
    )
    ann = force_index(
        select(docs.c.id)
        .where(docs.c.embedding.is_not(None))
        .order_by(
            approx_cosine_distance(docs.c.embedding, query, num_leaves_to_search=10)
        )
        .limit(5),
        docs,
        "docs_by_embedding",
    )

The distance to a ``NULL`` vector is ``NULL``, and GoogleSQL sorts ``NULL``
first in ascending order: filter ``NULL`` vectors out of a KNN search on a
nullable column.

One argument must be an expression of :class:`~aiospanner.sqlalchemy.Vector`
type, or an ``ARRAY`` of floats. The other may be a list, a tuple or a numpy
array: it is bound as a query parameter with the type of the first, so it is
sent as ``ARRAY<FLOAT32>`` or ``ARRAY<FLOAT64>`` like the column, and its
length is checked against the vector's dimensions.

The functions compile for the Spanner dialect only, in both its GoogleSQL
(``COSINE_DISTANCE(...)``) and PostgreSQL (``spanner.cosine_distance(...)``)
forms. ``str()`` of a statement renders the same SQL for debugging; any other dialect raises
:class:`sqlalchemy.exc.CompileError`.
"""

from __future__ import annotations

import decimal
import math
import numbers
from typing import Any, ClassVar

from sqlalchemy import exc, literal
from sqlalchemy import types as sqltypes
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.compiler import SQLCompiler, StrSQLCompiler
from sqlalchemy.sql.elements import BindParameter, ColumnClause, ColumnElement
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.type_api import TypeEngine
from sqlalchemy.sql.visitors import InternalTraversal, iterate

from aiospanner.errors import InvalidVectorQueryError
from aiospanner.sqlalchemy.compiler import _INT64_MAX, quote_string
from aiospanner.sqlalchemy.types import FLOAT64, Vector

__all__ = [
    "approx_cosine_distance",
    "approx_dot_product",
    "approx_euclidean_distance",
    "cosine_distance",
    "dot_product",
    "euclidean_distance",
]


class _VectorFunction(FunctionElement[float]):
    """A Spanner vector function of two vectors, returning ``FLOAT64``."""

    type = FLOAT64()
    inherit_cache = True
    sql_name: ClassVar[str] = ""
    # Cosine distance is undefined for a zero vector; Spanner rejects the query.
    rejects_zero_vector: ClassVar[bool] = False

    def __init__(self, a: Any, b: Any) -> None:
        super().__init__(*self._arguments(a, b))

    def _arguments(self, a: Any, b: Any) -> tuple[ColumnElement[Any], ...]:
        return _vector_arguments(self.sql_name, a, b, zero_ok=not self.rejects_zero_vector)

    def _render_options(self, postgresql: bool = False) -> str:
        return ""


class cosine_distance(_VectorFunction):
    """``COSINE_DISTANCE(a, b)``: exact cosine distance, for KNN searches.

    Args:
        a: A vector expression or value.
        b: A vector expression or value. One of ``a`` and ``b`` must be an
            expression of ``Vector`` or float ``ARRAY`` type.

    Raises:
        aiospanner.InvalidVectorQueryError: If neither argument is a vector
            expression, a value is not a vector of numbers, is all zeros or
            does not match the vector's dimensions, or two ``Vector``
            arguments differ in dimensions or element type.
    """

    name = "cosine_distance"
    sql_name = "COSINE_DISTANCE"
    rejects_zero_vector = True
    inherit_cache = True


class euclidean_distance(_VectorFunction):
    """``EUCLIDEAN_DISTANCE(a, b)``: exact Euclidean distance, for KNN searches.

    Args:
        a: A vector expression or value.
        b: A vector expression or value. One of ``a`` and ``b`` must be an
            expression of ``Vector`` or float ``ARRAY`` type.

    Raises:
        aiospanner.InvalidVectorQueryError: If neither argument is a vector
            expression, a value is not a vector of numbers or does not match
            the vector's dimensions, or two ``Vector`` arguments differ in
            dimensions or element type.
    """

    name = "euclidean_distance"
    sql_name = "EUCLIDEAN_DISTANCE"
    inherit_cache = True


class dot_product(_VectorFunction):
    """``DOT_PRODUCT(a, b)``: exact dot product, for KNN searches.

    A larger dot product means closer vectors: order by it descending.

    Args:
        a: A vector expression or value.
        b: A vector expression or value. One of ``a`` and ``b`` must be an
            expression of ``Vector`` or float ``ARRAY`` type.

    Raises:
        aiospanner.InvalidVectorQueryError: If neither argument is a vector
            expression, a value is not a vector of numbers or does not match
            the vector's dimensions, or two ``Vector`` arguments differ in
            dimensions or element type.
    """

    name = "dot_product"
    sql_name = "DOT_PRODUCT"
    inherit_cache = True


class _ApproxVectorFunction(_VectorFunction):
    """An approximate vector function, served by a vector index."""

    # The options are part of the SQL text, so they must be part of the cache
    # key: two queries that differ only in them cannot share a compiled statement.
    _traverse_internals = [  # noqa: RUF012 - SQLAlchemy reads it as a class attribute
        *_VectorFunction._traverse_internals,
        ("num_leaves_to_search", InternalTraversal.dp_plain_obj),
        ("pct_leaves_to_search", InternalTraversal.dp_plain_obj),
    ]
    inherit_cache = True

    def __init__(
        self,
        a: Any,
        b: Any,
        *,
        num_leaves_to_search: int | None = None,
        pct_leaves_to_search: float | None = None,
    ) -> None:
        if (num_leaves_to_search is None) == (pct_leaves_to_search is None):
            raise InvalidVectorQueryError(
                f"{self.sql_name} needs exactly one search option: "
                "num_leaves_to_search or pct_leaves_to_search"
            )
        self.num_leaves_to_search = (
            None
            if num_leaves_to_search is None
            else _positive_int("num_leaves_to_search", num_leaves_to_search)
        )
        self.pct_leaves_to_search = (
            None if pct_leaves_to_search is None else _percentage(pct_leaves_to_search)
        )
        super().__init__(a, b)

    def _arguments(self, a: Any, b: Any) -> tuple[ColumnElement[Any], ...]:
        arguments = super()._arguments(a, b)
        if not any(_references_column(argument) for argument in arguments):
            raise InvalidVectorQueryError(
                f"{self.sql_name} needs a column of the indexed table as one argument; "
                "it cannot compare two parameters or constants"
            )
        return arguments

    def _render_options(self, postgresql: bool = False) -> str:
        # Both values were validated as numbers, so the JSON text holds no user string.
        if self.num_leaves_to_search is not None:
            options = f'{{"num_leaves_to_search": {int(self.num_leaves_to_search)}}}'
        else:
            options = f'{{"pct_leaves_to_search": {_decimal_text(self.pct_leaves_to_search)}}}'
        if postgresql:
            return f", options => '{options}'::jsonb"
        return f", options => JSON {quote_string(options)}"


class approx_cosine_distance(_ApproxVectorFunction):
    """``APPROX_COSINE_DISTANCE(a, b, options => ...)`` for ANN searches.

    Spanner accepts it only as the sole ``ORDER BY`` key of a query with a
    ``LIMIT``, never wrapped in another expression, and only when a vector
    index with ``distance_type = 'COSINE'`` covers the column. When that
    index filters ``NULL`` vectors, the query must filter them too
    (``WHERE embedding IS NOT NULL``). Spanner requires one search option:
    pass exactly one of ``num_leaves_to_search`` and ``pct_leaves_to_search``.

    Args:
        a: A vector expression or value.
        b: A vector expression or value. One of ``a`` and ``b`` must be an
            expression of ``Vector`` or float ``ARRAY`` type, and one must
            reference a column.
        num_leaves_to_search: How many leaves of the index to search; more
            leaves improve recall and cost more.
        pct_leaves_to_search: The percentage of leaves to search, above 0.0
            and at most 100.0. Indexes created before November 2025 may not
            support it.

    Raises:
        aiospanner.InvalidVectorQueryError: If the arguments are invalid as
            for :class:`cosine_distance`, neither references a column, or the
            search options are not exactly one valid value.
    """

    name = "approx_cosine_distance"
    sql_name = "APPROX_COSINE_DISTANCE"
    rejects_zero_vector = True
    inherit_cache = True


class approx_euclidean_distance(_ApproxVectorFunction):
    """``APPROX_EUCLIDEAN_DISTANCE(a, b, options => ...)`` for ANN searches.

    The same rules as :class:`approx_cosine_distance`, with a vector index of
    ``distance_type = 'EUCLIDEAN'``.

    Args:
        a: A vector expression or value.
        b: A vector expression or value. One of ``a`` and ``b`` must be an
            expression of ``Vector`` or float ``ARRAY`` type, and one must
            reference a column.
        num_leaves_to_search: How many leaves of the index to search.
        pct_leaves_to_search: The percentage of leaves to search, above 0.0
            and at most 100.0.

    Raises:
        aiospanner.InvalidVectorQueryError: If the arguments are invalid as
            for :class:`euclidean_distance`, neither references a column, or
            the search options are not exactly one valid value.
    """

    name = "approx_euclidean_distance"
    sql_name = "APPROX_EUCLIDEAN_DISTANCE"
    inherit_cache = True


class approx_dot_product(_ApproxVectorFunction):
    """``APPROX_DOT_PRODUCT(a, b, options => ...)`` for ANN searches.

    The same rules as :class:`approx_cosine_distance`, with a vector index of
    ``distance_type = 'DOT_PRODUCT'``; order by it descending.

    Args:
        a: A vector expression or value.
        b: A vector expression or value. One of ``a`` and ``b`` must be an
            expression of ``Vector`` or float ``ARRAY`` type, and one must
            reference a column.
        num_leaves_to_search: How many leaves of the index to search.
        pct_leaves_to_search: The percentage of leaves to search, above 0.0
            and at most 100.0.

    Raises:
        aiospanner.InvalidVectorQueryError: If the arguments are invalid as
            for :class:`dot_product`, neither references a column, or the
            search options are not exactly one valid value.
    """

    name = "approx_dot_product"
    sql_name = "APPROX_DOT_PRODUCT"
    inherit_cache = True


def _render(element: _VectorFunction, compiler: SQLCompiler, **kw: Any) -> str:
    arguments = compiler.process(element.clauses, **kw)
    if getattr(compiler.dialect, "database_dialect", None) == "postgresql":
        # PostgreSQL-dialect databases keep the functions in the spanner schema.
        name = f"spanner.{element.sql_name.lower()}"
        return f"{name}({arguments}{element._render_options(postgresql=True)})"
    return f"{element.sql_name}({arguments}{element._render_options()})"


@compiles(_VectorFunction, "spanner")
def _compile_spanner(element: _VectorFunction, compiler: SQLCompiler, **kw: Any) -> str:
    return _render(element, compiler, **kw)


@compiles(_VectorFunction)
def _compile_other(element: _VectorFunction, compiler: SQLCompiler, **kw: Any) -> str:
    # str() of a statement compiles with the string compiler: render the
    # Spanner SQL so statements stay printable; real dialects lack the functions.
    if isinstance(compiler, StrSQLCompiler):
        return _render(element, compiler, **kw)
    raise exc.CompileError(
        f"{element.sql_name} is a Spanner function; the {compiler.dialect.name!r} "
        "dialect cannot compile it"
    )


def _positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _INT64_MAX:
        raise InvalidVectorQueryError(
            f"{name} must be a positive int of at most {_INT64_MAX}, got {value!r}"
        )
    return value


def _percentage(value: Any) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, int | float)
        or not math.isfinite(value)
        or not 0.0 < value <= 100.0
    ):
        raise InvalidVectorQueryError(
            f"pct_leaves_to_search must be a number above 0.0 and at most 100.0, got {value!r}"
        )
    return float(value)


def _decimal_text(value: float | None) -> str:
    """Positional notation with a decimal point: ``10.0``, ``0.0001``, never ``1e-04``."""
    text = format(decimal.Decimal(repr(value)), "f")
    return text if "." in text else text + ".0"


def _references_column(expression: ColumnElement[Any]) -> bool:
    return any(isinstance(element, ColumnClause) for element in iterate(expression))


def _expression(value: Any) -> ColumnElement[Any] | None:
    """Return a SQL expression for ``value``, or ``None`` for a plain Python value."""
    if isinstance(value, ColumnElement):
        return value
    clause_element = getattr(value, "__clause_element__", None)
    if callable(clause_element):
        element = clause_element()
        if isinstance(element, ColumnElement):
            return element
    return None


def _spanner_type(type_: TypeEngine[Any]) -> TypeEngine[Any]:
    """Resolve the type Spanner sees: its ``spanner`` variant, then a decorator's impl."""
    variant = type_._variant_mapping.get("spanner")
    if variant is not None:
        type_ = variant
    if isinstance(type_, sqltypes.TypeDecorator):
        return _spanner_type(type_.impl_instance)
    return type_


def _is_vector(type_: TypeEngine[Any]) -> bool:
    resolved = _spanner_type(type_)
    if isinstance(resolved, Vector):
        return True
    if isinstance(resolved, sqltypes.ARRAY):
        return isinstance(sqltypes.to_instance(resolved.item_type), sqltypes.Float)
    return False


def _not_a_vector(function: str, value: Any) -> InvalidVectorQueryError:
    return InvalidVectorQueryError(
        f"{function} needs a vector, got {type(value).__name__}: pass a list, "
        "a tuple or a numpy array of floats"
    )


def _vector_values(function: str, value: Any) -> list[float]:
    """The elements of a query vector, as floats, from a list, a tuple or a numpy array.

    Every element becomes a ``float``: under a declared ``ARRAY<FLOAT64>`` the
    client would encode an ``int`` or a ``Decimal`` element as a string.
    """
    if value is None or isinstance(value, str | bytes | bytearray | dict):
        raise _not_a_vector(function, value)
    tolist = getattr(value, "tolist", None)
    try:
        values = tolist() if callable(tolist) else list(value)
    except TypeError:
        raise _not_a_vector(function, value) from None
    if not isinstance(values, list):  # a numpy scalar or 0-d array
        raise _not_a_vector(function, value)
    if not values:
        raise InvalidVectorQueryError(f"{function} needs a vector with at least one element")
    floats: list[float] = []
    for position, element in enumerate(values):
        if element is None:
            raise InvalidVectorQueryError(
                f"{function} got a vector with NULL at position {position}; "
                "Spanner rejects NULL elements"
            )
        if isinstance(element, bool) or not isinstance(element, numbers.Real | decimal.Decimal):
            raise InvalidVectorQueryError(
                f"{function} needs numbers, got {type(element).__name__} at position {position}"
            )
        number = float(element)
        if not math.isfinite(number):
            raise InvalidVectorQueryError(
                f"{function} needs finite numbers, got {element!r} at position {position}"
            )
        floats.append(number)
    return floats


def _bind_vector(
    function: str, value: Any, type_: TypeEngine[Any], *, zero_ok: bool
) -> ColumnElement[Any]:
    values = _vector_values(function, value)
    resolved = _spanner_type(type_)
    if isinstance(resolved, Vector) and len(values) != resolved.dimensions:
        raise InvalidVectorQueryError(
            f"{function} compares a vector of {resolved.dimensions} dimensions "
            f"with a value of {len(values)}"
        )
    if not zero_ok and all(element == 0 for element in values):
        raise InvalidVectorQueryError(f"{function} is undefined for a zero vector")
    return literal(values, type_=type_)


def _vector_arguments(
    function: str, a: Any, b: Any, *, zero_ok: bool = True
) -> tuple[ColumnElement[Any], ...]:
    """Coerce both arguments, binding plain values with the vector expression's type."""
    left, right = _expression(a), _expression(b)
    vectors = [e for e in (left, right) if e is not None and _is_vector(e.type)]
    if not vectors:
        raise InvalidVectorQueryError(
            f"{function} needs a Vector (or float ARRAY) column or expression as one "
            "argument, to type the other as ARRAY<FLOAT32> or ARRAY<FLOAT64>; for two "
            "parameters, declare one with bindparam(..., type_=Vector(n))"
        )
    if len(vectors) == 2:
        first, second = (_spanner_type(v.type) for v in vectors)
        if (
            isinstance(first, Vector)
            and isinstance(second, Vector)
            and (first.dimensions, first.element) != (second.dimensions, second.element)
        ):
            raise InvalidVectorQueryError(
                f"{function} compares Vector({first.dimensions}, {first.element!r}) with "
                f"Vector({second.dimensions}, {second.element!r}); both must match"
            )
    vector = vectors[0]
    arguments: list[ColumnElement[Any]] = []
    for value, expression in ((a, left), (b, right)):
        if expression is None:
            arguments.append(_bind_vector(function, value, vector.type, zero_ok=zero_ok))
        elif isinstance(expression, BindParameter) and expression.type._isnull:
            # An untyped bindparam("q") takes the vector's type, as it would
            # on either side of a comparison.
            arguments.append(expression._with_binary_element_type(vector.type))
        else:
            arguments.append(expression)
    return tuple(arguments)
