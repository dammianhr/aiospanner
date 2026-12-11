"""Spanner Graph queries: GQL statements and ``GRAPH_TABLE`` in a ``FROM`` clause.

GQL stays text. :func:`gql` turns it into a plain SQLAlchemy ``text()`` that the
dialect sends unchanged, and :func:`graph_table` wraps a ``MATCH ... RETURN``
body in ``GRAPH_TABLE(...)`` so it can join with tables. Neither builds the
pattern for you: the GQL follows Google's syntax.

Plain ``text()`` cannot carry GQL, because SQLAlchemy reads every ``:word`` as a
bind parameter and GQL is full of colons: in ``(:Person)-[:Owns]->(a:Account)``
it would find the parameters ``Person``, ``Owns`` and ``Account``.
"""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy import exc, func, text
from sqlalchemy.sql.elements import ColumnClause, TextClause
from sqlalchemy.sql.selectable import TableValuedAlias

from aiospanner.dbapi._statements import find_parameters
from aiospanner.sqlalchemy.compiler import SpannerIdentifierPreparer
from aiospanner.sqlalchemy.property_graph import PropertyGraph

__all__ = [
    "GraphEdgeJSON",
    "GraphElementJSON",
    "GraphNodeJSON",
    "gql",
    "graph_table",
    "quote_identifier",
]


class GraphNodeJSON(TypedDict):
    """A node as ``SAFE_TO_JSON(node)`` returns it.

    Only the properties the graph declares for the node are present.
    ``element_definition_name`` names the node table of the graph that the node comes
    from; Cloud Spanner returns it and the emulator does not.
    """

    identifier: str
    kind: Literal["node"]
    labels: list[str]
    properties: dict[str, Any]
    element_definition_name: NotRequired[str]


class GraphEdgeJSON(TypedDict):
    """An edge as ``SAFE_TO_JSON(edge)`` returns it.

    ``element_definition_name`` is the one of :class:`GraphNodeJSON`.
    """

    identifier: str
    kind: Literal["edge"]
    labels: list[str]
    properties: dict[str, Any]
    element_definition_name: NotRequired[str]
    source_node_identifier: str
    destination_node_identifier: str


GraphElementJSON = GraphNodeJSON | GraphEdgeJSON
"""A node or an edge as ``SAFE_TO_JSON`` returns it; a path is a list of them."""


_preparer: SpannerIdentifierPreparer | None = None


def quote_identifier(name: str) -> str:
    """Quote a GoogleSQL identifier with backticks, always.

    The dialect's own preparer quotes only reserved or unusual names, and needs a
    dialect to be at hand. A graph statement is often built before there is one,
    and a label or a property chosen at run time cannot be a parameter, so this
    quotes every name the same way. Backslashes, backticks and control
    characters inside the name are escaped.

    Args:
        name: The identifier, as it is stored.

    Returns:
        The identifier in backticks.

    Raises:
        ValueError: If the name is empty.
    """
    if not name:
        raise ValueError("an identifier must not be empty")
    global _preparer
    if _preparer is None:
        from aiospanner.sqlalchemy.dialect import SpannerDialect

        _preparer = SpannerIdentifierPreparer(SpannerDialect())
    return _preparer.quote_identifier(name)


def gql(text_: str, /, **params: Any) -> TextClause:
    """Build a statement from GQL (or any GoogleSQL) text.

    Write the text as Spanner expects it, with ``@name`` parameters: ``(:Person)``
    and ``{id: @id}`` need no escaping. The result is a ``text()``, so
    ``.bindparams()``, ``.columns()``, ``Session.execute()`` and
    ``select(Model).from_statement()`` work as they do for any text statement.
    Its ``.text`` shows the escaped form SQLAlchemy reads, not the original.

    Every ``:`` that does not start a parameter is escaped, in code, in literals
    and in comments, because SQLAlchemy would read ``' :foo'`` as a bind too.
    A colon that touches a parameter, as in ``{id:@id}``, gets a space after it
    (``{id: @id}``): that is the one way the SQL sent differs from the text.
    Parameters inside literals and comments, statement hints (``@{...}``) and
    system variables (``@@name``) are left alone.

    Args:
        text_: The statement. A parameter is ``@name`` or ``@`name```.
        **params: Values for the parameters, bound with the type their Python
            type implies: ``int``, ``float``, ``str``, ``bool``, ``bytes`` and
            the date and time types. A ``list`` or a ``dict`` stays untyped and
            Spanner receives the type of its elements; give a ``FLOAT32``
            vector or a JSON value a type with ``.bindparams(bindparam(name,
            type_=...))``.

    Returns:
        The statement.

    Raises:
        sqlalchemy.exc.ArgumentError: If a parameter name is not a plain
            identifier, or a value is given for a parameter the text does not
            have.
    """
    converted, found = _to_text(text_)
    statement = text(converted)
    _check_parameters(statement, found, text_)
    if params:
        statement = statement.bindparams(**params)
    return statement


def graph_table(
    graph: str | PropertyGraph,
    body: str | TextClause,
    *columns: ColumnClause[Any],
    name: str = "gt",
    schema: str | None = None,
) -> TableValuedAlias:
    """Build ``GRAPH_TABLE(graph MATCH ... RETURN ...) AS name`` for a ``FROM`` clause.

    The ``RETURN`` of the body must give a scalar for each column you declare:
    a graph element cannot be returned (use ``SAFE_TO_JSON(n)`` and declare it as
    JSON). Bind parameters are given as for any statement, with ``.params()`` on
    the enclosing ``select()``, or in the body when it is a :func:`gql` statement
    with typed ``bindparam()`` objects.

    Args:
        graph: The name of the property graph, or the :class:`PropertyGraph`.
            The name is quoted with backticks.
        body: The ``MATCH ... RETURN ...`` text, or a :func:`gql` statement.
        *columns: The columns the ``RETURN`` produces, as ``column(name, type)``.
        name: The alias of the table-valued expression.
        schema: The schema of the graph, if it is not the default one.

    Returns:
        A table-valued alias; its columns are ``alias.c.<name>``.

    Raises:
        sqlalchemy.exc.ArgumentError: If no column is given, the body is neither
            a ``str`` nor a ``text()`` (``gql(...).columns()`` is a ``TextualSelect``:
            pass the columns here), or it has parameters that cannot be bound.
        ValueError: If the graph name or the schema is empty.
    """
    if not columns:
        raise exc.ArgumentError("graph_table() needs at least one column: column(name, type)")
    qualified = quote_identifier(graph.name if isinstance(graph, PropertyGraph) else graph)
    if schema is not None:
        qualified = f"{quote_identifier(schema)}.{qualified}"
    if isinstance(body, TextClause):
        statement = text(_escape_colons(qualified) + " " + body.text).bindparams(
            *body.compile().binds.values()
        )
    elif isinstance(body, str):
        statement = gql(f"{qualified} {body}")
    else:
        raise exc.ArgumentError(
            f"graph_table() takes the body as a str or a gql() statement, "
            f"got {type(body).__name__}: declare the columns with column(name, type), "
            "not with .columns()"
        )
    return func.GRAPH_TABLE(statement).table_valued(*columns).alias(name)


def _escape_colons(fragment: str) -> str:
    return fragment.replace(":", "\\:")


def _to_text(sql: str) -> tuple[str, list[str]]:
    """Rewrite GoogleSQL for ``text()``; return it with the parameter names found."""
    pieces: list[str] = []
    names: list[str] = []
    last = ""
    position = 0
    for start, end, name in find_parameters(sql):
        if not _is_bind_name(name):
            raise exc.ArgumentError(
                f"the parameter {sql[start:end]} cannot be bound: SQLAlchemy names parameters "
                "with letters, digits and underscores"
            )
        before = _escape_colons(sql[position:start])
        if before:
            last = before[-1]
        if last == ":" or last == "\\" or last.isalnum() or last == "_":
            # A bind is found only when no colon, word character or backslash precedes it.
            before += " "
        pieces.append(before)
        pieces.append(f":{name}")
        last = name[-1]
        names.append(name)
        position = end
    pieces.append(_escape_colons(sql[position:]))
    return "".join(pieces), names


def _is_bind_name(name: str) -> bool:
    return name.isascii() and name.replace("_", "a").isalnum() and not name[0].isdigit()


def _check_parameters(statement: TextClause, found: list[str], original: str) -> None:
    """Fail when SQLAlchemy reads other parameters than the lexer did."""
    bound = set(statement.compile().binds)
    if bound != set(found):
        raise exc.ArgumentError(
            f"gql() found the parameters {sorted(set(found))} but SQLAlchemy reads "
            f"{sorted(bound)} in {original!r}"
        )
