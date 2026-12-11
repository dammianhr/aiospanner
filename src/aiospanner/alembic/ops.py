"""``op.create_property_graph()`` and ``op.drop_property_graph()``.

Importing :mod:`aiospanner.alembic` registers both operations, so a migration can call
them, and autogenerate renders them. A graph in a migration is built from the same
objects as a graph in the models (``NodeTable``, ``EdgeTable``, ``GraphLabel``...), with
tables given by name::

    op.create_property_graph(
        "FinGraph",
        node_tables=[
            NodeTable("Person", key=["id"], labels=[GraphLabel("Person", Properties("id"))]),
        ],
    )

Spanner has no ``ALTER PROPERTY GRAPH``: a change is ``CREATE OR REPLACE``, and a graph
that uses a table or column that is dropped or changes type is dropped first.
Property graphs exist only in GoogleSQL databases: on a PostgreSQL-dialect database both
operations raise :class:`alembic.util.CommandError`.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from alembic.autogenerate import renderers
from alembic.operations import MigrateOperation, Operations
from alembic.util import CommandError
from sqlalchemy import MetaData

from aiospanner.alembic.graphs import python_name
from aiospanner.sqlalchemy.property_graph import (
    CreatePropertyGraph,
    DefaultLabel,
    DropPropertyGraph,
    EdgeTable,
    GraphLabel,
    NodeReference,
    NodeTable,
    NoProperties,
    Properties,
    PropertyGraph,
)

__all__ = ["CreatePropertyGraphOp", "DropPropertyGraphOp", "IrreversibleOp"]


def _check_dialect(operations: Operations, what: str) -> None:
    dialect = operations.impl.dialect
    if getattr(dialect, "database_dialect", None) == "postgresql":
        raise CommandError(
            f"{what}: Spanner Graph is not available in PostgreSQL-dialect databases"
        )
    if dialect.name != "spanner":
        raise CommandError(f"{what} is Spanner DDL; the {dialect.name!r} dialect cannot run it")


@Operations.register_operation("create_property_graph")
class CreatePropertyGraphOp(MigrateOperation):
    """Create a property graph, or replace one.

    Args:
        graph: The graph, in a ``MetaData`` of its own.
        or_replace: ``CREATE OR REPLACE``.
        if_not_exists: ``IF NOT EXISTS``.
        previous: For a replace, the graph being replaced, so the downgrade can restore it.
    """

    def __init__(
        self,
        graph: PropertyGraph,
        *,
        or_replace: bool = False,
        if_not_exists: bool = False,
        previous: PropertyGraph | None = None,
    ) -> None:
        if or_replace and if_not_exists:
            raise CommandError("or_replace and if_not_exists cannot be used together")
        self.graph = graph
        self.or_replace = or_replace
        self.if_not_exists = if_not_exists
        self.previous = previous

    @classmethod
    def create_property_graph(
        cls,
        operations: Operations,
        name: str,
        node_tables: Iterable[NodeTable],
        edge_tables: Iterable[EdgeTable] = (),
        *,
        or_replace: bool = False,
        if_not_exists: bool = False,
        validate_element_key_uniqueness: bool | None = None,
        allow_view_with_volatile_column: bool | None = None,
    ) -> None:
        """Issue ``CREATE PROPERTY GRAPH``.

        Args:
            operations: Alembic's operations.
            name: The graph name.
            node_tables: The :class:`~aiospanner.sqlalchemy.NodeTable` elements.
            edge_tables: The :class:`~aiospanner.sqlalchemy.EdgeTable` elements.
            or_replace: Replace a graph that exists: Spanner has no ``ALTER PROPERTY GRAPH``.
            if_not_exists: Do nothing when the graph exists.
            validate_element_key_uniqueness: The graph option of that name.
            allow_view_with_volatile_column: The graph option of that name.

        Raises:
            alembic.util.CommandError: On a PostgreSQL-dialect database, or when both
                ``or_replace`` and ``if_not_exists`` are given.
        """
        graph = PropertyGraph(
            name,
            MetaData(),
            node_tables,
            edge_tables,
            validate_element_key_uniqueness=validate_element_key_uniqueness,
            allow_view_with_volatile_column=allow_view_with_volatile_column,
        )
        operations.invoke(cls(graph, or_replace=or_replace, if_not_exists=if_not_exists))

    def reverse(self) -> MigrateOperation:
        """The downgrade: the previous graph again, or a drop.

        A replace whose previous definition is not known has no downgrade that can be
        written: the reverse is an :class:`IrreversibleOp`, which renders as a ``raise``.
        """
        if self.or_replace:
            if self.previous is None:
                return IrreversibleOp(
                    f"cannot restore the property graph {self.graph.name!r}: the definition "
                    "it replaced is not known; write the downgrade by hand with "
                    "op.create_property_graph(..., or_replace=True)"
                )
            return CreatePropertyGraphOp(self.previous, or_replace=True, previous=self.graph)
        return DropPropertyGraphOp(
            self.graph.name, if_exists=self.if_not_exists, previous=self.graph
        )

    def to_diff_tuple(self) -> tuple[str, PropertyGraph]:
        """The entry ``compare_metadata()`` reports."""
        return ("replace_property_graph" if self.or_replace else "add_property_graph", self.graph)


@Operations.register_operation("drop_property_graph")
class DropPropertyGraphOp(MigrateOperation):
    """Drop a property graph.

    Args:
        name: The graph name.
        if_exists: ``IF EXISTS``.
        previous: The graph being dropped, so the downgrade can create it again.
    """

    def __init__(
        self, name: str, *, if_exists: bool = False, previous: PropertyGraph | None = None
    ) -> None:
        self.name = name
        self.if_exists = if_exists
        self.previous = previous

    @classmethod
    def drop_property_graph(
        cls, operations: Operations, name: str, *, if_exists: bool = False
    ) -> None:
        """Issue ``DROP PROPERTY GRAPH``.

        Args:
            operations: Alembic's operations.
            name: The graph name.
            if_exists: Do nothing when the graph does not exist.

        Raises:
            alembic.util.CommandError: On a PostgreSQL-dialect database.
        """
        operations.invoke(cls(name, if_exists=if_exists))

    def reverse(self) -> MigrateOperation:
        """The downgrade: create the graph again.

        When the graph could not be rebuilt from what Spanner reported (the references of
        its edges could not be matched to node tables) the reverse is an
        :class:`IrreversibleOp`: the upgrade is still generated, and the downgrade says
        what to write.
        """
        if self.previous is None:
            return IrreversibleOp(
                f"cannot recreate the property graph {self.name!r}: its definition could not "
                "be rebuilt (the references of its edges could not be matched to node tables); "
                "write the downgrade by hand with op.create_property_graph()"
            )
        return CreatePropertyGraphOp(self.previous)

    def to_diff_tuple(self) -> tuple[str, PropertyGraph | str]:
        """The entry ``compare_metadata()`` reports."""
        return ("remove_property_graph", self.previous if self.previous is not None else self.name)


class IrreversibleOp(MigrateOperation):
    """The downgrade of an operation that cannot be reversed.

    Autogenerate writes ``raise NotImplementedError(message)`` in its place, so the
    rest of the migration is generated and a downgrade that reaches it stops with the
    message. The operations that come before it in the downgrade have already run.

    Args:
        message: What to do by hand.
    """

    def __init__(self, message: str) -> None:
        self.message = message

    def reverse(self) -> MigrateOperation:
        """Raise: there is no way back from an irreversible operation."""
        raise ValueError(self.message)

    def to_diff_tuple(self) -> tuple[str, str]:
        """The entry ``compare_metadata()`` reports."""
        return ("irreversible", self.message)


@Operations.implementation_for(CreatePropertyGraphOp)
def _create_property_graph(operations: Operations, operation: CreatePropertyGraphOp) -> None:
    _check_dialect(operations, "op.create_property_graph()")
    operations.execute(
        CreatePropertyGraph(
            operation.graph,
            or_replace=operation.or_replace,
            if_not_exists=operation.if_not_exists,
        )
    )


@Operations.implementation_for(DropPropertyGraphOp)
def _drop_property_graph(operations: Operations, operation: DropPropertyGraphOp) -> None:
    _check_dialect(operations, "op.drop_property_graph()")
    operations.execute(DropPropertyGraph(operation.name, if_exists=operation.if_exists))


# --- rendering ------------------------------------------------------------------------------

_IMPORT = "from aiospanner.sqlalchemy import "


@renderers.dispatch_for(CreatePropertyGraphOp)
def _render_create(autogen_context: Any, op: CreatePropertyGraphOp) -> str:
    graph = op.graph
    used: set[str] = set()
    lines = [f"op.create_property_graph(\n    {graph.name!r},"]
    lines.append(f"    node_tables=[\n{_elements(graph.node_tables, used)}    ],")
    if graph.edge_tables:
        lines.append(f"    edge_tables=[\n{_elements(graph.edge_tables, used)}    ],")
    for option in ("validate_element_key_uniqueness", "allow_view_with_volatile_column"):
        value = getattr(graph, option)
        if value is not None:
            lines.append(f"    {option}={value!r},")
    if op.or_replace:
        lines.append("    or_replace=True,")
    if op.if_not_exists:
        lines.append("    if_not_exists=True,")
    for name in sorted(used):
        autogen_context.imports.add(_IMPORT + name)
    return "\n".join(lines) + "\n)"


@renderers.dispatch_for(IrreversibleOp)
def _render_irreversible(autogen_context: Any, op: IrreversibleOp) -> str:
    return f"raise NotImplementedError({op.message!r})"


@renderers.dispatch_for(DropPropertyGraphOp)
def _render_drop(autogen_context: Any, op: DropPropertyGraphOp) -> str:
    extra = ", if_exists=True" if op.if_exists else ""
    return f"op.drop_property_graph({op.name!r}{extra})"


def _elements(elements: Iterable[NodeTable | EdgeTable], used: set[str]) -> str:
    return "".join(f"        {_element(element, used)},\n" for element in elements)


def _element(element: NodeTable | EdgeTable, used: set[str]) -> str:
    kind = "EdgeTable" if isinstance(element, EdgeTable) else "NodeTable"
    used.add(kind)
    args = [repr(element.table_name)]
    if element.alias is not None:
        args.append(f"alias={element.alias!r}")
    if element.key:
        args.append(f"key={list(element.key)!r}")
    if isinstance(element, EdgeTable):
        args.append(f"source={_reference(element.source, used)}")
        args.append(f"destination={_reference(element.destination, used)}")
    if element.properties is not None:
        raise CommandError(
            f"{element.name!r}: a migration records labels with their properties; "
            "use autogenerate or write the labels"
        )
    if element.labels:
        labels = ", ".join(_label(label, element.name, used) for label in element.labels)
        args.append(f"labels=[{labels}]")
    if element.dynamic_label is not None:
        args.append(f"dynamic_label={element.dynamic_label!r}")
    if element.dynamic_properties is not None:
        args.append(f"dynamic_properties={element.dynamic_properties!r}")
    inner = ",\n            ".join(args)
    return f"{kind}(\n            {inner},\n        )"


def _reference(reference: NodeReference, used: set[str]) -> str:
    used.add("NodeReference")
    args = [repr(reference.node), repr(list(reference.edge_columns))]
    if reference.node_columns is not None:
        args.append(repr(list(reference.node_columns)))
    return f"NodeReference({', '.join(args)})"


def _label(label: GraphLabel | DefaultLabel, element: str, used: set[str]) -> str:
    """The source of a label: ``GraphLabel(...)``, or ``DefaultLabel(...)`` with its options."""
    if isinstance(label, DefaultLabel):
        used.add("DefaultLabel")
        args = [_properties(label.properties, f"the default label of {element!r}", used)]
        if label.description is not None:
            args.append(f"description={label.description!r}")
        if label.synonyms:
            args.append(f"synonyms={list(label.synonyms)!r}")
        return f"DefaultLabel({', '.join(args)})"
    used.add("GraphLabel")
    return f"GraphLabel({label.name!r}, {_properties(label.properties, repr(label.name), used)})"


def _properties(properties: Any, owner: str, used: set[str]) -> str:
    """The source of a properties clause; a described property keeps its description."""
    if isinstance(properties, NoProperties):
        used.add("NoProperties")
        return "NoProperties()"
    if not isinstance(properties, Properties):
        raise CommandError(
            f"{owner} of a migration must name its properties: "
            "ALL COLUMNS is not recorded, because a column added later would change the migration"
        )
    used.add("Properties")
    descriptions = dict(properties.descriptions)

    def described(name: str, source: str) -> str:
        if name not in descriptions:
            return source
        used.add("Described")
        return f"Described({source}, {descriptions[name]!r})"

    args = [described(name, repr(name)) for name in properties.columns]
    plain: list[str] = []
    odd: list[str] = []
    for name, expression in properties.expressions:
        text = expression.name if getattr(expression, "is_literal", False) else None
        if text is None:
            raise CommandError(f"the property {name!r} is not a literal expression")
        value = described(name, f"sa.literal_column({text!r})")
        if python_name(name):
            plain.append(f"{name}={value}")
        else:
            odd.append(f"{name!r}: {value}")
    args += plain
    if odd:
        args.append("**{" + ", ".join(odd) + "}")
    return f"Properties({', '.join(args)})"
