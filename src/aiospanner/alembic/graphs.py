"""Comparing the property graphs of the metadata with the database's, for Alembic.

Spanner reports a graph in a different shape than it is declared: ``ALL COLUMNS`` is
expanded, a default key is the primary key, an alias is not compared (ADR-0006). Both sides
are therefore reduced to one *signature*: for every element its table, key, labels,
properties with their expressions, dynamic columns and the nodes an edge connects,
in a stable order and with the case of names ignored. Two graphs with the same
signature mean the same thing to Spanner, whatever they were written like.

The signature of a declared graph also feeds :func:`explicit_graph`, the snapshot a
migration records: every label and property spelled out, so a column added to a
table later does not change what the migration did.

This module imports nothing of Alembic, so the guards of
:class:`~aiospanner.alembic.impl.SpannerImpl` can use it.
"""

from __future__ import annotations

import dataclasses
import keyword
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from sqlalchemy import MetaData, Table, exc
from sqlalchemy.sql import literal_column

from aiospanner.dbapi._statements import _googlesql_segments
from aiospanner.sqlalchemy.graph_reflection import ReflectedElement, ReflectedPropertyGraph
from aiospanner.sqlalchemy.property_graph import (
    AllColumns,
    DefaultLabel,
    Described,
    EdgeTable,
    GraphLabel,
    NodeReference,
    NodeTable,
    NoProperties,
    Properties,
    PropertyGraph,
    find_table,
)

__all__ = [
    "GraphSignatureError",
    "columns_used",
    "declared_signature",
    "explicit_graph",
    "previous_graph",
    "python_name",
    "reflected_signature",
    "tables_used",
    "uses_of",
]

_TOKEN = re.compile(r"`([^`]+)`|([A-Za-z_][A-Za-z0-9_]*)")

_LABEL_OPTIONS = ("description", "synonyms")
"""The label options a ``DefaultLabel`` can carry, the ones that take part in a comparison."""
_PROPERTY_OPTIONS = ("description",)
"""The property options a ``Described`` property can carry."""

_Options = tuple[tuple[str, tuple[tuple[str, Any], ...]], ...]

_GRAPH_OPTIONS = {"validate_element_key_uniqueness": True, "allow_view_with_volatile_column": False}
"""The graph options a ``PropertyGraph`` can set, with the value Spanner uses when one is not."""


class GraphSignatureError(Exception):
    """A declared graph cannot be compared: a table it reads is not in its metadata."""


@dataclasses.dataclass(frozen=True)
class ElementSignature:
    """One node or edge table, in the form Spanner reports.

    ``labels`` are ``(label, ((property, expression), ...))`` pairs; the properties of a
    label are those of this element. ``name`` is the element name (its alias or table).
    It is not compared: the emulator reports the table and Cloud Spanner the alias.
    """

    kind: str
    table: str
    name: str
    key: tuple[str, ...]
    labels: tuple[tuple[str, tuple[tuple[str, str], ...]], ...]
    dynamic_label: str | None
    dynamic_properties: str | None
    source: tuple[str, tuple[str, ...], tuple[str, ...]] | None
    destination: tuple[str, tuple[str, ...], tuple[str, ...]] | None
    label_options: _Options = ()
    """``(label, ((option, value), ...))`` pairs, names in lower case, for the labels that
    have options: ``description`` and ``synonyms``."""
    property_options: _Options = ()
    """``(property, ((option, value), ...))`` pairs, names in lower case: ``description``."""

    @property
    def properties(self) -> dict[str, str]:
        """Every property of the element and its expression."""
        return {name: expression for _, props in self.labels for name, expression in props}

    def comparable(self) -> tuple[Any, ...]:
        """The element reduced to what two descriptions must agree on."""
        return (
            self.kind,
            self.table.lower(),
            tuple(k.lower() for k in self.key),
            tuple(sorted(label.lower() for label, _ in self.labels)),
            tuple(sorted((n.lower(), _expression(e)) for n, e in self.properties.items())),
            _lower(self.dynamic_label),
            _lower(self.dynamic_properties),
            _reference(self.source),
            _reference(self.destination),
            self.label_options,
            self.property_options,
        )


@dataclasses.dataclass(frozen=True)
class GraphSignature:
    """A graph: its elements and, per label, the properties the label exposes."""

    name: str
    elements: tuple[ElementSignature, ...]
    options: tuple[tuple[str, bool], ...] | None = None
    """The graph options with their defaults filled in, or ``None`` when a database does not
    report them (the emulator). A signature without options matches whatever the other has."""

    @property
    def labels(self) -> dict[str, tuple[str, ...]]:
        """Label to the sorted names of its properties, over every element."""
        found: dict[str, set[str]] = {}
        for element in self.elements:
            for label, props in element.labels:
                found.setdefault(label.lower(), set()).update(n.lower() for n, _ in props)
        return {label: tuple(sorted(names)) for label, names in sorted(found.items())}

    def comparable(self) -> tuple[Any, ...]:
        """The graph reduced to what two descriptions must agree on."""
        return (
            tuple(sorted(e.comparable() for e in self.elements)),
            tuple(self.labels.items()),
        )

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, GraphSignature)
            and self.comparable() == other.comparable()
            and (self.options is None or other.options is None or self.options == other.options)
        )

    def __hash__(self) -> int:
        return hash(self.comparable())


def _lower(value: str | None) -> str | None:
    return None if value is None else value.lower()


def _options(owner: str, values: Mapping[str, Any], known: Sequence[str]) -> _Options:
    """``(owner, options)`` as a one-item tuple, or nothing when no known option is set."""
    items = tuple(
        (name, tuple(value) if isinstance(value, list | tuple) else value)
        for name, value in sorted(values.items())
        if name in known and value not in (None, (), [])
    )
    return ((owner.lower(), items),) if items else ()


def _reference(
    value: tuple[str, tuple[str, ...], tuple[str, ...]] | None,
) -> tuple[Any, ...] | None:
    if value is None:
        return None
    node, edge_columns, node_columns = value
    return (
        node.lower(),
        tuple(c.lower() for c in edge_columns),
        tuple(c.lower() for c in node_columns),
    )


def _expression(text: str) -> str:
    """An expression reduced for comparison.

    Spanner returns an expression as written: only the case of keywords and functions
    and the spacing can differ from what SQLAlchemy renders. The GoogleSQL lexer of the
    DB-API cuts the text: string literals of every form are kept as they are, comments
    go, and the rest, quoted identifiers included, is lower-cased and loses its spaces
    and backticks.
    """
    parts: list[str] = []
    for piece, is_literal in _googlesql_segments(text):
        if not is_literal or piece.startswith("`"):
            parts.append(_squeeze(piece))
        elif piece.startswith(("--", "#", "/*")):
            continue
        else:
            parts.append(piece)
    value = "".join(parts)
    while value.startswith("(") and value.endswith(")") and _encloses(value):
        value = value[1:-1]
    return value


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text.replace("`", "")).lower()


def _encloses(value: str) -> bool:
    """Whether the first parenthesis closes at the end: ``(a + b)`` and not ``(a) + (b)``."""
    depth = 0
    for index, char in enumerate(value):
        depth += (char == "(") - (char == ")")
        if depth == 0 and index < len(value) - 1:
            return False
    return True


# --- the signature of a graph as Spanner reports it ------------------------------------


def reflected_signature(reflected: ReflectedPropertyGraph) -> GraphSignature:
    """The signature of a graph as ``get_property_graph()`` reflected it.

    Args:
        reflected: A reflected graph.

    Returns:
        Its signature.
    """
    by_label = {label["name"]: label["properties"] for label in reflected["labels"]}
    options = {label["name"]: label.get("options", {}) for label in reflected["labels"]}
    reported = reflected.get("options")
    return GraphSignature(
        reflected["name"],
        tuple(
            _reflected_element(element, by_label, options)
            for element in (*reflected["node_tables"], *reflected["edge_tables"])
        ),
        None
        if reported is None
        else tuple(
            (name, value if isinstance(value, bool) else default)
            for name, default in _GRAPH_OPTIONS.items()
            for value in [reported.get(name, default)]
        ),
    )


def _reflected_element(
    element: ReflectedElement,
    by_label: Mapping[str, Sequence[str]],
    label_options: Mapping[str, Mapping[str, Any]],
) -> ElementSignature:
    expressions = {p["name"]: p["expression"] for p in element["properties"]}
    labels = tuple(
        (
            label,
            tuple(
                (name, expressions.get(name, name))
                for name in by_label.get(label, ())
                if name in expressions
            ),
        )
        for label in element["labels"]
    )
    reflected_label_options = tuple(
        found
        for label in element["labels"]
        for found in _options(label, label_options.get(label, {}), _LABEL_OPTIONS)
    )
    reflected_property_options = tuple(
        found
        for p in element["properties"]
        for found in _options(p["name"], p.get("options", {}), _PROPERTY_OPTIONS)
    )
    source = element.get("source")
    destination = element.get("destination")
    return ElementSignature(
        kind=element["kind"],
        table=element["table"],
        name=element["name"],
        key=tuple(element["key"]),
        labels=labels,
        dynamic_label=element["dynamic_label"],
        dynamic_properties=element["dynamic_properties"],
        source=None
        if source is None
        else (source["node"], tuple(source["edge_columns"]), tuple(source["node_columns"])),
        destination=None
        if destination is None
        else (
            destination["node"],
            tuple(destination["edge_columns"]),
            tuple(destination["node_columns"]),
        ),
        label_options=tuple(sorted(reflected_label_options)),
        property_options=tuple(sorted(reflected_property_options)),
    )


# --- the signature of a declared graph -------------------------------------------------


def declared_signature(graph: PropertyGraph) -> GraphSignature:
    """The signature a declared graph will have once Spanner has created it.

    Args:
        graph: A graph of the metadata.

    Returns:
        Its signature, with ``ALL COLUMNS`` expanded and the keys filled in.

    Raises:
        GraphSignatureError: If a table of the graph is not in its metadata, so its
            columns and key cannot be known.
    """
    tables = {element.name: _table(graph, element) for element in graph.elements}
    keys = {
        element.name: tuple(element.key or (c.name for c in tables[element.name].primary_key))
        for element in graph.elements
    }

    # Spanner does not tell node names apart by case, and neither does PropertyGraph: a
    # reference spelled "person" reaches the node "Person".
    names = {element.name.lower(): element.name for element in graph.elements}

    def reference(value: NodeReference) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        node = names[value.node.lower()]
        node_columns = value.node_columns if value.node_columns is not None else keys[node]
        return node, value.edge_columns, tuple(node_columns)

    elements = []
    for element in graph.elements:
        table = tables[element.name]
        label_options, property_options = _declared_options(element)
        source = destination = None
        if isinstance(element, EdgeTable):
            source, destination = reference(element.source), reference(element.destination)
        elements.append(
            ElementSignature(
                kind=element.kind,
                table=element.table_name,
                name=element.name,
                key=keys[element.name],
                labels=tuple(_declared_labels(element, table)),
                dynamic_label=element.dynamic_label,
                dynamic_properties=element.dynamic_properties,
                source=source,
                destination=destination,
                label_options=label_options,
                property_options=property_options,
            )
        )
    declared: dict[str, bool | None] = {
        "validate_element_key_uniqueness": graph.validate_element_key_uniqueness,
        "allow_view_with_volatile_column": graph.allow_view_with_volatile_column,
    }
    options: list[tuple[str, bool]] = []
    for option, default in _GRAPH_OPTIONS.items():
        value = declared[option]
        options.append((option, default if value is None else value))
    return GraphSignature(graph.name, tuple(elements), tuple(options))


def _declared_options(element: NodeTable | EdgeTable) -> tuple[_Options, _Options]:
    """The label and property options a declared element carries."""
    labels: list[Any] = []
    clauses: list[Any] = []
    for label in element.labels:
        clauses.append(label.properties)
        if isinstance(label, DefaultLabel):
            labels.extend(
                _options(
                    element.name,
                    {"description": label.description, "synonyms": label.synonyms},
                    _LABEL_OPTIONS,
                )
            )
    if element.properties is not None:
        clauses.append(element.properties)
    described: dict[str, str] = {}
    for clause in clauses:
        if isinstance(clause, Properties):
            described.update({name.lower(): text for name, text in clause.descriptions})
    properties = [
        found
        for name, text in described.items()
        for found in _options(name, {"description": text}, _PROPERTY_OPTIONS)
    ]
    return tuple(sorted(labels)), tuple(sorted(properties))


def _table(graph: PropertyGraph, element: NodeTable | EdgeTable) -> Table:
    table = element.table
    if table is None:
        table = find_table(graph.metadata, element.table_name)
    if table is None:
        raise GraphSignatureError(
            f"the property graph {graph.name!r} reads the table {element.table_name!r}, "
            "which is not in its MetaData: its columns cannot be compared"
        )
    return table


def _declared_labels(
    element: NodeTable | EdgeTable, table: Table
) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
    labels = list(element.labels)
    if not labels:
        labels = [
            DefaultLabel(element.properties if element.properties is not None else AllColumns())
        ]
    found = []
    for label in labels:
        name = label.name if isinstance(label, GraphLabel) else element.name
        found.append((name, tuple(_declared_properties(label.properties, table))))
    return found


def _declared_properties(
    clause: AllColumns | NoProperties | Properties, table: Table
) -> list[tuple[str, str]]:
    if isinstance(clause, NoProperties):
        return []
    if isinstance(clause, AllColumns):
        left_out = {name.lower() for name in clause.except_}
        return [(c.name, c.name) for c in table.columns if c.name.lower() not in left_out]
    properties = [(name, name) for name in clause.columns]
    for name, expression in clause.expressions:
        properties.append((name, _render(expression)))
    return properties


def _render(expression: Any) -> str:
    from aiospanner.sqlalchemy import SpannerDialect

    return str(
        expression.compile(
            dialect=SpannerDialect(), compile_kwargs={"literal_binds": True, "include_table": False}
        )
    )


# --- what a migration records ---------------------------------------------------------------


def explicit_graph(graph: PropertyGraph) -> PropertyGraph:
    """A copy of a declared graph with nothing implicit, in a ``MetaData`` of its own.

    Keys, node columns, labels and properties are spelled out and tables are named, so
    the copy means what the declaration means *now*, whatever the tables gain later.
    Aliases and options are kept.

    Args:
        graph: A graph of the metadata.

    Returns:
        The explicit copy.

    Raises:
        GraphSignatureError: If a table of the graph is not in its metadata.
    """
    signature = declared_signature(graph)
    nodes: list[NodeTable] = []
    edges: list[EdgeTable] = []
    for element in signature.elements:
        label_options = dict(element.label_options)
        property_options = {name: dict(items) for name, items in element.property_options}
        common: dict[str, Any] = {
            "key": list(element.key),
            "alias": None if element.name == element.table else element.name,
            "labels": [
                _explicit_label(
                    label,
                    props,
                    dict(label_options.get(label.lower(), ()))
                    if label.lower() == element.name.lower()
                    else {},
                    property_options,
                )
                for label, props in element.labels
            ],
            "dynamic_label": element.dynamic_label,
            "dynamic_properties": element.dynamic_properties,
        }
        if element.kind == "NODE":
            nodes.append(NodeTable(element.table, **common))
        else:
            if element.source is None or element.destination is None:  # pragma: no cover
                raise GraphSignatureError(f"the edge {element.name!r} has no source or destination")
            edges.append(
                EdgeTable(
                    element.table,
                    source=NodeReference(*element.source),
                    destination=NodeReference(*element.destination),
                    **common,
                )
            )
    return PropertyGraph(
        graph.name,
        MetaData(),
        nodes,
        edges,
        validate_element_key_uniqueness=graph.validate_element_key_uniqueness,
        allow_view_with_volatile_column=graph.allow_view_with_volatile_column,
    )


def _explicit_label(
    label: str,
    properties: Iterable[tuple[str, str]],
    options: Mapping[str, Any],
    property_options: Mapping[str, Mapping[str, Any]],
) -> GraphLabel | DefaultLabel:
    columns: list[Any] = []
    derived: dict[str, Any] = {}
    for name, expression in properties:
        description = property_options.get(name.lower(), {}).get("description")

        def described(value: Any, description: str | None = description) -> Any:
            return value if description is None else Described(value, description)

        if _squeeze(expression) == _squeeze(name):
            columns.append(described(name))
        else:
            derived[name] = described(literal_column(expression))
    clause: NoProperties | Properties = (
        Properties(*columns, **derived) if columns or derived else NoProperties()
    )
    if options:
        # Only a default label takes OPTIONS, and it is the label named like its element.
        return DefaultLabel(
            clause, description=options.get("description"), synonyms=options.get("synonyms", ())
        )
    return GraphLabel(label, clause)


def previous_graph(reflected: ReflectedPropertyGraph) -> PropertyGraph | None:
    """Rebuild a reflected graph for the downgrade of a migration, or ``None``.

    Args:
        reflected: A reflected graph.

    Returns:
        The graph, in a ``MetaData`` of its own; ``None`` when the references of its edges
        cannot be matched to its node tables (see ``PropertyGraph.from_reflected``).
    """
    try:
        return PropertyGraph.from_reflected(reflected, MetaData())
    except exc.ArgumentError:
        return None


# --- what a graph uses ----------------------------------------------------------------------


def tables_used(reflected: ReflectedPropertyGraph) -> set[str]:
    """The tables a reflected graph reads, lower-cased."""
    return {
        element["table"].lower()
        for element in (*reflected["node_tables"], *reflected["edge_tables"])
    }


def columns_used(reflected: ReflectedPropertyGraph, table: str) -> set[str] | None:
    """The columns of ``table`` that a reflected graph depends on.

    A column is used when it is a key column, a column of a reference, a dynamic column or
    appears in a property expression. ``ALL COLUMNS`` was expanded, so it counts here.
    The search over expressions is by name and errs on the side of "used".

    Args:
        reflected: A reflected graph.
        table: The table; its case does not matter.

    Returns:
        The lower-cased column names, or ``None`` when the graph does not read the table.
    """
    wanted = table.lower()
    nodes = reflected["node_tables"]
    on_table = [e for e in (*nodes, *reflected["edge_tables"]) if e["table"].lower() == wanted]
    if not on_table:
        return None
    used: set[str] = set()
    for element in on_table:
        used.update(c.lower() for c in element["key"])
        for dynamic in (element["dynamic_label"], element["dynamic_properties"]):
            if dynamic:
                used.update(_names_in(dynamic))
        for prop in element["properties"]:
            used.update(_names_in(prop["expression"]))
        for end in (element.get("source"), element.get("destination")):
            if end is not None:
                used.update(c.lower() for c in end["edge_columns"])
    node_tables = {n["table"].lower() for n in nodes}
    node_labels = {label.lower() for n in nodes for label in n["labels"]}
    labels_here = {
        label.lower() for n in nodes if n["table"].lower() == wanted for label in n["labels"]
    }
    for edge in reflected["edge_tables"]:
        for end in (edge.get("source"), edge.get("destination")):
            if end is None:
                continue
            node = end["node"].lower()
            # An alias is not reported: a reference that matches no table and no label may be
            # the node of this table.
            unresolved = node not in node_tables and node not in node_labels
            if node == wanted or node in labels_here or unresolved:
                used.update(c.lower() for c in end["node_columns"])
    return used


def _names_in(expression: str) -> set[str]:
    return {(quoted or bare).lower() for quoted, bare in _TOKEN.findall(expression)}


def uses_of(
    graphs: Iterable[ReflectedPropertyGraph], table: str, column: str | None = None
) -> list[str]:
    """The names of the graphs that use a table, or one column of it.

    Args:
        graphs: Reflected graphs.
        table: The table; its case does not matter.
        column: A column of the table, or ``None`` for the table as a whole.

    Returns:
        The graph names, in the order given.
    """
    found = []
    for graph in graphs:
        used = columns_used(graph, table)
        if used is None:
            continue
        if column is None or column.lower() in used:
            found.append(graph["name"])
    return found


def python_name(name: str) -> bool:
    """Whether ``name`` can be a keyword argument in rendered code.

    Python reads names in NFKC form, so ``"ﬁx"`` would become the keyword ``fix``, and
    ``__debug__`` cannot be assigned or passed by name.

    Args:
        name: A property name.

    Returns:
        ``True`` when ``name`` is written as it is in ``Properties(name=...)``.
    """
    return (
        name.isidentifier()
        and not keyword.iskeyword(name)
        and name != "__debug__"
        and name == unicodedata.normalize("NFKC", name)
    )
