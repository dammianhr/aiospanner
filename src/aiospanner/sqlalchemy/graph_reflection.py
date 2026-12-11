"""What Spanner reports about a property graph, in a stable and comparable form.

``INFORMATION_SCHEMA.PROPERTY_GRAPHS`` holds one JSON document per graph.
:func:`parse_property_graph` turns it into a :class:`ReflectedPropertyGraph`, a
plain ``dict`` that tests and migrations can compare. The JSON has quirks
(ADR-0006), and the parser absorbs them:

* ``name`` of an element is its *table* on the emulator: ``AS alias`` is not reported
  there, although the reference describes ``name`` as the element's name. The alias
  survives as the name an edge uses for a node, and as the name of a default label.
  :class:`ReflectedElement` keeps ``name``, so a database that reports the alias gives
  it back (not verified on Cloud).
* The order of elements, labels and properties changes between reads. The parser
  sorts them. Key columns and the columns of a node reference keep the order of
  the DDL, because that order is part of their meaning.
* ``ALL COLUMNS`` comes back expanded, and ``NO PROPERTIES`` leaves keys out.
* The emulator does not report graph, label or property options.
  Cloud Spanner reports them as ``{"name", "type", "value"}`` entries whose value is the
  SQL literal, such as ``'People'`` or ``['human', 'user']``. :func:`parse_property_graph`
  decodes the ones with a simple literal and keeps the text of the others.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Literal, NotRequired, TypedDict

from sqlalchemy.exc import NoSuchTableError

__all__ = [
    "NoSuchPropertyGraphError",
    "ReflectedElement",
    "ReflectedLabel",
    "ReflectedNodeReference",
    "ReflectedProperty",
    "ReflectedPropertyGraph",
    "parse_property_graph",
]


class NoSuchPropertyGraphError(NoSuchTableError):
    """The database has no property graph of that name."""


class ReflectedNodeReference(TypedDict):
    """The node an edge starts from or ends at."""

    node: str
    """The name the edge uses for the node: its alias, or its table name."""
    edge_columns: list[str]
    node_columns: list[str]


class ReflectedProperty(TypedDict):
    """A property of an element and the SQL that gives its value."""

    name: str
    expression: str
    """The expression as Spanner stores it: the column name for a plain column."""
    options: NotRequired[dict[str, Any]]
    """The options of the property, such as ``description``; absent when there are none."""


class ReflectedElement(TypedDict):
    """A node table or an edge table of a graph."""

    kind: Literal["NODE", "EDGE"]
    table: str
    """The base table."""
    name: str
    """The element name Spanner reports (``name`` in the JSON). The reference describes it
    as the name of the element table, which is the alias; emulator 1.5.60 returns the base
    table instead, so a name that differs from ``table`` is an alias and an equal one says
    nothing. Edges name their nodes by this name."""
    key: list[str]
    labels: list[str]
    """The labels of the element, sorted. A default label is listed by name."""
    properties: list[ReflectedProperty]
    """The properties of the element, sorted by name."""
    dynamic_label: str | None
    dynamic_properties: str | None
    source: NotRequired[ReflectedNodeReference]
    destination: NotRequired[ReflectedNodeReference]


class ReflectedLabel(TypedDict):
    """A label and the properties it exposes."""

    name: str
    properties: list[str]
    """Sorted; empty for ``NO PROPERTIES``."""
    options: NotRequired[dict[str, Any]]
    """The options of the label (``description``, ``synonyms``); absent when there are none."""


class ReflectedPropertyGraph(TypedDict):
    """A property graph as Spanner reports it."""

    name: str
    node_tables: list[ReflectedElement]
    """Sorted by table and labels."""
    edge_tables: list[ReflectedElement]
    labels: list[ReflectedLabel]
    """Sorted by name."""
    property_types: dict[str, str]
    """The Spanner type of each property name, such as ``STRING`` or ``INT64``."""
    options: NotRequired[dict[str, Any]]
    """The graph options, such as ``validate_element_key_uniqueness``, with the defaults
    Cloud Spanner fills in; absent when the database reports none, as the emulator does."""


def parse_property_graph(name: str, metadata: Mapping[str, Any] | str) -> ReflectedPropertyGraph:
    """Parse ``PROPERTY_GRAPH_METADATA_JSON`` into a comparable description.

    Args:
        name: The graph name.
        metadata: The JSON document, decoded (both backends decode it) or as text.

    Returns:
        The graph with every list in a stable order.

    Raises:
        ValueError: If the document is not a property graph description.
    """
    document: Any = json.loads(metadata) if isinstance(metadata, str) else metadata
    if not isinstance(document, Mapping) or not isinstance(document.get("nodeTables"), list):
        raise ValueError(f"the metadata of the property graph {name!r} has no nodeTables")
    nodes = sorted(
        (_element(raw) for raw in document["nodeTables"]), key=lambda e: (e["table"], e["labels"])
    )
    edges = sorted(
        (_element(raw) for raw in document.get("edgeTables", [])),
        key=lambda e: (e["table"], e["labels"]),
    )
    labels = sorted(
        (_label(raw) for raw in document.get("labels", [])),
        key=lambda label: label["name"],
    )
    types = {
        declaration["name"]: str(declaration["type"])
        for declaration in document.get("propertyDeclarations", [])
    }
    graph = ReflectedPropertyGraph(
        name=name,
        node_tables=nodes,
        edge_tables=edges,
        labels=labels,
        property_types=dict(sorted(types.items())),
    )
    options = _options(document)
    if options:
        graph["options"] = options
    return graph


def _label(raw: Mapping[str, Any]) -> ReflectedLabel:
    label = ReflectedLabel(
        name=raw["name"], properties=sorted(raw.get("propertyDeclarationNames", []))
    )
    options = _options(raw)
    if options:
        label["options"] = options
    return label


def _property(definition: Mapping[str, Any]) -> ReflectedProperty:
    reflected = ReflectedProperty(
        name=definition["propertyDeclarationName"],
        expression=definition["valueExpressionSql"],
    )
    options = _options(definition)
    if options:
        reflected["options"] = options
    return reflected


def _options(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The ``options`` of a label or a property definition, by name, sorted."""
    found = {
        option["name"]: _option_value(str(option.get("value", "")))
        for option in raw.get("options") or []
    }
    return dict(sorted(found.items()))


def _option_value(text: str) -> Any:
    """Decode an option value that is a string, a boolean or an array of them.

    Only the forms Cloud Spanner was seen to write are read; any other, or one that does not
    parse, comes back as the text Spanner reported.
    """
    try:
        value, rest = _read_literal(text.strip())
    except ValueError:
        return text
    return value if not rest.strip() else text


def _read_literal(text: str) -> tuple[Any, str]:
    if not text:
        raise ValueError("empty literal")
    if text[0] == "'":
        # Cloud Spanner writes a string between single quotes, doubles a quote inside it and
        # leaves everything else as it is: a backslash, a newline or a tab is not escaped.
        index = 1
        out: list[str] = []
        while index < len(text):
            char = text[index]
            if char == "'":
                if text[index + 1 : index + 2] == "'":
                    out.append("'")
                    index += 2
                    continue
                return "".join(out), text[index + 1 :]
            out.append(char)
            index += 1
        raise ValueError("unterminated string")
    if text[0] == "[":
        items: list[Any] = []
        rest = text[1:].lstrip()
        while not rest.startswith("]"):
            value, rest = _read_literal(rest)
            items.append(value)
            rest = rest.lstrip()
            if rest.startswith(","):
                rest = rest[1:].lstrip()
            elif not rest.startswith("]"):
                raise ValueError("unterminated array")
        return items, rest[1:]
    for word, value in (("TRUE", True), ("FALSE", False)):
        if text[: len(word)].upper() == word and not text[len(word) :][:1].isalnum():
            return value, text[len(word) :]
    raise ValueError("unsupported literal")


def _element(raw: Mapping[str, Any]) -> ReflectedElement:
    properties = sorted(
        (_property(definition) for definition in raw.get("propertyDefinitions", [])),
        key=lambda p: p["name"],
    )
    element = ReflectedElement(
        kind=raw["kind"],
        table=raw["baseTableName"],
        name=raw.get("name") or raw["baseTableName"],
        key=list(raw.get("keyColumns", [])),
        labels=sorted(raw.get("labelNames", [])),
        properties=properties,
        dynamic_label=raw.get("dynamicLabelExpr") or None,
        dynamic_properties=raw.get("dynamicPropertyExpr") or None,
    )
    for json_key, key in (("sourceNodeTable", "source"), ("destinationNodeTable", "destination")):
        reference = raw.get(json_key)
        if reference:
            element[key] = ReflectedNodeReference(  # type: ignore[literal-required]
                node=reference["nodeTableName"],
                edge_columns=list(reference.get("edgeTableColumns", [])),
                node_columns=list(reference.get("nodeTableColumns", [])),
            )
    return element
