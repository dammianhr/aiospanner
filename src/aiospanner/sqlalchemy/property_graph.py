"""Property graph definitions and their DDL: ``CREATE PROPERTY GRAPH`` from Python.

A :class:`PropertyGraph` describes which tables are nodes and which are edges,
and what labels and properties they expose. It is registered in its
``MetaData``, so ``create_all()`` creates it after its tables and ``drop_all()``
drops it before them. :class:`CreatePropertyGraph` and
:class:`DropPropertyGraph` run the statements on their own.

The definitions are immutable and hold table and column *names*, so a graph is
valid DDL text whether it was declared with ``Table`` objects or with strings.
A ``str`` is always a name, never SQL; property expressions are SQLAlchemy
expressions, rendered with their values inline like the expressions of an index.

Only the default schema is supported: emulator 1.5.60 rejects a graph in a named
schema, and the reflection of graphs reads the default schema only.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import MetaData, Table, event, exc, inspect, text
from sqlalchemy.engine.default import StrCompileDialect
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import ExecutableDDLElement
from sqlalchemy.sql import ColumnElement, literal_column
from sqlalchemy.sql.visitors import replacement_traverse

from aiospanner.sqlalchemy.compiler import render_literal

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.sql.compiler import DDLCompiler

    from aiospanner.sqlalchemy.graph_reflection import ReflectedElement, ReflectedPropertyGraph

__all__ = [
    "AllColumns",
    "CreatePropertyGraph",
    "DefaultLabel",
    "Described",
    "DropPropertyGraph",
    "EdgeTable",
    "GraphLabel",
    "NoProperties",
    "NodeReference",
    "NodeTable",
    "Properties",
    "PropertyGraph",
    "property_graphs",
]

REGISTRY_KEY = "aiospanner.property_graphs"
"""Where a ``MetaData`` keeps its graphs, in ``MetaData.info``."""

_NameOrColumn = Any  # a column name, or a Column whose name is used


def _name(value: Any, what: str) -> str:
    """The name a ``str`` or a ``Column``/``Table`` stands for."""
    if isinstance(value, str):
        if not value:
            raise exc.ArgumentError(f"{what} must not be empty")
        return value
    name = getattr(value, "name", None)
    if isinstance(name, str) and name:
        return name
    raise exc.ArgumentError(f"{what} must be a name or a Column, got {value!r}")


def _is_table_name(metadata: MetaData, name: str) -> bool:
    """Whether ``metadata`` has a table of that name; Spanner names ignore case."""
    return find_table(metadata, name) is not None


def find_table(metadata: MetaData, name: str) -> Table | None:
    """The table of ``metadata`` with that name; Spanner names ignore case.

    Args:
        metadata: The ``MetaData`` to look in.
        name: The name of the table, in any case.

    Returns:
        The table, preferring an exact match, or ``None`` when there is none.
    """
    found = metadata.tables.get(name)
    if found is not None:
        return found
    wanted = name.lower()
    return next((table for key, table in metadata.tables.items() if key.lower() == wanted), None)


def _names(values: Iterable[_NameOrColumn] | str | None, what: str) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):
        raise exc.ArgumentError(f"{what} must be a sequence of names, not one str: {values!r}")
    return tuple(_name(value, what) for value in values)


# --- properties -----------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class AllColumns:
    """Expose every column of the table as a property (the default).

    Spanner expands ``ALL COLUMNS`` when the graph is defined: a column added
    later is not exposed until the graph is replaced.

    Args:
        except_: Columns left out, as names or ``Column`` objects.
    """

    except_: tuple[str, ...] = ()

    def __init__(self, except_: Iterable[_NameOrColumn] = ()) -> None:
        object.__setattr__(self, "except_", _names(except_, "AllColumns(except_=...)"))


@dataclasses.dataclass(frozen=True)
class NoProperties:
    """Expose no property."""


@dataclasses.dataclass(frozen=True)
class Described:
    """A property with a description, for :class:`Properties`.

    ``Properties(Described("name", "The full name"), shout=Described(expression, "Shouted"))``
    gives the property ``name`` and the derived property ``shout`` an
    ``OPTIONS (description = ...)`` clause. Cloud Spanner accepts it; the emulator
    rejects it.

    Args:
        value: A column name or ``Column`` (positional in ``Properties``), or an
            SQLAlchemy expression (keyword in ``Properties``).
        description: The description, a ``str`` rendered as a literal.

    Raises:
        sqlalchemy.exc.ArgumentError: If the description is not a ``str``.
    """

    value: Any
    description: str

    def __post_init__(self) -> None:
        if not isinstance(self.description, str):
            raise exc.ArgumentError(f"a description must be a str, got {self.description!r}")


@dataclasses.dataclass(frozen=True, eq=False)
class Properties:
    """Expose chosen columns and derived values as properties.

    ``Properties("name", Person.age, shout=func.concat(Person.name, "!"))``
    exposes the columns ``name`` and ``age``, and a property ``shout`` whose
    value is an SQLAlchemy expression. A ``str`` is a column name, never SQL.
    Wrap a property in :class:`Described` to give it a description.

    Args:
        *columns: Column names or ``Column`` objects, or :class:`Described` ones.
        **expressions: Property name and the SQLAlchemy expression that gives it,
            or a :class:`Described` one.

    Raises:
        sqlalchemy.exc.ArgumentError: If nothing is given, an expression is not
            an SQLAlchemy expression, or a name appears twice.
    """

    columns: tuple[str, ...]
    expressions: tuple[tuple[str, ColumnElement[Any]], ...]
    descriptions: tuple[tuple[str, str], ...]

    def __init__(self, /, *columns: _NameOrColumn, **expressions: ColumnElement[Any]) -> None:
        plain = [c.value if isinstance(c, Described) else c for c in columns]
        names = _names(plain, "a property column")
        described = {
            name: c.description
            for name, c in zip(names, columns, strict=True)
            if isinstance(c, Described)
        }
        derived: list[tuple[str, ColumnElement[Any]]] = []
        for key, value in expressions.items():
            if isinstance(value, Described):
                described[key] = value.description
                value = value.value
            if not isinstance(value, ColumnElement):
                raise exc.ArgumentError(
                    f"the property {key!r} must be an SQLAlchemy expression, got {value!r}; "
                    "a str is a column name: pass it positionally"
                )
            derived.append((key, value))
        if not names and not derived:
            raise exc.ArgumentError("Properties() needs a column or an expression")
        every = [*names, *(key for key, _ in derived)]
        if len(set(every)) != len(every):
            raise exc.ArgumentError(f"Properties() names a property twice: {every}")
        object.__setattr__(self, "columns", names)
        object.__setattr__(self, "expressions", tuple(derived))
        object.__setattr__(self, "descriptions", tuple(described.items()))


_PropertiesClause = AllColumns | NoProperties | Properties


@dataclasses.dataclass(frozen=True)
class GraphLabel:
    """A label of an element and the properties it exposes.

    Args:
        name: The label.
        properties: What the label exposes; all columns by default.
    """

    name: str
    properties: _PropertiesClause = AllColumns()

    def __post_init__(self) -> None:
        _name(self.name, "a label")
        _check_properties(self.properties)


@dataclasses.dataclass(frozen=True)
class DefaultLabel:
    """The label named like the element, with the properties it exposes.

    Cloud Spanner accepts ``OPTIONS`` after ``DEFAULT LABEL`` but not after
    ``LABEL name``, so only this label carries a description and synonyms. The
    emulator rejects them.

    Args:
        properties: What the label exposes; all columns by default.
        description: A description of the label, rendered as a ``str`` literal.
        synonyms: Other names for the label, rendered as an array of ``str`` literals.

    Raises:
        sqlalchemy.exc.ArgumentError: If the properties are not a properties clause, the
            description is not a ``str`` or the synonyms are not a sequence of ``str``.
    """

    properties: _PropertiesClause = AllColumns()
    description: str | None = None
    synonyms: Sequence[str] = ()

    def __post_init__(self) -> None:
        _check_properties(self.properties)
        if self.description is not None and not isinstance(self.description, str):
            raise exc.ArgumentError(f"a description must be a str, got {self.description!r}")
        if isinstance(self.synonyms, str) or not all(isinstance(s, str) for s in self.synonyms):
            raise exc.ArgumentError(f"synonyms must be a sequence of str, got {self.synonyms!r}")
        object.__setattr__(self, "synonyms", tuple(self.synonyms))


def _check_properties(value: Any) -> None:
    if not isinstance(value, AllColumns | NoProperties | Properties):
        raise exc.ArgumentError(
            f"expected AllColumns(), NoProperties() or Properties(), got {value!r}"
        )


# --- elements ---------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class NodeReference:
    """The node an edge starts from or ends at.

    Args:
        node: The element name of the node (its alias, or its table name), or
            the :class:`NodeTable`.
        edge_columns: Columns of the edge table that hold the node's key.
        node_columns: Columns of the node table they refer to. Without them,
            the key of the node element is used.
    """

    node: str
    edge_columns: tuple[str, ...]
    node_columns: tuple[str, ...] | None = None

    def __init__(
        self,
        node: str | NodeTable,
        edge_columns: Sequence[_NameOrColumn],
        node_columns: Sequence[_NameOrColumn] | None = None,
    ) -> None:
        object.__setattr__(
            self, "node", node.name if isinstance(node, NodeTable) else _name(node, "a node")
        )
        edges = _names(edge_columns, "a reference's edge column")
        if not edges:
            raise exc.ArgumentError("a node reference needs at least one edge column")
        object.__setattr__(self, "edge_columns", edges)
        nodes = (
            _names(node_columns, "a reference's node column") if node_columns is not None else None
        )
        if nodes is not None and len(nodes) != len(edges):
            raise exc.ArgumentError(
                f"a reference to {self.node!r} has {len(edges)} edge columns "
                f"and {len(nodes)} node columns"
            )
        object.__setattr__(self, "node_columns", nodes)


class _Element:
    """What node and edge tables share: the table, the key, the labels and the properties."""

    kind = ""
    table: Table | None
    table_name: str
    alias: str | None
    key: tuple[str, ...]
    labels: tuple[GraphLabel | DefaultLabel, ...]
    properties: _PropertiesClause | None
    dynamic_label: str | None
    dynamic_properties: str | None

    def _init(
        self,
        table: Table | str,
        key: Sequence[_NameOrColumn] | None,
        alias: str | None,
        labels: Iterable[GraphLabel | DefaultLabel],
        properties: _PropertiesClause | None,
        dynamic_label: _NameOrColumn | None,
        dynamic_properties: _NameOrColumn | None,
    ) -> None:
        if isinstance(table, Table):
            if table.schema is not None:
                raise exc.ArgumentError(
                    f"table {table.fullname!r} is in a named schema: Spanner Graph supports "
                    "the default schema only"
                )
            self.table = table
        else:
            self.table = None
        self.table_name = _name(table, "a graph table")
        self.alias = None if alias is None else _name(alias, "an alias")
        self.key = _names(key, "a key column")
        self.labels = tuple(labels)
        for label in self.labels:
            if not isinstance(label, GraphLabel | DefaultLabel):
                raise exc.ArgumentError(f"expected GraphLabel or DefaultLabel, got {label!r}")
        if properties is not None:
            _check_properties(properties)
        if self.labels and properties is not None:
            raise exc.ArgumentError(
                f"{self.name!r}: give labels, each with its own properties, "
                "or bare properties, not both"
            )
        names = [label.name for label in self.labels if isinstance(label, GraphLabel)]
        if len(set(names)) != len(names):
            raise exc.ArgumentError(f"{self.name!r} has a label twice: {names}")
        if sum(isinstance(label, DefaultLabel) for label in self.labels) > 1:
            raise exc.ArgumentError(f"{self.name!r} has more than one DefaultLabel")
        self.properties = properties
        self.dynamic_label = (
            None if dynamic_label is None else _name(dynamic_label, "a dynamic label")
        )
        self.dynamic_properties = (
            None if dynamic_properties is None else _name(dynamic_properties, "dynamic properties")
        )

    @property
    def name(self) -> str:
        """The element name: the alias, or the table name."""
        return self.alias or self.table_name

    def _tables_of(self) -> tuple[str, ...]:
        return (self.table_name,)

    def _replace_table(self, table: Table) -> Any:
        clone = object.__new__(type(self))
        clone.__dict__.update(self.__dict__)
        clone.table = table
        return clone

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.name!r})"


class NodeTable(_Element):
    """A table whose rows are the nodes of the graph.

    Args:
        table: The ``Table``, or its name.
        key: The columns that identify a node. Omitted, Spanner uses the
            primary key of the table; a view needs one.
        alias: The element name, when one table backs more than one element or
            edges should refer to another name. It is not a label: the default
            label of the element is named like it, but ``(n:Label)`` in GQL
            matches labels only.
        labels: :class:`GraphLabel` and :class:`DefaultLabel` objects.
        properties: Bare properties, when there are no labels:
            :class:`AllColumns`, :class:`NoProperties` or :class:`Properties`.
        dynamic_label: A ``STRING`` column that holds the label of each row. A table
            with a dynamic label must be the only node table (or the only edge table)
            of the graph: Spanner rejects it next to others, and so does ``PropertyGraph``.
        dynamic_properties: A ``JSON`` column that holds more properties.

    Raises:
        sqlalchemy.exc.ArgumentError: If labels and bare properties are both
            given, a label repeats, or a name is not valid.
    """

    kind = "NODE"

    def __init__(
        self,
        table: Table | str,
        *,
        key: Sequence[_NameOrColumn] | None = None,
        alias: str | None = None,
        labels: Iterable[GraphLabel | DefaultLabel] = (),
        properties: _PropertiesClause | None = None,
        dynamic_label: _NameOrColumn | None = None,
        dynamic_properties: _NameOrColumn | None = None,
    ) -> None:
        self._init(table, key, alias, labels, properties, dynamic_label, dynamic_properties)


class EdgeTable(_Element):
    """A table whose rows are the edges of the graph.

    Takes the arguments of :class:`NodeTable`, and:

    Args:
        source: The :class:`NodeReference` of the node the edge starts from.
        destination: The :class:`NodeReference` of the node it ends at.

    Raises:
        sqlalchemy.exc.ArgumentError: As :class:`NodeTable`, or if a reference
            is not a :class:`NodeReference`.
    """

    kind = "EDGE"
    source: NodeReference
    destination: NodeReference

    def __init__(
        self,
        table: Table | str,
        *,
        source: NodeReference,
        destination: NodeReference,
        key: Sequence[_NameOrColumn] | None = None,
        alias: str | None = None,
        labels: Iterable[GraphLabel | DefaultLabel] = (),
        properties: _PropertiesClause | None = None,
        dynamic_label: _NameOrColumn | None = None,
        dynamic_properties: _NameOrColumn | None = None,
    ) -> None:
        for reference in (source, destination):
            if not isinstance(reference, NodeReference):
                raise exc.ArgumentError(f"expected a NodeReference, got {reference!r}")
        self.source = source
        self.destination = destination
        self._init(table, key, alias, labels, properties, dynamic_label, dynamic_properties)


# --- the graph ----------------------------------------------------------------


class PropertyGraph:
    """A property graph over tables of one ``MetaData``.

    Creating the object registers it in ``metadata``: ``metadata.create_all()``
    creates it after its tables and ``metadata.drop_all()`` drops it before
    them. See :func:`property_graphs`.

    Args:
        name: The graph name. It must not be the name of a table.
        metadata: The ``MetaData`` that registers the graph.
        node_tables: The :class:`NodeTable` elements; at least one.
        edge_tables: The :class:`EdgeTable` elements.
        validate_element_key_uniqueness: The graph option of that name; Spanner
            defaults to true.
        allow_view_with_volatile_column: The graph option of that name; Spanner
            defaults to false.

    Raises:
        sqlalchemy.exc.ArgumentError: If the name is a table's or a graph's of
            this metadata, there is no node table, two elements share a name, an
            edge refers to a node the graph does not declare, or more than one
            node table (or edge table) has a dynamic label.
    """

    def __init__(
        self,
        name: str,
        metadata: MetaData,
        node_tables: Iterable[NodeTable],
        edge_tables: Iterable[EdgeTable] = (),
        *,
        validate_element_key_uniqueness: bool | None = None,
        allow_view_with_volatile_column: bool | None = None,
    ) -> None:
        self.name = _name(name, "a graph name")
        self.metadata = metadata
        self.node_tables = tuple(node_tables)
        self.edge_tables = tuple(edge_tables)
        self.validate_element_key_uniqueness = validate_element_key_uniqueness
        self.allow_view_with_volatile_column = allow_view_with_volatile_column
        self._validate()
        registry = metadata.info.setdefault(REGISTRY_KEY, {})
        if any(known.lower() == self.name.lower() for known in registry):
            raise exc.ArgumentError(
                f"the property graph {self.name!r} is already in this MetaData "
                "(graph names ignore case)"
            )
        registry[self.name] = self

    def _validate(self) -> None:
        if not self.node_tables:
            raise exc.ArgumentError(f"{self.name!r}: a property graph needs a node table")
        if _is_table_name(self.metadata, self.name):
            raise exc.ArgumentError(
                f"the property graph {self.name!r} has the name of a table; "
                "graphs and tables share one namespace in Spanner, and names ignore case"
            )
        for table in self.node_tables:
            if not isinstance(table, NodeTable):
                raise exc.ArgumentError(f"node_tables takes NodeTable objects, got {table!r}")
        for edge in self.edge_tables:
            if not isinstance(edge, EdgeTable):
                raise exc.ArgumentError(f"edge_tables takes EdgeTable objects, got {edge!r}")
        names = [element.name.lower() for element in self.elements]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise exc.ArgumentError(
                f"{self.name!r}: element names must be unique, but {duplicates} repeat; "
                "give each element of a table its own alias"
            )
        nodes = {node.name for node in self.node_tables}
        lowered = {node.lower() for node in nodes}
        for edge in self.edge_tables:
            for role, reference in (("source", edge.source), ("destination", edge.destination)):
                if reference.node.lower() not in lowered:
                    raise exc.ArgumentError(
                        f"{self.name!r}: the {role} of {edge.name!r} refers to "
                        f"{reference.node!r}, which is not a node table (nodes: {sorted(nodes)})"
                    )
        for kind, group in (("node", self.node_tables), ("edge", self.edge_tables)):
            if any(element.dynamic_label is not None for element in group) and len(group) > 1:
                raise exc.ArgumentError(
                    f"{self.name!r}: a {kind} table with a dynamic label must be the only "
                    f"{kind} table of the graph (Spanner does not allow it next to others)"
                )

    @property
    def elements(self) -> tuple[NodeTable | EdgeTable, ...]:
        """The node tables, then the edge tables."""
        return (*self.node_tables, *self.edge_tables)

    @property
    def table_names(self) -> frozenset[str]:
        """The names of the tables the graph reads."""
        return frozenset(element.table_name for element in self.elements)

    @classmethod
    def from_reflected(
        cls,
        reflected: ReflectedPropertyGraph,
        metadata: MetaData | None = None,
        *,
        name: str | None = None,
    ) -> PropertyGraph:
        """Rebuild a definition from what ``get_property_graph()`` reflected.

        The result creates a graph with the same labels, properties, keys and
        edges, but is not always written as the original was:

        * Every element gets explicit labels with explicit property lists:
          ``ALL COLUMNS`` was expanded when the graph was created, and a default
          label is a label named like the element.
        * Cloud Spanner reports an alias as the element ``name``, and it is used when it
          differs from the table. The emulator does not report it: the alias is then
          recovered from the names the edges use for their nodes, or from a label
          named like it. An element
          that nothing refers to gets its table name, or the table name with a
          number when a table backs several elements. When the references cannot
          be matched to node tables with certainty, rebuilding raises rather than
          guess which node an edge ends at.
        * The graph options that differ from Spanner's defaults, the description and
          synonyms of a default label and the description of a property are rebuilt
          when the database reports them (Cloud Spanner does, the emulator does not).
        * Derived property expressions are Spanner's text, wrapped in
          ``literal_column()``.

        Args:
            reflected: A graph from ``get_property_graph()``.
            metadata: The ``MetaData`` to register the graph in; tables it holds
                are used, other tables are named. A new one by default.
            name: A name for the graph other than the reflected one.

        Returns:
            The graph, registered in ``metadata``.

        Raises:
            sqlalchemy.exc.ArgumentError: If an edge's node references cannot be
                matched to node tables, or the definition is not valid.
        """
        metadata = MetaData() if metadata is None else metadata
        return _rebuild(reflected, metadata, name)

    def to_metadata(self, metadata: MetaData, *, name: str | None = None) -> PropertyGraph:
        """Copy the graph into another ``MetaData``, over that metadata's tables.

        ``Table.to_metadata()`` copies one table and nothing else, and
        ``MetaData`` has no such method, so copy the tables first and then the
        graphs. Tables are found by name; property expressions are moved onto
        the columns of the copied tables.

        Args:
            metadata: The target ``MetaData``; it must hold every table the
                graph uses.
            name: A new name for the copy.

        Returns:
            The new graph, registered in ``metadata``.

        Raises:
            sqlalchemy.exc.ArgumentError: If a table is missing from ``metadata``.
        """
        missing = sorted(n for n in self.table_names if find_table(metadata, n) is None)
        if missing:
            raise exc.ArgumentError(f"to_metadata(): the tables {missing} are not in the target")
        nodes = [_retarget(element, metadata) for element in self.node_tables]
        edges = [_retarget(element, metadata) for element in self.edge_tables]
        return PropertyGraph(
            self.name if name is None else name,
            metadata,
            nodes,
            edges,
            validate_element_key_uniqueness=self.validate_element_key_uniqueness,
            allow_view_with_volatile_column=self.allow_view_with_volatile_column,
        )

    def __repr__(self) -> str:
        return f"PropertyGraph({self.name!r})"


def _retarget(element: Any, metadata: MetaData) -> Any:
    table = find_table(metadata, element.table_name)
    assert table is not None  # to_metadata() checked that every table is there
    clone = element._replace_table(table)

    def move(clause: _PropertiesClause | None) -> _PropertiesClause | None:
        if not isinstance(clause, Properties):
            return clause
        expressions = {key: _move_columns(value, metadata) for key, value in clause.expressions}
        return Properties(*clause.columns, **expressions)

    clone.properties = move(element.properties)
    clone.labels = tuple(
        dataclasses.replace(label, properties=move(label.properties)) for label in element.labels
    )
    return clone


def _move_columns(expression: ColumnElement[Any], metadata: MetaData) -> ColumnElement[Any]:
    def replace(element: Any, **kw: Any) -> Any:
        table = getattr(element, "table", None)
        if (
            getattr(element, "is_column_element", False)
            and isinstance(table, Table)
            and table.name in metadata.tables
            and element.name in metadata.tables[table.name].c
        ):
            return metadata.tables[table.name].c[element.name]
        return None

    return replacement_traverse(expression, {}, replace)  # type: ignore[no-any-return]


def property_graphs(metadata: MetaData) -> dict[str, PropertyGraph]:
    """The property graphs registered in a ``MetaData``.

    Args:
        metadata: The ``MetaData``.

    Returns:
        A copy of the registry: graph name to :class:`PropertyGraph`.
    """
    return dict(metadata.info.get(REGISTRY_KEY, {}))


# --- DDL ------------------------------------------------------------------------


class CreatePropertyGraph(ExecutableDDLElement):
    """``CREATE [OR REPLACE] PROPERTY GRAPH [IF NOT EXISTS]``.

    Execute it with a connection, or ``metadata.create_all()`` runs it for the
    graphs of the metadata. A PostgreSQL-dialect database has no property
    graphs: compiling for one raises ``CompileError``.

    Args:
        graph: The graph.
        or_replace: Replace a graph that exists (Spanner has no ``ALTER``).
        if_not_exists: Do nothing when the graph exists.

    Raises:
        sqlalchemy.exc.ArgumentError: If both flags are set, or the graph has
            the name of a table of its ``MetaData``.
    """

    __visit_name__ = "create_property_graph"
    inherit_cache = False

    def __init__(
        self, graph: PropertyGraph, *, or_replace: bool = False, if_not_exists: bool = False
    ) -> None:
        if or_replace and if_not_exists:
            raise exc.ArgumentError("or_replace and if_not_exists cannot be used together")
        if _is_table_name(graph.metadata, graph.name):
            raise exc.ArgumentError(f"the property graph {graph.name!r} has the name of a table")
        self.graph = graph
        self.or_replace = or_replace
        self.if_not_exists = if_not_exists


class DropPropertyGraph(ExecutableDDLElement):
    """``DROP PROPERTY GRAPH [IF EXISTS]``.

    Args:
        graph: The graph, or its name.
        if_exists: Do nothing when the graph does not exist.
    """

    __visit_name__ = "drop_property_graph"
    inherit_cache = False

    def __init__(self, graph: PropertyGraph | str, *, if_exists: bool = False) -> None:
        self.name = graph.name if isinstance(graph, PropertyGraph) else _name(graph, "a graph name")
        self.if_exists = if_exists


def _check_dialect(compiler: DDLCompiler, what: str) -> None:
    dialect = compiler.dialect
    if isinstance(dialect, StrCompileDialect):
        return  # str(statement): print the Spanner text
    if getattr(dialect, "database_dialect", None) == "postgresql":
        raise exc.CompileError(
            f"{what}: Spanner Graph is not available in PostgreSQL-dialect databases"
        )
    if getattr(dialect, "name", None) != "spanner":
        raise exc.CompileError(
            f"{what} is Spanner DDL; the {dialect.name!r} dialect cannot compile it"
        )


@compiles(CreatePropertyGraph)
def _compile_create(element: CreatePropertyGraph, compiler: DDLCompiler, **kw: Any) -> str:
    graph = element.graph
    _check_dialect(compiler, "CREATE PROPERTY GRAPH")
    quote = compiler.preparer.quote
    text = "CREATE "
    if element.or_replace:
        text += "OR REPLACE "
    text += "PROPERTY GRAPH "
    if element.if_not_exists:
        text += "IF NOT EXISTS "
    text += quote(graph.name)
    text += " NODE TABLES (" + ", ".join(_element(e, compiler) for e in graph.node_tables) + ")"
    if graph.edge_tables:
        text += " EDGE TABLES (" + ", ".join(_element(e, compiler) for e in graph.edge_tables) + ")"
    options = [
        f"{key} = {'true' if value else 'false'}"
        for key, value in (
            ("validate_element_key_uniqueness", graph.validate_element_key_uniqueness),
            ("allow_view_with_volatile_column", graph.allow_view_with_volatile_column),
        )
        if value is not None
    ]
    if options:
        text += " OPTIONS (" + ", ".join(options) + ")"
    return text


@compiles(DropPropertyGraph)
def _compile_drop(element: DropPropertyGraph, compiler: DDLCompiler, **kw: Any) -> str:
    _check_dialect(compiler, "DROP PROPERTY GRAPH")
    exists = "IF EXISTS " if element.if_exists else ""
    return f"DROP PROPERTY GRAPH {exists}{compiler.preparer.quote(element.name)}"


def _columns(compiler: DDLCompiler, names: Iterable[str]) -> str:
    return "(" + ", ".join(compiler.preparer.quote(name) for name in names) + ")"


def _element(element: NodeTable | EdgeTable, compiler: DDLCompiler) -> str:
    quote = compiler.preparer.quote
    parts = [quote(element.table_name)]
    if element.alias is not None:
        parts.append(f"AS {quote(element.alias)}")
    if element.key:
        parts.append(f"KEY {_columns(compiler, element.key)}")
    if isinstance(element, EdgeTable):
        parts.append(_reference("SOURCE", element.source, compiler))
        parts.append(_reference("DESTINATION", element.destination, compiler))
    for label in element.labels:
        parts.append(_label(label, compiler))
    if element.properties is not None:
        parts.append(_properties(element.properties, compiler, bare=True))
    if element.dynamic_label is not None:
        parts.append(f"DYNAMIC LABEL ({quote(element.dynamic_label)})")
    if element.dynamic_properties is not None:
        parts.append(f"DYNAMIC PROPERTIES ({quote(element.dynamic_properties)})")
    return " ".join(parts)


def _reference(role: str, reference: NodeReference, compiler: DDLCompiler) -> str:
    text = f"{role} KEY {_columns(compiler, reference.edge_columns)} REFERENCES "
    text += compiler.preparer.quote(reference.node)
    if reference.node_columns is not None:
        text += " " + _columns(compiler, reference.node_columns)
    return text


def _label(label: GraphLabel | DefaultLabel, compiler: DDLCompiler) -> str:
    head = (
        "DEFAULT LABEL"
        if isinstance(label, DefaultLabel)
        else f"LABEL {compiler.preparer.quote(label.name)}"
    )
    if isinstance(label, DefaultLabel):
        options = _options(
            [
                ("description", label.description),
                ("synonyms", list(label.synonyms) if label.synonyms else None),
            ]
        )
        if options:
            head += " " + options
    properties = _properties(label.properties, compiler, bare=False)
    return f"{head} {properties}" if properties else head


def _options(pairs: Iterable[tuple[str, Any]]) -> str:
    """``OPTIONS (name = literal, ...)`` for the options that are set; empty for none."""
    items = [f"{name} = {render_literal(value)}" for name, value in pairs if value is not None]
    return f"OPTIONS ({', '.join(items)})" if items else ""


def _properties(clause: _PropertiesClause, compiler: DDLCompiler, *, bare: bool) -> str:
    """The properties clause; empty for the default, unless it is bare."""
    quote = compiler.preparer.quote
    if isinstance(clause, NoProperties):
        return "NO PROPERTIES"
    if isinstance(clause, AllColumns):
        if not clause.except_:
            return "PROPERTIES ALL COLUMNS" if bare else ""
        return f"PROPERTIES ALL COLUMNS EXCEPT {_columns(compiler, clause.except_)}"
    descriptions = dict(clause.descriptions)

    def described(item: str, name: str) -> str:
        options = _options([("description", descriptions.get(name))])
        return f"{item} {options}" if options else item

    items = [described(quote(name), name) for name in clause.columns]
    for key, expression in clause.expressions:
        rendered = compiler.sql_compiler.process(
            expression, include_table=False, literal_binds=True
        )
        items.append(described(f"{rendered} AS {quote(key)}", key))
    return f"PROPERTIES ({', '.join(items)})"


# --- MetaData hooks ------------------------------------------------------------------


def _is_spanner(connection: Any) -> bool:
    """Whether ``connection`` is a Spanner connection, to either database dialect."""
    return getattr(getattr(connection, "dialect", None), "name", None) == "spanner"


@event.listens_for(MetaData, "after_create")
def _create_graphs_after_the_tables(metadata: MetaData, connection: Connection, **kw: Any) -> None:
    """Create the graphs of a ``MetaData`` after ``create_all()`` creates its tables.

    ``tables`` is the collection ``create_all()`` is about to create, already
    filtered by ``checkfirst``, so a graph is created when:

    * all its tables are in the collection: in the same DDL batch, after them;
    * some are not and ``checkfirst`` is set: when they all exist already, which
      takes one ``has_table`` per missing table and so one extra DDL batch;
    * some are not and ``checkfirst`` is not set: never, the tables are not there.

    A graph that exists is left alone when ``checkfirst`` is set: it is looked up and no
    DDL is sent for it, so ``create_all()`` at start-up starts no schema update. The
    statement is ``IF NOT EXISTS`` anyway. Connections to other dialects are skipped.

    Args:
        metadata: The ``MetaData`` being created.
        connection: The connection that runs the DDL.
        **kw: ``tables`` and ``checkfirst``, among other event arguments.
    """
    graphs = metadata.info.get(REGISTRY_KEY)
    if not graphs or not _is_spanner(connection):
        return
    checkfirst = bool(kw.get("checkfirst", True))
    being_created = {table.name.lower() for table in kw.get("tables", ())}
    for name in sorted(graphs):
        graph: PropertyGraph = graphs[name]
        missing = {n for n in graph.table_names if n.lower() not in being_created}
        if missing:
            if not checkfirst:
                continue
            # A graph that exists needs no DDL: asking costs one query, creating it a schema update.
            if cast(Any, connection.dialect).has_property_graph(connection, name):
                continue
            inspector = inspect(connection)
            actual = [getattr(find_table(metadata, n), "name", n) for n in sorted(missing)]
            if not all(inspector.has_table(table) for table in actual):
                continue
        connection.execute(CreatePropertyGraph(graph, if_not_exists=checkfirst))


@event.listens_for(MetaData, "before_drop")
def _drop_graphs_before_the_tables(metadata: MetaData, connection: Connection, **kw: Any) -> None:
    """Drop the graphs that use the tables ``drop_all()`` is about to drop.

    Spanner refuses ``DROP TABLE`` for a table a graph uses, and the emulator
    aborts. The drop is ``IF EXISTS``, in the same DDL batch and before the
    tables. Connections to other dialects are skipped, and so are those to a
    PostgreSQL-dialect database, which has no graphs.

    Args:
        metadata: The ``MetaData`` being dropped.
        connection: The connection that runs the DDL.
        **kw: ``tables``, among other event arguments.
    """
    graphs = metadata.info.get(REGISTRY_KEY)
    if not graphs or not _is_spanner(connection):
        return
    if getattr(connection.dialect, "database_dialect", None) == "postgresql":
        return  # no graph can exist there, and a teardown has nothing to drop
    dropping = {table.name.lower() for table in kw.get("tables", ())}
    for name in sorted(graphs):
        if {n.lower() for n in graphs[name].table_names} & dropping:
            connection.execute(DropPropertyGraph(graphs[name], if_exists=True))


@event.listens_for(Table, "before_drop")
def _refuse_to_drop_a_table_a_graph_uses(table: Table, connection: Any, **kw: Any) -> None:
    """Refuse a lone ``table.drop()`` of a table that a registered graph uses.

    ``metadata.drop_all()`` drops its graphs first and sets ``_is_metadata_operation``,
    so it is not checked here. A lone ``Table.drop()`` cannot drop a graph on its
    own: Cloud Spanner rejects the statement and the emulator aborts, so the
    graph is looked up and the drop refused before any DDL is sent.

    Args:
        table: The table about to be dropped.
        connection: The connection that runs the drop.
        **kw: Other event arguments.

    Raises:
        sqlalchemy.exc.InvalidRequestError: If a registered graph that exists uses the table.
    """
    if kw.get("_is_metadata_operation") or not _is_spanner(connection):
        return
    if getattr(connection.dialect, "database_dialect", None) == "postgresql":
        return
    for name, graph in sorted(table.metadata.info.get(REGISTRY_KEY, {}).items()):
        if table.name.lower() not in {n.lower() for n in graph.table_names}:
            continue
        # Cloud Spanner rejects INFORMATION_SCHEMA queries in a read-write transaction,
        # so the lookup runs as a single-use read, as the reflection queries do.
        found = connection.execute(
            text(
                "SELECT 1 FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS "
                "WHERE PROPERTY_GRAPH_SCHEMA = '' "
                "AND LOWER(PROPERTY_GRAPH_NAME) = LOWER(:name)"
            ).execution_options(single_use_read=True),
            {"name": name},
        ).first()
        if found is not None:
            raise exc.InvalidRequestError(
                f"cannot drop the table {table.name!r}: the property graph {name!r} uses it. "
                f"Run DropPropertyGraph({name!r}) first, or metadata.drop_all(), "
                "which drops the graphs before the tables"
            )


# --- rebuilding from reflection ---------------------------------------------------------


def _rebuild(
    reflected: ReflectedPropertyGraph, metadata: MetaData, name: str | None
) -> PropertyGraph:
    node_names = _node_names(reflected)
    used = set(node_names)
    label_properties = {label["name"]: label["properties"] for label in reflected["labels"]}
    label_options = {label["name"]: label.get("options", {}) for label in reflected["labels"]}

    def table_of(table: str) -> Table | str:
        return metadata.tables.get(table, table)

    nodes = [
        NodeTable(
            table_of(element["table"]),
            key=element["key"] or None,
            alias=None if node_names[index] == element["table"] else node_names[index],
            labels=_labels(element, node_names[index], label_properties, label_options),
            dynamic_label=element["dynamic_label"],
            dynamic_properties=element["dynamic_properties"],
        )
        for index, element in enumerate(reflected["node_tables"])
    ]
    edges = []
    for element in reflected["edge_tables"]:
        reported = element["name"]
        edge_name = (
            reported
            if reported.lower() != element["table"].lower() and reported not in used
            else _unused(element["table"], used)
        )
        used.add(edge_name)
        source, destination = element.get("source"), element.get("destination")
        if source is None or destination is None:
            raise exc.ArgumentError(
                f"the edge table {element['table']!r} does not say which nodes it connects"
            )
        edges.append(
            EdgeTable(
                table_of(element["table"]),
                key=element["key"] or None,
                alias=None if edge_name == element["table"] else edge_name,
                source=NodeReference(
                    source["node"], source["edge_columns"], source["node_columns"]
                ),
                destination=NodeReference(
                    destination["node"],
                    destination["edge_columns"],
                    destination["node_columns"],
                ),
                labels=_labels(element, edge_name, label_properties, label_options),
                dynamic_label=element["dynamic_label"],
                dynamic_properties=element["dynamic_properties"],
            )
        )
    graph_options = reflected.get("options", {})
    options: dict[str, bool] = {
        option: graph_options[option]
        for option, default in (
            ("validate_element_key_uniqueness", True),
            ("allow_view_with_volatile_column", False),
        )
        # A value that is the default is left out, so the DDL is the one a user would write.
        if isinstance(graph_options.get(option), bool) and graph_options[option] != default
    }
    return PropertyGraph(name or reflected["name"], metadata, nodes, edges, **options)


def _unused(name: str, used: set[str]) -> str:
    candidate, number = name, 1
    while candidate in used:
        number += 1
        candidate = f"{name}_{number}"
    return candidate


def _node_names(reflected: ReflectedPropertyGraph) -> list[str]:
    """The element name of each node table, in order.

    A database may report the alias as the element's ``name``; the emulator reports the
    table. Without it the names that edges use for their nodes are the only trace of an
    alias. A reference is matched to the node table of that name, else to the node
    with a label of that name (a default label is named like the element), else,
    when one reference and one node are left, to each other.
    """
    nodes = reflected["node_tables"]
    references: list[str] = []
    for edge in reflected["edge_tables"]:
        for ends in (edge.get("source"), edge.get("destination")):
            if ends is not None and ends["node"] not in references:
                references.append(ends["node"])

    # A name that differs from the table is the alias, when the database reports it.
    assigned: dict[int, str] = {
        index: node["name"]
        for index, node in enumerate(nodes)
        if node["name"].lower() != node["table"].lower()
    }

    def taken() -> set[str]:
        return {name.lower() for name in assigned.values()}

    def match(reference: str, by_table: bool) -> list[int]:
        wanted = reference.lower()
        return [
            index
            for index, node in enumerate(nodes)
            if index not in assigned
            and (
                (node["table"].lower() == wanted)
                if by_table
                else (wanted in {label.lower() for label in node["labels"]})
            )
        ]

    # Spanner names ignore case: a reference may spell a table another way. A node found by
    # its table keeps the table's own spelling, so it needs no alias.
    for by_table in (True, False):
        for reference in references:
            if reference.lower() in taken():
                continue
            found = match(reference, by_table)
            if len(found) == 1:
                assigned[found[0]] = nodes[found[0]]["table"] if by_table else reference
    left_references = [r for r in references if r.lower() not in taken()]
    left_nodes = [index for index in range(len(nodes)) if index not in assigned]
    if left_references:
        if len(left_references) != 1 or len(left_nodes) != 1:
            raise exc.ArgumentError(
                f"cannot rebuild {reflected['name']!r}: the database does not report aliases, and "
                f"the edges' references {left_references} cannot be matched to the node tables "
                f"{[nodes[index]['table'] for index in left_nodes]} with certainty"
            )
        assigned[left_nodes[0]] = left_references[0]
    used = set(assigned.values())
    names = []
    for index, node in enumerate(nodes):
        if index not in assigned:
            assigned[index] = _unused(node["table"], used)
            used.add(assigned[index])
        names.append(assigned[index])
    return names


def _labels(
    element: ReflectedElement,
    name: str,
    label_properties: dict[str, list[str]],
    label_options: dict[str, dict[str, Any]],
) -> list[GraphLabel | DefaultLabel]:
    expressions = {p["name"]: p["expression"] for p in element["properties"]}
    descriptions = {
        p["name"]: p["options"]["description"]
        for p in element["properties"]
        if isinstance(p.get("options", {}).get("description"), str)
    }
    labels: list[GraphLabel | DefaultLabel] = []
    for label in element["labels"]:
        names = label_properties.get(label, [])
        clause: NoProperties | Properties = NoProperties()
        if names:
            columns: list[Any] = []
            derived: dict[str, Any] = {}
            for property_name in names:
                expression = expressions.get(property_name, property_name)
                description = descriptions.get(property_name)
                plain = expression in (property_name, f"`{property_name}`")
                value: Any = property_name if plain else literal_column(expression)
                if description is not None:
                    value = Described(value, description)
                if plain:
                    columns.append(value)
                else:
                    derived[property_name] = value
            clause = Properties(*columns, **derived)
        options = label_options.get(label, {})
        description = options.get("description")
        synonyms = options.get("synonyms")
        # Cloud Spanner takes OPTIONS only after DEFAULT LABEL, the label named like the element.
        if label.lower() == name.lower() and (
            isinstance(description, str) or isinstance(synonyms, list)
        ):
            labels.append(
                DefaultLabel(
                    clause,
                    description=description if isinstance(description, str) else None,
                    synonyms=[s for s in synonyms if isinstance(s, str)]
                    if isinstance(synonyms, list)
                    else (),
                )
            )
        else:
            labels.append(GraphLabel(label, clause))
    return labels
