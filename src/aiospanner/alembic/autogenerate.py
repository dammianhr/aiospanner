"""Autogenerate support for vector indexes and property graphs.

``Inspector.get_indexes`` does not report vector indexes, so Alembic would propose
to create every vector index of the metadata on each run. A comparator for tables
reads them with ``get_vector_indexes`` instead, for the tables whose metadata declares
one, and proposes to create the ones the database lacks. Their options
(``spanner_distance_type``, the tree shape) are not reflected, so a change of options is
not detected, and a vector index that the metadata no longer declares is not reported:
drop it with ``op.drop_index``.

A second comparator, for the schema, compares the property graphs declared in the
metadata (``PropertyGraph``) with the ones the database reports; see
:func:`_compare_property_graphs`. A run on Cloud Spanner confirmed the comparison for
the forms of the contract tests; Cloud Spanner reports details the emulator does not,
such as the alias as the element ``name`` and the options.
"""

from __future__ import annotations

from typing import Any

from alembic.autogenerate import comparators
from alembic.operations import ops
from alembic.util import CommandError, DispatchPriority
from sqlalchemy import util as sa_util

from aiospanner.alembic.graphs import (
    GraphSignatureError,
    columns_used,
    declared_signature,
    explicit_graph,
    previous_graph,
    reflected_signature,
)
from aiospanner.alembic.ops import CreatePropertyGraphOp, DropPropertyGraphOp
from aiospanner.sqlalchemy.graph_reflection import ReflectedPropertyGraph
from aiospanner.sqlalchemy.property_graph import PropertyGraph, property_graphs


def is_vector_index(index: Any) -> bool:
    """Whether an index of the metadata was declared with ``spanner_vector=True``."""
    return bool(index.dialect_options["spanner"]["vector"])


@comparators.dispatch_for("table")
def _compare_vector_indexes(
    autogen_context: Any,
    modify_ops: ops.ModifyTableOps,
    schemaname: str | None,
    tname: str,
    conn_table: Any,
    metadata_table: Any,
) -> None:
    """Propose the vector indexes of the metadata that the database does not have."""
    if autogen_context.dialect.name != "spanner" or metadata_table is None:
        return
    declared = {
        index.name: index
        for index in metadata_table.indexes
        if is_vector_index(index) and index.name
    }
    if not declared:
        return
    # A table that is not in the database yet has no indexes to look up.
    inspector = autogen_context.inspector
    existing = (
        set()
        if conn_table is None
        else {
            entry["name"]
            for entry in inspector.dialect.get_vector_indexes(
                autogen_context.connection, tname, info_cache=inspector.info_cache
            )
        }
    )
    for name, index in declared.items():
        if name not in existing and autogen_context.run_object_filters(
            index, name, "index", False, None
        ):
            modify_ops.ops.append(ops.CreateIndexOp.from_index(index))


@comparators.dispatch_for("schema", priority=DispatchPriority.LAST)
def _compare_property_graphs(
    autogen_context: Any, upgrade_ops: ops.UpgradeOps, schemas: Any
) -> None:
    """Propose the creation, replacement and removal of property graphs.

    The graphs of the metadata and the database's are compared as Spanner would see
    them (:func:`~aiospanner.alembic.graphs.declared_signature`): a graph that differs
    only in how it is written, such as an expanded ``ALL COLUMNS``, is the same graph.

    * A graph only in the metadata is created, after the table operations.
    * A graph only in the database is dropped, before them, when ``include_name`` and
      ``include_object`` (``type_="property_graph"``) allow it.
    * A graph that differs is replaced with ``CREATE OR REPLACE`` after the table
      operations, and the downgrade restores the previous definition.
    * Spanner refuses to drop a table or column, or change its type, while a graph uses
      it. When this upgrade does that to something a graph uses, the graph is dropped
      before the table operations whatever the filters say, and created again after
      them if the metadata still has it.

    Only the default schema and GoogleSQL databases are compared.
    """
    dialect = autogen_context.dialect
    if (
        dialect.name != "spanner"
        or getattr(dialect, "database_dialect", None) == "postgresql"
        or None not in schemas
    ):
        return
    declared = {
        graph.name.lower(): graph
        for metadata in sa_util.to_list(autogen_context.metadata)
        for graph in property_graphs(metadata).values()
    }
    inspector = autogen_context.inspector
    existing = {
        graph["name"].lower(): graph
        for graph in inspector.dialect.get_property_graphs(autogen_context.connection)
    }
    touched = _touched_by(upgrade_ops)
    first: list[Any] = []
    last: list[Any] = []

    for key in sorted({*declared, *existing}):
        wanted, found = declared.get(key), existing.get(key)
        forced = found is not None and _is_touched(found, touched)
        if found is None and wanted is not None:
            if autogen_context.run_object_filters(
                wanted, wanted.name, "property_graph", False, None
            ):
                last.append(CreatePropertyGraphOp(_explicit(wanted)))
        elif found is not None and wanted is None:
            allowed = autogen_context.run_name_filters(
                found["name"], "property_graph", {}
            ) and autogen_context.run_object_filters(
                found, found["name"], "property_graph", True, None
            )
            if forced or allowed:
                first.append(DropPropertyGraphOp(found["name"], previous=previous_graph(found)))
        elif found is not None and wanted is not None:
            if (
                not autogen_context.run_object_filters(
                    wanted, wanted.name, "property_graph", False, None
                )
                and not forced
            ):
                continue
            same = _signature(wanted) == reflected_signature(found)
            if same and not forced:
                continue
            previous = previous_graph(found)
            if forced:
                first.append(DropPropertyGraphOp(found["name"], previous=previous))
                last.append(CreatePropertyGraphOp(_explicit(wanted)))
            else:
                last.append(
                    CreatePropertyGraphOp(_explicit(wanted), or_replace=True, previous=previous)
                )

    upgrade_ops.ops[:0] = first
    upgrade_ops.ops.extend(last)


def _signature(graph: PropertyGraph) -> Any:
    try:
        return declared_signature(graph)
    except GraphSignatureError as error:
        raise CommandError(str(error)) from error


def _explicit(graph: PropertyGraph) -> PropertyGraph:
    try:
        return explicit_graph(graph)
    except GraphSignatureError as error:
        raise CommandError(str(error)) from error


def _touched_by(upgrade_ops: ops.UpgradeOps) -> dict[str, set[str] | None]:
    """The tables this upgrade drops (``None``) and the columns it drops or retypes."""
    touched: dict[str, set[str] | None] = {}
    for op in upgrade_ops.ops:
        if isinstance(op, ops.DropTableOp):
            touched[op.table_name.lower()] = None
        elif isinstance(op, ops.ModifyTableOps):
            for inner in op.ops:
                changes_column = isinstance(inner, ops.DropColumnOp) or (
                    isinstance(inner, ops.AlterColumnOp) and inner.modify_type is not None
                )
                if not changes_column:
                    continue
                columns = touched.setdefault(op.table_name.lower(), set())
                if columns is not None:
                    columns.add(inner.column_name.lower())  # type: ignore[attr-defined]
    return touched


def _is_touched(graph: ReflectedPropertyGraph, touched: dict[str, set[str] | None]) -> bool:
    for table, columns in touched.items():
        used = columns_used(graph, table)
        if used is None:
            continue
        if columns is None or used & columns:
            return True
    return False
