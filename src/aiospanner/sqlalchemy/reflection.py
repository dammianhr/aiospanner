"""Schema reflection over ``INFORMATION_SCHEMA``.

Every query runs as a single-use read-only transaction (execution option
``single_use_read``): Spanner does not allow ``INFORMATION_SCHEMA`` queries in
read-write transactions, and a read-write transaction opened by reflection would
abort when DDL changes the schema before it commits.

Mapping to SQLAlchemy concepts:

- Primary keys are named ``PK_<table>`` by Spanner.
- ``NOT NULL`` columns appear as check constraints named
  ``CK_IS_NOT_NULL_<table>_<column>``; they are not reported as check constraints.
- Spanner has no unique constraints. ``UNIQUE NULL_FILTERED`` indexes, which the
  dialect creates for :class:`~sqlalchemy.schema.UniqueConstraint`, are reported
  as unique constraints and as indexes that duplicate them. Other unique indexes
  are reported as unique indexes only.
- Indexes that Spanner manages to back foreign keys are not reported.
- Vector and search indexes are not reported by ``get_indexes``; use
  :meth:`SpannerReflectionMixin.get_vector_indexes`.
"""

from __future__ import annotations

import copy
import re
from collections import defaultdict
from collections.abc import Collection, Iterable
from typing import Any

from sqlalchemy import text, util
from sqlalchemy import types as sqltypes
from sqlalchemy.engine import ObjectKind, ObjectScope, reflection
from sqlalchemy.engine.reflection import ReflectionDefaults

from aiospanner.sqlalchemy import types as spanner_types

__all__ = ["SpannerReflectionMixin", "parse_spanner_type"]

_SCALARS: dict[str, Any] = {
    "INT64": spanner_types.INT64,
    "FLOAT64": spanner_types.FLOAT64,
    "FLOAT32": spanner_types.FLOAT32,
    "NUMERIC": spanner_types.NUMERIC,
    "BOOL": spanner_types.BOOL,
    "DATE": spanner_types.DATE,
    "TIMESTAMP": spanner_types.TIMESTAMP,
    "JSON": spanner_types.JSON,
    "UUID": spanner_types.UUID,
}
_SIZED = re.compile(r"^(STRING|BYTES)\((MAX|\d+)\)$")
_ARRAY = re.compile(r"^ARRAY<(.+)>(?:\(vector_length=>(\d+)\))?$")
_NOT_NULL_CHECK = "CK_IS_NOT_NULL_"
_ROW_DELETION = re.compile(
    r"OLDER_THAN\(\s*`?(\w+)`?\s*,\s*INTERVAL\s+(\d+)\s+DAY\s*\)", re.IGNORECASE
)


def parse_spanner_type(spanner_type: str) -> sqltypes.TypeEngine[Any]:
    """Convert an ``INFORMATION_SCHEMA.COLUMNS.SPANNER_TYPE`` value to a SQLAlchemy type.

    Args:
        spanner_type: For example ``STRING(MAX)``, ``ARRAY<INT64>`` or
            ``ARRAY<FLOAT32>(vector_length=>768)``.

    Returns:
        The SQLAlchemy type, or ``NullType`` (with a warning) for unknown types.
    """
    value = spanner_type.strip()
    scalar = _SCALARS.get(value)
    if scalar is not None:
        return scalar()  # type: ignore[no-any-return]
    sized = _SIZED.match(value)
    if sized:
        length = None if sized.group(2) == "MAX" else int(sized.group(2))
        return (
            spanner_types.STRING(length)
            if sized.group(1) == "STRING"
            else spanner_types.BYTES(length)
        )
    array = _ARRAY.match(value)
    if array:
        element, vector_length = array.group(1), array.group(2)
        if vector_length is not None and element in ("FLOAT32", "FLOAT64"):
            return spanner_types.Vector(int(vector_length), element)
        return spanner_types.ARRAY(parse_spanner_type(element))
    util.warn(f"did not recognize Spanner type {spanner_type!r}")
    return sqltypes.NullType()


def _filter_clause(column: str, filter_names: Collection[str] | None) -> tuple[str, dict[str, Any]]:
    if not filter_names:
        return "", {}
    return f" AND {column} IN UNNEST(:filter_names)", {"filter_names": list(filter_names)}


class SpannerReflectionMixin:
    """Reflection methods mixed into :class:`~aiospanner.sqlalchemy.dialect.SpannerDialect`."""

    def _query(self, connection: Any, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        statement = text(sql).execution_options(single_use_read=True)
        return list(connection.execute(statement, params or {}).all())

    def _table_names(self, connection: Any, table_type: str) -> list[str]:
        rows = self._query(
            connection,
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = '' AND TABLE_TYPE = :table_type ORDER BY TABLE_NAME",
            {"table_type": table_type},
        )
        return [row[0] for row in rows]

    @reflection.cache
    def get_table_names(self, connection: Any, schema: str | None = None, **kw: Any) -> list[str]:
        """Return the base tables of the default schema."""
        return self._table_names(connection, "BASE TABLE")

    @reflection.cache
    def get_view_names(self, connection: Any, schema: str | None = None, **kw: Any) -> list[str]:
        """Return the views of the default schema."""
        return self._table_names(connection, "VIEW")

    @reflection.cache
    def get_view_definition(
        self, connection: Any, view_name: str, schema: str | None = None, **kw: Any
    ) -> str:
        """Return the SQL of a view."""
        rows = self._query(
            connection,
            "SELECT VIEW_DEFINITION FROM INFORMATION_SCHEMA.VIEWS "
            "WHERE TABLE_SCHEMA = '' AND TABLE_NAME = :name",
            {"name": view_name},
        )
        if not rows:
            from sqlalchemy.exc import NoSuchTableError

            raise NoSuchTableError(view_name)
        return str(rows[0][0])

    @reflection.cache
    def has_table(
        self, connection: Any, table_name: str, schema: str | None = None, **kw: Any
    ) -> bool:
        """Return whether a table or view exists."""
        rows = self._query(
            connection,
            "SELECT 1 FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = '' AND TABLE_NAME = :name",
            {"name": table_name},
        )
        return bool(rows)

    @reflection.cache
    def has_index(
        self,
        connection: Any,
        table_name: str,
        index_name: str,
        schema: str | None = None,
        **kw: Any,
    ) -> bool:
        """Return whether an index exists on a table."""
        rows = self._query(
            connection,
            "SELECT 1 FROM INFORMATION_SCHEMA.INDEXES WHERE TABLE_SCHEMA = '' "
            "AND TABLE_NAME = :table AND INDEX_NAME = :name",
            {"table": table_name, "name": index_name},
        )
        return bool(rows)

    @reflection.cache
    def has_sequence(
        self, connection: Any, sequence_name: str, schema: str | None = None, **kw: Any
    ) -> bool:
        """Return whether a sequence exists."""
        rows = self._query(
            connection,
            "SELECT 1 FROM INFORMATION_SCHEMA.SEQUENCES WHERE SCHEMA = '' AND NAME = :name",
            {"name": sequence_name},
        )
        return bool(rows)

    @reflection.cache
    def get_sequence_names(
        self, connection: Any, schema: str | None = None, **kw: Any
    ) -> list[str]:
        """Return the sequences of the default schema."""
        rows = self._query(
            connection,
            "SELECT NAME FROM INFORMATION_SCHEMA.SEQUENCES WHERE SCHEMA = '' ORDER BY NAME",
        )
        return [row[0] for row in rows]

    def _scoped_names(
        self,
        connection: Any,
        kind: ObjectKind,
        scope: ObjectScope,
        filter_names: Any,
        **kw: Any,
    ) -> list[str] | None:
        if scope is ObjectScope.TEMPORARY:
            return []
        # Every get_multi_* method needs the names. Going through the cached
        # methods makes one reflection ask INFORMATION_SCHEMA for them once.
        info_cache = kw.get("info_cache")
        names: list[str] = []
        if ObjectKind.TABLE in kind:
            names += self.get_table_names(connection, info_cache=info_cache)
        if ObjectKind.VIEW in kind or ObjectKind.MATERIALIZED_VIEW in kind:
            names += self.get_view_names(connection, info_cache=info_cache)
        if filter_names:
            wanted = set(filter_names)
            names = [n for n in names if n in wanted]
        return names

    def get_multi_columns(
        self,
        connection: Any,
        *,
        schema: str | None = None,
        filter_names: Collection[str] | None = None,
        scope: ObjectScope = ObjectScope.ANY,
        kind: ObjectKind = ObjectKind.ANY,
        **kw: Any,
    ) -> Iterable[tuple[tuple[str | None, str], list[dict[str, Any]]]]:
        """Reflect the columns of many tables in one query."""
        names = self._scoped_names(connection, kind, scope, filter_names, **kw)
        if not names:
            return []
        rows = self._query(
            connection,
            "SELECT TABLE_NAME, COLUMN_NAME, SPANNER_TYPE, IS_NULLABLE, COLUMN_DEFAULT, "
            "GENERATION_EXPRESSION, IS_STORED, IS_IDENTITY "
            "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = '' "
            "AND TABLE_NAME IN UNNEST(:names) ORDER BY TABLE_NAME, ORDINAL_POSITION",
            {"names": names},
        )
        result: dict[tuple[str | None, str], list[dict[str, Any]]] = {(None, n): [] for n in names}
        for table, column, spanner_type, nullable, default, generated, stored, identity in rows:
            info: dict[str, Any] = {
                "name": column,
                "type": parse_spanner_type(spanner_type),
                "nullable": nullable == "YES",
                "default": default,
                "autoincrement": identity == "YES",
            }
            if generated:
                info["computed"] = {"sqltext": generated, "persisted": stored == "YES"}
            if identity == "YES":
                info["identity"] = {"always": False, "start": None}
                info["default"] = None
            result[(None, table)].append(info)
        return result.items()

    def get_multi_pk_constraint(
        self,
        connection: Any,
        *,
        schema: str | None = None,
        filter_names: Collection[str] | None = None,
        scope: ObjectScope = ObjectScope.ANY,
        kind: ObjectKind = ObjectKind.ANY,
        **kw: Any,
    ) -> Iterable[tuple[tuple[str | None, str], dict[str, Any]]]:
        """Reflect primary keys, including their ``PK_<table>`` names."""
        names = self._scoped_names(connection, kind, scope, filter_names, **kw)
        if not names:
            return []
        rows = self._query(
            connection,
            "SELECT tc.TABLE_NAME, tc.CONSTRAINT_NAME, kcu.COLUMN_NAME "
            "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS AS tc "
            "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE AS kcu "
            "ON kcu.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA "
            "AND kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "WHERE tc.TABLE_SCHEMA = '' AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY' "
            "AND tc.TABLE_NAME IN UNNEST(:names) ORDER BY tc.TABLE_NAME, kcu.ORDINAL_POSITION",
            {"names": names},
        )
        result: dict[tuple[str | None, str], dict[str, Any]] = {
            (None, n): ReflectionDefaults.pk_constraint() for n in names
        }
        for table, constraint, column in rows:
            entry = result[(None, table)]
            entry["name"] = constraint
            entry["constrained_columns"] = [*entry["constrained_columns"], column]
        return result.items()

    def get_multi_foreign_keys(
        self,
        connection: Any,
        *,
        schema: str | None = None,
        filter_names: Collection[str] | None = None,
        scope: ObjectScope = ObjectScope.ANY,
        kind: ObjectKind = ObjectKind.ANY,
        **kw: Any,
    ) -> Iterable[tuple[tuple[str | None, str], list[dict[str, Any]]]]:
        """Reflect foreign keys, with ``ON DELETE`` and ``NOT ENFORCED`` options."""
        names = self._scoped_names(connection, kind, scope, filter_names, **kw)
        if not names:
            return []
        rows = self._query(
            connection,
            "SELECT tc.TABLE_NAME, tc.CONSTRAINT_NAME, rc.DELETE_RULE, tc.ENFORCED, "
            "kcu.COLUMN_NAME, ref.TABLE_NAME, ref.COLUMN_NAME "
            "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS AS tc "
            "JOIN INFORMATION_SCHEMA.REFERENTIAL_CONSTRAINTS AS rc "
            "ON rc.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA "
            "AND rc.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE AS kcu "
            "ON kcu.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA "
            "AND kcu.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE AS ref "
            "ON ref.CONSTRAINT_SCHEMA = rc.UNIQUE_CONSTRAINT_SCHEMA "
            "AND ref.CONSTRAINT_NAME = rc.UNIQUE_CONSTRAINT_NAME "
            "AND ref.ORDINAL_POSITION = kcu.POSITION_IN_UNIQUE_CONSTRAINT "
            "WHERE tc.TABLE_SCHEMA = '' AND tc.CONSTRAINT_TYPE = 'FOREIGN KEY' "
            "AND tc.TABLE_NAME IN UNNEST(:names) "
            "ORDER BY tc.TABLE_NAME, tc.CONSTRAINT_NAME, kcu.ORDINAL_POSITION",
            {"names": names},
        )
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for table, constraint, delete_rule, enforced, column, ref_table, ref_column in rows:
            entry = grouped.get((table, constraint))
            if entry is None:
                options: dict[str, Any] = {}
                if delete_rule and delete_rule.upper() == "CASCADE":
                    options["ondelete"] = "CASCADE"
                dialect_options = {}
                if enforced == "NO":
                    dialect_options["spanner_not_enforced"] = True
                entry = grouped[(table, constraint)] = {
                    "name": constraint,
                    "constrained_columns": [],
                    "referred_schema": None,
                    "referred_table": ref_table,
                    "referred_columns": [],
                    "options": options,
                    "dialect_options": dialect_options,
                }
            entry["constrained_columns"].append(column)
            entry["referred_columns"].append(ref_column)
        result: dict[tuple[str | None, str], list[dict[str, Any]]] = {(None, n): [] for n in names}
        for (table, _), entry in grouped.items():
            result[(None, table)].append(entry)
        return result.items()

    def _index_rows(
        self, connection: Any, names: list[str], index_types: tuple[str, ...]
    ) -> list[Any]:
        return self._query(
            connection,
            "SELECT i.TABLE_NAME, i.INDEX_NAME, i.IS_UNIQUE, i.IS_NULL_FILTERED, "
            "i.PARENT_TABLE_NAME, ic.COLUMN_NAME, ic.ORDINAL_POSITION, ic.COLUMN_ORDERING, "
            "i.INDEX_TYPE "
            "FROM INFORMATION_SCHEMA.INDEXES AS i "
            "JOIN INFORMATION_SCHEMA.INDEX_COLUMNS AS ic "
            "ON ic.TABLE_SCHEMA = i.TABLE_SCHEMA AND ic.TABLE_NAME = i.TABLE_NAME "
            "AND ic.INDEX_NAME = i.INDEX_NAME "
            "WHERE i.TABLE_SCHEMA = '' AND i.INDEX_TYPE IN UNNEST(:types) "
            "AND NOT i.SPANNER_IS_MANAGED "
            "AND i.TABLE_NAME IN UNNEST(:names) "
            "ORDER BY i.TABLE_NAME, i.INDEX_NAME, ic.ORDINAL_POSITION",
            {"names": names, "types": list(index_types)},
        )

    def _indexes(
        self, connection: Any, names: list[str], **kw: Any
    ) -> dict[str, list[dict[str, Any]]]:
        """Secondary indexes by table, shared by the index and unique constraint methods.

        The result is cached for the reflection in progress, so callers must
        copy what they return instead of changing it.
        """
        info_cache = kw.get("info_cache")
        if info_cache is None:
            return self._load_indexes(connection, names)
        key = ("aiospanner.indexes", tuple(names))
        if key not in info_cache:
            info_cache[key] = self._load_indexes(connection, names)
        return info_cache[key]  # type: ignore[no-any-return]

    def _load_indexes(self, connection: Any, names: list[str]) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for (
            table,
            index,
            unique,
            null_filtered,
            parent,
            column,
            position,
            ordering,
            _,
        ) in self._index_rows(connection, names, ("INDEX",)):
            entry = grouped.get((table, index))
            if entry is None:
                entry = grouped[(table, index)] = {
                    "name": index,
                    "column_names": [],
                    "unique": bool(unique),
                    "column_sorting": {},
                    "dialect_options": {},
                    "_storing": [],
                    "_null_filtered": bool(null_filtered),
                }
                if null_filtered:
                    entry["dialect_options"]["spanner_null_filtered"] = True
                if parent:
                    entry["dialect_options"]["spanner_interleave_in"] = parent
            if position is None:
                entry["_storing"].append(column)
                continue
            entry["column_names"].append(column)
            if ordering and ordering.upper() == "DESC":
                entry["column_sorting"][column] = ("desc",)
        result: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for (table, _), entry in grouped.items():
            storing = entry.pop("_storing")
            if storing:
                entry["dialect_options"]["spanner_storing"] = storing
            if not entry["column_sorting"]:
                del entry["column_sorting"]
            result[table].append(entry)
        return result

    def get_multi_indexes(
        self,
        connection: Any,
        *,
        schema: str | None = None,
        filter_names: Collection[str] | None = None,
        scope: ObjectScope = ObjectScope.ANY,
        kind: ObjectKind = ObjectKind.ANY,
        **kw: Any,
    ) -> Iterable[tuple[tuple[str | None, str], list[dict[str, Any]]]]:
        """Reflect secondary indexes, with ``STORING``, ``NULL_FILTERED`` and interleaving."""
        names = self._scoped_names(connection, kind, scope, filter_names, **kw)
        if not names:
            return []
        indexes = self._indexes(connection, names, **kw)
        result: dict[tuple[str | None, str], list[dict[str, Any]]] = {}
        for name in names:
            entries = []
            for cached in indexes.get(name, []):
                # A deep copy: the options hold lists (the STORING columns) that
                # reflected Index objects keep and callers may change.
                entry = copy.deepcopy(cached)
                del entry["_null_filtered"]
                if cached["unique"] and cached["_null_filtered"]:
                    entry["duplicates_constraint"] = cached["name"]
                entries.append(entry)
            result[(None, name)] = entries
        return result.items()

    def get_multi_unique_constraints(
        self,
        connection: Any,
        *,
        schema: str | None = None,
        filter_names: Collection[str] | None = None,
        scope: ObjectScope = ObjectScope.ANY,
        kind: ObjectKind = ObjectKind.ANY,
        **kw: Any,
    ) -> Iterable[tuple[tuple[str | None, str], list[dict[str, Any]]]]:
        """Report ``UNIQUE NULL_FILTERED`` indexes as unique constraints."""
        names = self._scoped_names(connection, kind, scope, filter_names, **kw)
        if not names:
            return []
        indexes = self._indexes(connection, names, **kw)
        result: dict[tuple[str | None, str], list[dict[str, Any]]] = {}
        for name in names:
            result[(None, name)] = [
                {"name": entry["name"], "column_names": list(entry["column_names"])}
                for entry in indexes.get(name, [])
                if entry["unique"] and entry["_null_filtered"]
            ]
        return result.items()

    def get_multi_check_constraints(
        self,
        connection: Any,
        *,
        schema: str | None = None,
        filter_names: Collection[str] | None = None,
        scope: ObjectScope = ObjectScope.ANY,
        kind: ObjectKind = ObjectKind.ANY,
        **kw: Any,
    ) -> Iterable[tuple[tuple[str | None, str], list[dict[str, Any]]]]:
        """Reflect check constraints, skipping Spanner's implicit ``NOT NULL`` checks."""
        names = self._scoped_names(connection, kind, scope, filter_names, **kw)
        if not names:
            return []
        rows = self._query(
            connection,
            "SELECT tc.TABLE_NAME, tc.CONSTRAINT_NAME, cc.CHECK_CLAUSE "
            "FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS AS tc "
            "JOIN INFORMATION_SCHEMA.CHECK_CONSTRAINTS AS cc "
            "ON cc.CONSTRAINT_SCHEMA = tc.CONSTRAINT_SCHEMA "
            "AND cc.CONSTRAINT_NAME = tc.CONSTRAINT_NAME "
            "WHERE tc.TABLE_SCHEMA = '' AND tc.CONSTRAINT_TYPE = 'CHECK' "
            "AND tc.TABLE_NAME IN UNNEST(:names) ORDER BY tc.TABLE_NAME, tc.CONSTRAINT_NAME",
            {"names": names},
        )
        result: dict[tuple[str | None, str], list[dict[str, Any]]] = {(None, n): [] for n in names}
        for table, constraint, clause in rows:
            if constraint.startswith(_NOT_NULL_CHECK):
                continue
            result[(None, table)].append({"name": constraint, "sqltext": clause})
        return result.items()

    def get_multi_table_options(
        self,
        connection: Any,
        *,
        schema: str | None = None,
        filter_names: Collection[str] | None = None,
        scope: ObjectScope = ObjectScope.ANY,
        kind: ObjectKind = ObjectKind.ANY,
        **kw: Any,
    ) -> Iterable[tuple[tuple[str | None, str], dict[str, Any]]]:
        """Reflect interleaving and row deletion policies as ``spanner_*`` options."""
        names = self._scoped_names(connection, kind, scope, filter_names, **kw)
        if not names:
            return []
        rows = self._query(
            connection,
            "SELECT TABLE_NAME, PARENT_TABLE_NAME, ON_DELETE_ACTION, "
            "ROW_DELETION_POLICY_EXPRESSION "
            "FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = '' "
            "AND TABLE_NAME IN UNNEST(:names)",
            {"names": names},
        )
        result: dict[tuple[str | None, str], dict[str, Any]] = {(None, n): {} for n in names}
        for table, parent, on_delete, policy in rows:
            options: dict[str, Any] = {}
            if parent:
                options["spanner_interleave_in"] = parent
                if on_delete and on_delete.upper() == "CASCADE":
                    options["spanner_interleave_on_delete_cascade"] = True
            if policy:
                match = _ROW_DELETION.search(policy)
                if match:
                    options["spanner_row_deletion_policy"] = (match.group(1), int(match.group(2)))
            result[(None, table)] = options
        return result.items()

    def _single(self, method: str, connection: Any, table_name: str, **kw: Any) -> Any:
        multi = getattr(self, f"get_multi_{method}")
        results = dict(multi(connection, filter_names=[table_name], **kw))
        key = (None, table_name)
        if key not in results:
            from sqlalchemy.exc import NoSuchTableError

            raise NoSuchTableError(table_name)
        return results[key]

    @reflection.cache
    def get_columns(
        self, connection: Any, table_name: str, schema: str | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        """Reflect the columns of one table."""
        return self._single("columns", connection, table_name, **kw)  # type: ignore[no-any-return]

    @reflection.cache
    def get_pk_constraint(
        self, connection: Any, table_name: str, schema: str | None = None, **kw: Any
    ) -> dict[str, Any]:
        """Reflect the primary key of one table."""
        return self._single("pk_constraint", connection, table_name, **kw)  # type: ignore[no-any-return]

    @reflection.cache
    def get_foreign_keys(
        self, connection: Any, table_name: str, schema: str | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        """Reflect the foreign keys of one table."""
        return self._single("foreign_keys", connection, table_name, **kw)  # type: ignore[no-any-return]

    @reflection.cache
    def get_indexes(
        self, connection: Any, table_name: str, schema: str | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        """Reflect the secondary indexes of one table."""
        return self._single("indexes", connection, table_name, **kw)  # type: ignore[no-any-return]

    @reflection.cache
    def get_unique_constraints(
        self, connection: Any, table_name: str, schema: str | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        """Reflect the unique constraints of one table."""
        return self._single("unique_constraints", connection, table_name, **kw)  # type: ignore[no-any-return]

    @reflection.cache
    def get_check_constraints(
        self, connection: Any, table_name: str, schema: str | None = None, **kw: Any
    ) -> list[dict[str, Any]]:
        """Reflect the check constraints of one table."""
        return self._single("check_constraints", connection, table_name, **kw)  # type: ignore[no-any-return]

    @reflection.cache
    def get_table_options(
        self, connection: Any, table_name: str, schema: str | None = None, **kw: Any
    ) -> dict[str, Any]:
        """Reflect the ``spanner_*`` options of one table."""
        return self._single("table_options", connection, table_name, **kw)  # type: ignore[no-any-return]

    def get_vector_indexes(self, connection: Any, table_name: str) -> list[dict[str, Any]]:
        """Return the vector indexes of a table.

        Args:
            connection: A synchronous SQLAlchemy connection (inside ``run_sync``).
            table_name: The table.

        Returns:
            One dict per index with ``name``, ``column_names`` and ``storing``.
        """
        grouped: dict[str, dict[str, Any]] = {}
        for _, index, _, _, _, column, position, _, _ in self._index_rows(
            connection, [table_name], ("VECTOR",)
        ):
            entry = grouped.setdefault(index, {"name": index, "column_names": [], "storing": []})
            entry["column_names" if position is not None else "storing"].append(column)
        return list(grouped.values())
