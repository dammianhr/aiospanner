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

The PostgreSQL dialect reuses every query. ``INFORMATION_SCHEMA`` has the same
tables in both dialects, and PostgreSQL folds the unquoted upper-case names to
the lower-case ones it stores. The class attributes and small methods of
:class:`SpannerReflectionMixin` hold what differs: the schema name (``''`` or
``public``), array membership (``IN UNNEST`` or ``= ANY``), ``YES``/``NO``
strings instead of booleans, the type syntax and the vector index type. Two
PostgreSQL limits: ``IS_NULL_FILTERED`` is always ``NO``, so a unique index
that the dialect creates for a unique constraint is reported as a unique index
only, and the ``WHERE`` of a partial index is not reported.
"""

from __future__ import annotations

import copy
import functools
import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable
from typing import Any, TypeVar, cast

from sqlalchemy import text, util
from sqlalchemy import types as sqltypes
from sqlalchemy.engine import ObjectKind, ObjectScope, reflection
from sqlalchemy.engine.reflection import ReflectionDefaults

from aiospanner.sqlalchemy import types as spanner_types
from aiospanner.sqlalchemy.graph_reflection import (
    NoSuchPropertyGraphError,
    ReflectedPropertyGraph,
    parse_property_graph,
)

__all__ = [
    "SpannerReflectionMixin",
    "parse_pg_row_deletion",
    "parse_pg_spanner_type",
    "parse_spanner_type",
]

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
_PG_ROW_DELETION = re.compile(r"INTERVAL\s+'([^']*)'\s+ON\s+\"?(\w+)\"?", re.IGNORECASE)
_PG_INTERVAL_PART = re.compile(r"(\d+)\s+(WEEK|DAY)S?", re.IGNORECASE)
_PG_SCALARS: dict[str, Any] = {
    "bigint": spanner_types.INT64,
    "double precision": spanner_types.FLOAT64,
    "real": spanner_types.FLOAT32,
    "numeric": spanner_types.NUMERIC,
    "boolean": spanner_types.BOOL,
    "date": spanner_types.DATE,
    "timestamp with time zone": spanner_types.TIMESTAMP,
    "jsonb": spanner_types.JSON,
    "uuid": spanner_types.UUID,
}
_PG_SIZED = re.compile(r"^(character varying|bytea|text)(?:\((\d+)\))?$")
_PG_VECTOR = re.compile(r"^(real|double precision)\[\]\s+vector length\s+(\d+)$")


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


def parse_pg_row_deletion(policy: str) -> tuple[str, int] | None:
    """Parse a PostgreSQL-dialect ``ROW_DELETION_POLICY_EXPRESSION``.

    Args:
        policy: For example ``INTERVAL '7 DAYS' ON created``. Spanner reports
            the interval normalized, so 30 days read ``4 WEEKS 2 DAYS``.

    Returns:
        ``(column, days)``, or ``None`` if the interval uses other units.
    """
    match = _PG_ROW_DELETION.search(policy)
    if match is None:
        return None
    interval = match.group(1)
    parts = _PG_INTERVAL_PART.findall(interval)
    if not parts or _PG_INTERVAL_PART.sub("", interval).strip():
        return None
    days = sum(int(count) * (7 if unit.upper() == "WEEK" else 1) for count, unit in parts)
    return match.group(2), days


def parse_pg_spanner_type(spanner_type: str) -> sqltypes.TypeEngine[Any]:
    """Convert a PostgreSQL-dialect ``SPANNER_TYPE`` value to a SQLAlchemy type.

    Args:
        spanner_type: For example ``bigint``, ``character varying(20)``,
            ``timestamp with time zone``, ``real[]`` or
            ``real[] vector length 768``. A vector column is also accepted in
            the GoogleSQL form that the emulator reports for it,
            ``ARRAY<FLOAT32>(vector_length=>768)``.

    Returns:
        The SQLAlchemy type, or ``NullType`` (with a warning) for unknown types.
    """
    value = spanner_type.strip()
    scalar = _PG_SCALARS.get(value)
    if scalar is not None:
        return scalar()  # type: ignore[no-any-return]
    if value.startswith("ARRAY<"):
        return parse_spanner_type(value)
    vector = _PG_VECTOR.match(value)
    if vector:
        return spanner_types.Vector(
            int(vector.group(2)), "FLOAT32" if vector.group(1) == "real" else "FLOAT64"
        )
    sized = _PG_SIZED.match(value)
    if sized:
        kind, length = sized.group(1), sized.group(2)
        if kind == "bytea":
            return spanner_types.BYTES(None)
        return spanner_types.STRING(None if length is None else int(length))
    if value.endswith("[]"):
        return spanner_types.ARRAY(parse_pg_spanner_type(value[:-2]))
    util.warn(f"did not recognize Spanner type {spanner_type!r}")
    return sqltypes.NullType()


_F = TypeVar("_F", bound=Callable[..., Any])


def _keyed_as_requested(method: _F) -> _F:
    """Key the result of a ``get_multi_*`` method by the names SQLAlchemy asked for.

    GoogleSQL names are case-insensitive, so ``Table("singers", autoload_with=...)``
    finds a table created as ``Singers``. The queries run with the stored
    names; the result goes back under the requested ones, which is where the
    inspector looks for it.
    """

    @functools.wraps(method)
    def wrapper(
        self: SpannerReflectionMixin,
        connection: Any,
        *,
        filter_names: Collection[str] | None = None,
        **kw: Any,
    ) -> Any:
        stored = self._stored_names(connection, filter_names, kw.get("info_cache"))
        if not stored or filter_names is None:
            return method(self, connection, filter_names=filter_names, **kw)
        # Query each stored name once, then answer under every spelling asked for.
        spellings: dict[str, list[str]] = {}
        for name in filter_names:
            spellings.setdefault(stored.get(name, name), []).append(name)
        result = method(self, connection, filter_names=list(spellings), **kw)
        return [
            ((schema, spelling), value)
            for (schema, name), value in result
            for spelling in spellings.get(name, [name])
        ]

    return cast(_F, wrapper)


class SpannerReflectionMixin:
    """Reflection methods mixed into :class:`~aiospanner.sqlalchemy.dialect.SpannerDialect`.

    The class attributes and the ``_in_names``/``_flag``/``_parse_*`` methods are
    the hooks the PostgreSQL dialect overrides.
    """

    # SQL text of the default schema: a literal of this module, never user input.
    _schema = "''"
    _vector_index_type = "VECTOR"
    # ``SPANNER_IS_MANAGED`` is a BOOL in GoogleSQL and a YES/NO string in PostgreSQL.
    _not_managed = "NOT i.SPANNER_IS_MANAGED"
    # ``INFORMATION_SCHEMA.SEQUENCES`` names its columns differently per dialect.
    _sequence_schema, _sequence_name = "SCHEMA", "NAME"
    # GoogleSQL names are case-insensitive; PostgreSQL folds unquoted names to
    # lower case and compares quoted ones exactly.
    _names_ignore_case = True
    # Property graphs exist in GoogleSQL databases only.
    _has_property_graphs = True

    def _name_is(self, column: str, parameter: str = "name") -> str:
        if self._names_ignore_case:
            return f"LOWER({column}) = LOWER(:{parameter})"
        return f"{column} = :{parameter}"

    def _stored_names(
        self, connection: Any, filter_names: Collection[str] | None, info_cache: Any
    ) -> dict[str, str]:
        """Map each requested name that differs only in case to the stored name."""
        if not filter_names or not self._names_ignore_case:
            return {}
        stored = self.get_table_names(connection, info_cache=info_cache) + self.get_view_names(
            connection, info_cache=info_cache
        )
        exact = set(stored)
        by_lower = {name.lower(): name for name in stored}
        return {
            name: by_lower[name.lower()]
            for name in filter_names
            if name not in exact and name.lower() in by_lower
        }

    @staticmethod
    def _in_names(column: str, parameter: str = "names") -> str:
        return f"{column} IN UNNEST(:{parameter})"

    @staticmethod
    def _flag(value: Any) -> bool:
        return bool(value)

    @staticmethod
    def _parse_type(spanner_type: str) -> sqltypes.TypeEngine[Any]:
        return parse_spanner_type(spanner_type)

    @staticmethod
    def _parse_row_deletion(policy: str) -> tuple[str, int] | None:
        match = _ROW_DELETION.search(policy)
        return (match.group(1), int(match.group(2))) if match else None

    def _query(self, connection: Any, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        statement = text(sql).execution_options(single_use_read=True)
        return list(connection.execute(statement, params or {}).all())

    def _table_names(self, connection: Any, table_type: str) -> list[str]:
        rows = self._query(
            connection,
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            f"WHERE TABLE_SCHEMA = {self._schema} AND TABLE_TYPE = :table_type "
            "ORDER BY TABLE_NAME",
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
            f"WHERE TABLE_SCHEMA = {self._schema} AND {self._name_is('TABLE_NAME')}",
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
            f"WHERE TABLE_SCHEMA = {self._schema} AND {self._name_is('TABLE_NAME')}",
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
            f"SELECT 1 FROM INFORMATION_SCHEMA.INDEXES WHERE TABLE_SCHEMA = {self._schema} "
            f"AND {self._name_is('TABLE_NAME', 'table')} AND {self._name_is('INDEX_NAME')}",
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
            "SELECT 1 FROM INFORMATION_SCHEMA.SEQUENCES "
            f"WHERE {self._sequence_schema} = {self._schema} "
            f"AND {self._name_is(self._sequence_name)}",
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
            f"SELECT {self._sequence_name} FROM INFORMATION_SCHEMA.SEQUENCES "
            f"WHERE {self._sequence_schema} = {self._schema} ORDER BY {self._sequence_name}",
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

    @_keyed_as_requested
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
            f"FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = {self._schema} "
            f"AND {self._in_names('TABLE_NAME')} ORDER BY TABLE_NAME, ORDINAL_POSITION",
            {"names": names},
        )
        result: dict[tuple[str | None, str], list[dict[str, Any]]] = {(None, n): [] for n in names}
        for table, column, spanner_type, nullable, default, generated, stored, identity in rows:
            info: dict[str, Any] = {
                "name": column,
                "type": self._parse_type(spanner_type),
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

    @_keyed_as_requested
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
            f"WHERE tc.TABLE_SCHEMA = {self._schema} AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY' "
            f"AND {self._in_names('tc.TABLE_NAME')} ORDER BY tc.TABLE_NAME, kcu.ORDINAL_POSITION",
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

    @_keyed_as_requested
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
            f"WHERE tc.TABLE_SCHEMA = {self._schema} AND tc.CONSTRAINT_TYPE = 'FOREIGN KEY' "
            f"AND {self._in_names('tc.TABLE_NAME')} "
            "ORDER BY tc.TABLE_NAME, tc.CONSTRAINT_NAME, kcu.ORDINAL_POSITION",
            {"names": names},
        )
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for table, constraint, delete_rule, enforced, column, ref_table, ref_column in rows:
            entry = grouped.get((table, constraint))
            if entry is None:
                options: dict[str, Any] = {}
                if delete_rule and delete_rule.upper() in ("CASCADE", "SET NULL"):
                    options["ondelete"] = delete_rule.upper()
                if enforced == "NO":
                    # SQLAlchemy passes a reflected foreign key its options,
                    # and only them, as keyword arguments.
                    options["spanner_not_enforced"] = True
                entry = grouped[(table, constraint)] = {
                    "name": constraint,
                    "constrained_columns": [],
                    "referred_schema": None,
                    "referred_table": ref_table,
                    "referred_columns": [],
                    "options": options,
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
            f"WHERE i.TABLE_SCHEMA = {self._schema} "
            f"AND {self._in_names('i.INDEX_TYPE', 'types')} "
            f"AND {self._not_managed} "
            f"AND {self._in_names('i.TABLE_NAME')} "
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
                    "unique": self._flag(unique),
                    "column_sorting": {},
                    "dialect_options": {},
                    "_storing": [],
                    "_null_filtered": self._flag(null_filtered),
                }
                if entry["_null_filtered"]:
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

    @_keyed_as_requested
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

    @_keyed_as_requested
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

    @_keyed_as_requested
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
            f"WHERE tc.TABLE_SCHEMA = {self._schema} AND tc.CONSTRAINT_TYPE = 'CHECK' "
            f"AND {self._in_names('tc.TABLE_NAME')} ORDER BY tc.TABLE_NAME, tc.CONSTRAINT_NAME",
            {"names": names},
        )
        result: dict[tuple[str | None, str], list[dict[str, Any]]] = {(None, n): [] for n in names}
        for table, constraint, clause in rows:
            if constraint.startswith(_NOT_NULL_CHECK):
                continue
            result[(None, table)].append({"name": constraint, "sqltext": clause})
        return result.items()

    @_keyed_as_requested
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
            f"FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = {self._schema} "
            f"AND {self._in_names('TABLE_NAME')}",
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
                parsed = self._parse_row_deletion(policy)
                if parsed:
                    options["spanner_row_deletion_policy"] = parsed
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

    def get_vector_indexes(
        self, connection: Any, table_name: str, **kw: Any
    ) -> list[dict[str, Any]]:
        """Return the vector indexes of a table.

        Args:
            connection: A synchronous SQLAlchemy connection (inside ``run_sync``).
            table_name: The table. On GoogleSQL its case does not matter.
            **kw: Passed by the inspector, such as ``info_cache``.

        Returns:
            One dict per index with ``name``, ``column_names`` and ``storing``.
        """
        stored = self._stored_names(connection, [table_name], kw.get("info_cache"))
        grouped: dict[str, dict[str, Any]] = {}
        for _, index, _, _, _, column, position, _, _ in self._index_rows(
            connection, [stored.get(table_name, table_name)], (self._vector_index_type,)
        ):
            entry = grouped.setdefault(index, {"name": index, "column_names": [], "storing": []})
            entry["column_names" if position is not None else "storing"].append(column)
        return list(grouped.values())

    def get_property_graph_names(
        self, connection: Any, schema: str | None = None, **kw: Any
    ) -> list[str]:
        """Return the names of the property graphs of the default schema.

        Graphs are not tables: ``get_table_names`` does not list them. A
        PostgreSQL-dialect database has none.

        Args:
            connection: A synchronous SQLAlchemy connection (inside ``run_sync``).
            schema: Unused; only the default schema is reflected.
            **kw: Passed by the inspector, unused.

        Returns:
            The graph names, sorted.
        """
        if not self._has_property_graphs:
            return []
        rows = self._query(
            connection,
            "SELECT PROPERTY_GRAPH_NAME FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS "
            f"WHERE PROPERTY_GRAPH_SCHEMA = {self._schema} ORDER BY PROPERTY_GRAPH_NAME",
        )
        return [row[0] for row in rows]

    def has_property_graph(
        self, connection: Any, graph_name: str, schema: str | None = None, **kw: Any
    ) -> bool:
        """Return whether the default schema has a property graph of that name.

        Args:
            connection: A synchronous SQLAlchemy connection (inside ``run_sync``).
            graph_name: The graph; its case does not matter.
            schema: Unused; only the default schema is reflected.
            **kw: Passed by the inspector, unused.

        Returns:
            Whether the graph exists. Always ``False`` on PostgreSQL-dialect databases.
        """
        if not self._has_property_graphs:
            return False
        rows = self._query(
            connection,
            "SELECT 1 FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS "
            f"WHERE PROPERTY_GRAPH_SCHEMA = {self._schema} "
            f"AND {self._name_is('PROPERTY_GRAPH_NAME')}",
            {"name": graph_name},
        )
        return bool(rows)

    def get_property_graph(
        self, connection: Any, graph_name: str, schema: str | None = None, **kw: Any
    ) -> ReflectedPropertyGraph:
        """Reflect one property graph.

        Args:
            connection: A synchronous SQLAlchemy connection (inside ``run_sync``).
            graph_name: The graph; its case does not matter.
            schema: Unused; only the default schema is reflected.
            **kw: Passed by the inspector, unused.

        Returns:
            The graph, with every list in a stable order. See
            :class:`~aiospanner.sqlalchemy.graph_reflection.ReflectedPropertyGraph`.

        Raises:
            NoSuchPropertyGraphError: If there is no such graph.
        """
        if self._has_property_graphs:
            rows = self._query(
                connection,
                "SELECT PROPERTY_GRAPH_NAME, PROPERTY_GRAPH_METADATA_JSON "
                "FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS "
                f"WHERE PROPERTY_GRAPH_SCHEMA = {self._schema} "
                f"AND {self._name_is('PROPERTY_GRAPH_NAME')}",
                {"name": graph_name},
            )
            if rows:
                return parse_property_graph(rows[0][0], rows[0][1])
        raise NoSuchPropertyGraphError(graph_name)

    def get_property_graphs(
        self, connection: Any, schema: str | None = None, **kw: Any
    ) -> list[ReflectedPropertyGraph]:
        """Reflect every property graph of the default schema.

        Args:
            connection: A synchronous SQLAlchemy connection (inside ``run_sync``).
            schema: Unused; only the default schema is reflected.
            **kw: Passed by the inspector, unused.

        Returns:
            The graphs, sorted by name; empty on PostgreSQL-dialect databases.
        """
        if not self._has_property_graphs:
            return []
        rows = self._query(
            connection,
            "SELECT PROPERTY_GRAPH_NAME, PROPERTY_GRAPH_METADATA_JSON "
            "FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS "
            f"WHERE PROPERTY_GRAPH_SCHEMA = {self._schema} ORDER BY PROPERTY_GRAPH_NAME",
        )
        return [parse_property_graph(name, metadata) for name, metadata in rows]
