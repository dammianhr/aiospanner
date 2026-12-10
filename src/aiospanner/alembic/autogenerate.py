"""Autogenerate support for vector indexes.

``Inspector.get_indexes`` does not report vector indexes, so Alembic would propose
to create every vector index of the metadata on each run. A comparator for tables
reads them with ``get_vector_indexes`` instead, for the tables whose metadata declares
one, and proposes to create the ones the database lacks. Their options
(``spanner_distance_type``, the tree shape) are not reflected, so a change of options is
not detected, and a vector index that the metadata no longer declares is not reported:
drop it with ``op.drop_index``.
"""

from __future__ import annotations

from typing import Any

from alembic.autogenerate import comparators
from alembic.operations import ops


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
