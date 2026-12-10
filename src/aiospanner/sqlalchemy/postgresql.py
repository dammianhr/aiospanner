"""The dialect for Spanner databases created with the PostgreSQL interface.

Select it with ``?dialect=postgresql`` in the URL::

    spanner+aiospanner:///projects/p/instances/i/databases/d?dialect=postgresql

It is the same ``spanner`` dialect with PostgreSQL SQL: ``$1`` parameters
(``numeric_dollar``, sent to Spanner as ``p1``, ``p2``...), double-quoted
identifiers, ``RETURNING``, PostgreSQL column types and DDL. The SQL compiler
builds on SQLAlchemy's own PostgreSQL compiler, and the DDL compiler on the
GoogleSQL one, which already validates what Spanner can create.

Spanner supports a subset of PostgreSQL, and the compilers refuse or rewrite
what it lacks:

- ``bigint``, ``double precision``, ``real``, ``numeric`` (without precision or
  scale in DDL), ``varchar``/``text``, ``bytea``, ``boolean``, ``date``,
  ``timestamptz``, ``jsonb``, ``uuid`` and one-dimensional arrays. ``integer``
  and ``smallint`` columns become ``bigint``; ``TIME`` and ``INTERVAL`` have no
  column type.
- ``random()`` does not exist, ``char_length()`` is ``length()``, and
  ``LIMIT ALL`` is not written: an offset stands alone.
- ``UPDATE`` and ``DELETE`` without a filter get ``WHERE true``.
- Primary keys go inside ``CREATE TABLE``; unique constraints become unique
  indexes that skip ``NULL`` rows (``WHERE col IS NOT NULL``), ``STORING``
  becomes ``INCLUDE``, and ``spanner_row_deletion_policy`` becomes ``TTL``.
- Foreign keys cannot be ``NOT ENFORCED``.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import math
import uuid
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from google.cloud.spanner_v1 import TypeCode, param_types
from google.cloud.spanner_v1.types import Type
from sqlalchemy import exc, schema, true
from sqlalchemy import types as sqltypes
from sqlalchemy.dialects.postgresql.base import PGCompiler, PGIdentifierPreparer
from sqlalchemy.engine import default
from sqlalchemy.engine.url import URL
from sqlalchemy.sql import compiler
from sqlalchemy.sql.elements import BindParameter

from aiospanner.sqlalchemy import types as spanner_types
from aiospanner.sqlalchemy.compiler import SpannerDDLCompiler, for_update_text, quote_force_index
from aiospanner.sqlalchemy.dialect import (
    AsyncAdaptSpannerDbapi,
    SpannerDialect,
    SpannerExecutionContext,
    is_row_at_a_time,
)
from aiospanner.sqlalchemy.reflection import parse_pg_row_deletion, parse_pg_spanner_type
from aiospanner.sqlalchemy.types import STRING_MAX_LENGTH, spanner_param_type

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.engine.interfaces import (
        DBAPICursor,
        ExecutionContext,
        _DBAPIMultiExecuteParams,
        _GenericSetInputSizesType,
    )
    from sqlalchemy.sql.compiler import _InsertManyValuesBatch

__all__ = [
    "SpannerPGDDLCompiler",
    "SpannerPGDialect",
    "SpannerPGSQLCompiler",
    "SpannerPGTypeCompiler",
    "pg_quote_string",
    "render_pg_literal",
]

_PG_TYPE_NAMES = {
    TypeCode.INT64: "bigint",
    TypeCode.FLOAT64: "double precision",
    TypeCode.FLOAT32: "real",
    TypeCode.NUMERIC: "numeric",
    TypeCode.STRING: "character varying",
    TypeCode.BYTES: "bytea",
    TypeCode.BOOL: "boolean",
    TypeCode.DATE: "date",
    TypeCode.TIMESTAMP: "timestamptz",
    TypeCode.JSON: "jsonb",
    TypeCode.UUID: "uuid",
}
"""PostgreSQL names of the Spanner types a literal can be cast to."""


def pg_quote_string(value: str) -> str:
    """Render a PostgreSQL string literal.

    Backslashes are literal in a standard string, so only the quote is doubled.

    Args:
        value: The string.

    Returns:
        The quoted literal.

    Raises:
        sqlalchemy.exc.CompileError: If the string holds a NUL character, which
            PostgreSQL strings cannot.
    """
    if "\x00" in value:
        raise exc.CompileError("a PostgreSQL string cannot contain a NUL character")
    return "'" + value.replace("'", "''") + "'"


def render_pg_literal(value: Any, spanner_type: Type | None = None) -> str:
    """Render a Python value as a PostgreSQL literal.

    Args:
        value: The value as it would be bound as a parameter: ``JSON`` values
            are already serialized to text.
        spanner_type: The Spanner type of the value, or ``None`` when unknown.

    Returns:
        The literal SQL. Values whose literal does not state the type are cast
        (``'1.5'::numeric``, ``'...'::jsonb``), and arrays are cast to their
        element type, since an array of untyped literals is not coerced.

    Raises:
        sqlalchemy.exc.CompileError: For values without a literal form.
    """
    if value is None:
        return "NULL"
    code = spanner_type.code if spanner_type is not None else None
    if code == TypeCode.JSON:
        text = value if isinstance(value, str) else json.dumps(value)
        return f"{pg_quote_string(text)}::jsonb"
    if code == TypeCode.ARRAY:
        element = spanner_type.array_element_type  # type: ignore[union-attr]
        name = _PG_TYPE_NAMES.get(element.code)
        if name is None:
            raise exc.CompileError(f"no PostgreSQL array literal of {TypeCode(element.code).name}")
        items = ", ".join(render_pg_literal(item, element) for item in value)
        return f"ARRAY[{items}]::{name}[]"
    if code in (TypeCode.FLOAT64, TypeCode.FLOAT32) and type(value) is int:
        value = float(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isfinite(value):
            return repr(value)
        name = "real" if code == TypeCode.FLOAT32 else "float8"
        literal = "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
        return f"'{literal}'::{name}"
    if isinstance(value, decimal.Decimal):
        return f"'{value}'::numeric"
    if isinstance(value, str):
        return pg_quote_string(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return f"'\\x{bytes(value).hex()}'::bytea"
    if isinstance(value, dt.datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
        return f"'{aware.isoformat()}'::timestamptz"
    if isinstance(value, dt.date):
        return f"'{value.isoformat()}'::date"
    if isinstance(value, uuid.UUID):
        return f"'{value}'::uuid"
    if isinstance(value, Mapping):
        return f"{pg_quote_string(json.dumps(dict(value)))}::jsonb"
    if isinstance(value, list | tuple):
        if not value:
            raise exc.CompileError("an empty array literal needs a declared element type")
        return "ARRAY[" + ", ".join(render_pg_literal(item) for item in value) + "]"
    raise exc.CompileError(f"no PostgreSQL literal for {type(value).__name__} values")


class SpannerPGTypeCompiler(compiler.GenericTypeCompiler):
    """Maps SQLAlchemy types to the column types of a PostgreSQL-dialect database."""

    def _sized(self, type_: Any, maximum: int = STRING_MAX_LENGTH) -> str:
        length = getattr(type_, "length", None)
        if length is None:
            return "character varying"
        return "text" if length > maximum else f"character varying({length})"

    def visit_INT64(self, type_: Any, **kw: Any) -> str:
        """``bigint``: Spanner has no narrower integers."""
        return "bigint"

    visit_INTEGER = visit_BIGINT = visit_SMALLINT = visit_INT64
    visit_integer = visit_big_integer = visit_small_integer = visit_INT64

    def visit_FLOAT64(self, type_: Any, **kw: Any) -> str:
        """``double precision``."""
        return "double precision"

    visit_FLOAT = visit_DOUBLE = visit_DOUBLE_PRECISION = visit_FLOAT64
    visit_float = visit_double = visit_FLOAT64

    def visit_FLOAT32(self, type_: Any, **kw: Any) -> str:
        """``real``."""
        return "real"

    visit_REAL = visit_FLOAT32

    def visit_NUMERIC(self, type_: Any, **kw: Any) -> str:
        """``numeric``: DDL takes no precision or scale."""
        return "numeric"

    visit_DECIMAL = visit_numeric = visit_NUMERIC

    def visit_STRING(self, type_: Any, **kw: Any) -> str:
        """``character varying(N)``, or ``text`` past the largest length."""
        return self._sized(type_)

    visit_VARCHAR = visit_NVARCHAR = visit_CHAR = visit_NCHAR = visit_STRING
    visit_string = visit_unicode = visit_STRING

    def visit_TEXT(self, type_: Any, **kw: Any) -> str:
        """``text``."""
        return "text"

    visit_CLOB = visit_text = visit_unicode_text = visit_TEXT

    def visit_enum(self, type_: Any, **kw: Any) -> str:
        """Enums are stored as ``character varying``."""
        return self._sized(type_)

    def visit_BYTES(self, type_: Any, **kw: Any) -> str:
        """``bytea``."""
        return "bytea"

    visit_BLOB = visit_BINARY = visit_VARBINARY = visit_BYTES
    visit_large_binary = visit_BYTES

    def visit_BOOL(self, type_: Any, **kw: Any) -> str:
        """``boolean``."""
        return "boolean"

    visit_BOOLEAN = visit_boolean = visit_BOOL

    def visit_DATE(self, type_: Any, **kw: Any) -> str:
        """``date``."""
        return "date"

    visit_date = visit_DATE

    def visit_TIMESTAMP(self, type_: Any, **kw: Any) -> str:
        """``timestamptz``: Spanner timestamps are absolute."""
        return "timestamptz"

    visit_DATETIME = visit_datetime = visit_TIMESTAMP

    def visit_TIME(self, type_: Any, **kw: Any) -> str:
        """Spanner has no time-of-day type."""
        raise exc.CompileError("Spanner has no TIME type; use TIMESTAMPTZ or VARCHAR")

    visit_time = visit_TIME

    def visit_interval(self, type_: Any, **kw: Any) -> str:
        """``interval`` exists in queries, but not as a column type."""
        raise exc.CompileError("Spanner has no INTERVAL column type")

    def visit_JSON(self, type_: Any, **kw: Any) -> str:
        """``jsonb``."""
        return "jsonb"

    visit_json = visit_JSON

    def visit_UUID(self, type_: Any, **kw: Any) -> str:
        """``uuid``."""
        return "uuid"

    visit_uuid = visit_UUID

    def visit_ARRAY(self, type_: Any, **kw: Any) -> str:
        """``T[]``; Spanner has no nested arrays."""
        if getattr(type_, "dimensions", None) not in (None, 1):
            raise exc.CompileError("Spanner arrays have one dimension")
        return f"{self.process(type_.item_type, **kw)}[]"

    def visit_VECTOR(self, type_: Any, **kw: Any) -> str:
        """``real[] vector length N``."""
        element = "real" if type_.element == "FLOAT32" else "double precision"
        return f"{element}[] vector length {int(type_.dimensions)}"


class SpannerPGSQLCompiler(PGCompiler):
    """Compiles SQL expressions to the PostgreSQL SQL that Spanner accepts."""

    def limit_clause(self, select: Any, **kw: Any) -> str:
        """Render ``LIMIT`` and ``OFFSET``; an offset needs no ``LIMIT ALL``.

        Spanner rejects a bound ``OFFSET`` parameter in a query without
        ``LIMIT``, so a lone offset is rendered as a literal when the statement
        executes (the cached SQL text still takes any offset value).
        """
        text = ""
        limit, offset = select._limit_clause, select._offset_clause
        if limit is not None:
            text += "\n LIMIT " + self.process(limit, **kw)
        if offset is not None:
            if limit is None and isinstance(offset, BindParameter):
                offset = offset.render_literal_execute()
            text += "\n OFFSET " + self.process(offset, **kw)
        return text

    def for_update_clause(self, select: Any, **kw: Any) -> str:
        """Render ``FOR UPDATE``; Spanner has no ``NOWAIT``, ``SKIP LOCKED`` or ``OF``.

        Raises:
            sqlalchemy.exc.CompileError: If the statement asks for an option Spanner
                does not have.
        """
        return for_update_text(select)

    def visit_delete(self, delete_stmt: Any, **kw: Any) -> str:
        """Add ``WHERE true`` to an unfiltered DELETE."""
        if not delete_stmt._where_criteria:
            delete_stmt = delete_stmt.where(true())
        return str(super().visit_delete(delete_stmt, **kw))

    def visit_update(self, update_stmt: Any, **kw: Any) -> str:
        """Add ``WHERE true`` to an unfiltered UPDATE, which Spanner requires."""
        if not update_stmt._where_criteria:
            update_stmt = update_stmt.where(true())
        return str(super().visit_update(update_stmt, **kw))

    def visit_empty_set_expr(self, element_types: Any, **kw: Any) -> str:
        """An empty row source for ``IN ()``: Spanner needs a ``FROM`` next to ``WHERE``."""
        columns = ", ".join(
            "CAST(NULL AS {})".format(
                self.dialect.type_compiler_instance.process(
                    sqltypes.Integer() if type_._isnull else type_
                )
            )
            for type_ in element_types or [sqltypes.Integer()]
        )
        return f"SELECT {columns} FROM (SELECT 1) AS _empty_set WHERE 1 != 1"

    def visit_char_length_func(self, fn: Any, **kw: Any) -> str:
        """``func.char_length()`` is ``length()``, which Spanner has."""
        return f"length{self.function_argspec(fn, **kw)}"

    def visit_random_func(self, fn: Any, **kw: Any) -> str:
        """Spanner has no ``random()``."""
        raise exc.CompileError("Spanner's PostgreSQL interface has no random() function")

    def render_literal_value(self, value: Any, type_: Any) -> str:
        """Render a PostgreSQL literal for offline SQL and ``literal_binds``.

        The value goes through the bind processor of its type first, so the
        literal is what a bound parameter would send.
        """
        if value is None and not type_.should_evaluate_none:
            return "NULL"
        impl = type_.dialect_impl(self.dialect)
        processor = impl.bind_processor(self.dialect)
        if processor is not None:
            value = processor(value)
        return render_pg_literal(value, spanner_param_type(impl, postgresql=True))

    def format_from_hint_text(self, sqltext: str, table: Any, hint: Any, iscrud: bool) -> str:
        """Attach a table hint as ``table /*@ hint */``, before the alias."""
        hint_text = self.get_from_hint_text(table, hint)
        if not hint_text:
            return sqltext
        name, alias_keyword, alias = sqltext.rpartition(" AS ")
        if not alias_keyword:
            return f"{sqltext} /*@ {hint_text} */"
        return f"{name} /*@ {hint_text} */{alias_keyword}{alias}"

    def get_from_hint_text(self, table: Any, text: str | None) -> str | None:
        """Quote the index of ``FORCE_INDEX=<index>``; other hints stay as written."""
        return quote_force_index(self.preparer, text)

    def get_crud_hint_text(self, table: Any, text: str | None) -> str | None:
        """Return the hint text for ``UPDATE`` and ``DELETE`` targets, index quoted."""
        return quote_force_index(self.preparer, text)

    def get_statement_hint_text(self, hint_texts: list[str]) -> str:
        """Statement hints are rendered as a prefix by :meth:`visit_select`."""
        return ""

    def visit_select(self, select_stmt: Any, **kw: Any) -> str:
        """Render a SELECT, moving statement hints to a leading ``/*@ ... */``."""
        text: str = super().visit_select(select_stmt, **kw)
        hints = [
            hint
            for dialect_name, hint in select_stmt._statement_hints
            if dialect_name in ("*", self.dialect.name)
        ]
        if hints and not self.stack:
            text = "/*@ " + ", ".join(hints) + " */ " + text
        return text


class SpannerPGDDLCompiler(SpannerDDLCompiler):
    """Compiles schema constructs to PostgreSQL-dialect Spanner DDL."""

    _postgresql = True

    def _table_statement(self, create: Any, parts: list[str], pk: str) -> str:
        table = create.element
        if_not_exists = "IF NOT EXISTS " if create.if_not_exists else ""
        columns = ",\n\t".join([*parts, f"PRIMARY KEY ({pk})"])
        return (
            f"\nCREATE TABLE {if_not_exists}{self.preparer.format_table(table)} (\n\t"
            f"{columns}\n){self.post_create_table(table)}"
        )

    def post_create_table(self, table: Any) -> str:
        """Render ``INTERLEAVE IN PARENT`` and ``TTL`` options."""
        options = table.dialect_options["spanner"]
        text = ""
        parent = options["interleave_in"]
        if parent is not None:
            parent_name = parent.name if hasattr(parent, "name") else str(parent)
            text += f"\n  INTERLEAVE IN PARENT {self.preparer.quote(parent_name)}"
            if options["interleave_on_delete_cascade"]:
                text += " ON DELETE CASCADE"
        policy = options["row_deletion_policy"]
        if policy is not None:
            column, days = policy
            text += f"\n  TTL INTERVAL '{int(days)} days' ON {self.preparer.quote(column)}"
        return text

    def _column_type(self, column: Any) -> str:
        text = super()._column_type(column)
        if column.dialect_options["spanner"]["allow_commit_timestamp"]:
            if text != "timestamptz":
                raise exc.CompileError(
                    f"column {column.name!r}: spanner_allow_commit_timestamp needs a TIMESTAMP type"
                )
            return "spanner.commit_timestamp"
        return text

    def _column_options(self, column: Any) -> str:
        return ""

    def visit_computed_column(self, generated: Any, **kw: Any) -> str:
        """``GENERATED ALWAYS AS (expr) STORED``, or ``VIRTUAL`` for ``persisted=False``."""
        expression = self.sql_compiler.process(
            generated.sqltext, include_table=False, literal_binds=True
        )
        kind = "VIRTUAL" if generated.persisted is False else "STORED"
        return f"GENERATED ALWAYS AS ({expression}) {kind}"

    def _unique_index(self, constraint: Any) -> str:
        return self._null_filtered_index(
            f"CREATE UNIQUE INDEX {self._unique_index_name(constraint)} "
            f"ON {self.preparer.format_table(constraint.table)}",
            list(constraint.columns),
        )

    def _null_filtered_index(self, prefix: str, columns: list[Any], suffix: str = "") -> str:
        """An index that leaves out the rows with a ``NULL`` in any of ``columns``."""
        names = ", ".join(self.preparer.format_column(c) for c in columns)
        predicate = " AND ".join(f"{self.preparer.format_column(c)} IS NOT NULL" for c in columns)
        return f"{prefix} ({names}){suffix} WHERE {predicate}"

    def define_constraint_cascades(self, constraint: Any) -> str:
        """``ON DELETE CASCADE``, ``SET NULL`` or ``NO ACTION``; Spanner has no ``ON UPDATE``."""
        if constraint.onupdate is not None and constraint.onupdate.upper() != "NO ACTION":
            raise exc.CompileError("Spanner foreign keys do not support ON UPDATE")
        if constraint.dialect_options["spanner"]["not_enforced"]:
            raise exc.CompileError(
                "PostgreSQL-dialect Spanner databases have no informational (NOT ENFORCED) "
                "foreign keys"
            )
        if constraint.ondelete is None:
            return ""
        action = constraint.ondelete.upper()
        if action not in ("CASCADE", "SET NULL", "NO ACTION"):
            raise exc.CompileError(
                "Spanner foreign keys support ON DELETE CASCADE, SET NULL or NO ACTION, "
                f"not {action}"
            )
        return f" ON DELETE {action}"

    def visit_create_index(self, create: Any, **kw: Any) -> str:
        """``CREATE [UNIQUE] INDEX`` with ``INCLUDE``, ``INTERLEAVE IN`` and a null filter.

        ``spanner_null_filtered`` becomes ``WHERE col IS NOT NULL`` on every
        key column. An index with ``spanner_vector=True`` renders
        ``CREATE INDEX ... USING scann`` instead.
        """
        index = create.element
        self._verify_index_table(index)
        if index.name is None:
            raise exc.CompileError("CREATE INDEX requires that the index have a name")
        options = index.dialect_options["spanner"]
        if options["vector"]:
            return self._create_vector_index(create, index, options)
        self._reject_vector_options(index, options)
        text = "CREATE "
        if index.unique:
            text += "UNIQUE "
        text += "INDEX "
        if create.if_not_exists:
            text += "IF NOT EXISTS "
        expressions = ", ".join(
            self.sql_compiler.process(expr, include_table=False, literal_binds=True)
            for expr in index.expressions
        )
        text += (
            f"{self._prepared_index_name(index)} ON "
            f"{self.preparer.format_table(index.table)} ({expressions})"
        )
        storing = options["storing"]
        if storing:
            text += " INCLUDE (" + ", ".join(self.preparer.quote(_name(c)) for c in storing) + ")"
        parent = options["interleave_in"]
        if parent is not None:
            text += f" INTERLEAVE IN {self.preparer.quote(_name(parent))}"
        if options["null_filtered"]:
            columns = list(index.expressions)
            if not all(isinstance(c, schema.Column) for c in columns):
                raise exc.CompileError(
                    f"index {index.name!r}: spanner_null_filtered needs plain columns"
                )
            predicate = " AND ".join(
                f"{self.preparer.format_column(c)} IS NOT NULL" for c in columns
            )
            text += f" WHERE {predicate}"
        return text

    def _render_vector_index(
        self,
        create: Any,
        index: Any,
        columns: list[Any],
        storing: list[str],
        predicates: list[str],
        options: list[str],
    ) -> str:
        """``CREATE INDEX ... USING scann (...) INCLUDE (...) WITH (...) WHERE ...``."""
        text = "CREATE INDEX "
        if create.if_not_exists:
            text += "IF NOT EXISTS "
        names = ", ".join(self.preparer.format_column(c) for c in columns)
        text += (
            f"{self._prepared_index_name(index)} ON "
            f"{self.preparer.format_table(index.table)} USING scann ({names})"
        )
        if storing:
            text += " INCLUDE (" + ", ".join(self.preparer.quote(c) for c in storing) + ")"
        text += " WITH (" + ", ".join(options) + ")"
        if predicates:
            text += " WHERE " + " AND ".join(
                f"{self.preparer.quote(name)} IS NOT NULL" for name in predicates
            )
        return text

    def visit_create_sequence(self, create: Any, prefix: Any = None, **kw: Any) -> str:
        """``CREATE SEQUENCE ... BIT_REVERSED_POSITIVE [START COUNTER WITH n]``."""
        sequence = create.element
        text = "CREATE SEQUENCE "
        if create.if_not_exists:
            text += "IF NOT EXISTS "
        text += self.preparer.format_sequence(sequence) + " BIT_REVERSED_POSITIVE"
        if sequence.start is not None:
            text += f" START COUNTER WITH {int(sequence.start)}"
        return text


def _name(value: Any) -> str:
    return str(getattr(value, "name", value))


class _PGNumeric(spanner_types._Numeric):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.PG_NUMERIC


class _PGJSON(spanner_types._JSON):
    def get_dbapi_type(self, dbapi: Any) -> Type:
        return param_types.PG_JSONB


class _PGArray(spanner_types._Array):
    def get_dbapi_type(self, dbapi: Any) -> Type | None:
        return spanner_param_type(self, postgresql=True)


class SpannerPGExecutionContext(SpannerExecutionContext):
    """Execution context for PostgreSQL-dialect databases.

    It differs from the GoogleSQL one only in how it fires a sequence, with
    ``nextval()``.
    """

    def fire_sequence(self, seq: Any, type_: Any) -> Any:
        return self._execute_scalar(
            f"select nextval({self.identifier_preparer._format_sequence_string_literal(seq)})",
            type_,
        )


class SpannerPGDialect(SpannerDialect):
    """SQLAlchemy 2.1 asyncio dialect for Cloud Spanner databases in PostgreSQL mode."""

    database_dialect = "postgresql"
    # SQLAlchemy looks this up on each dialect class, not through inheritance.
    supports_statement_cache = True

    paramstyle = "numeric_dollar"
    default_paramstyle = "numeric_dollar"

    statement_compiler = SpannerPGSQLCompiler
    ddl_compiler = SpannerPGDDLCompiler
    type_compiler_cls = SpannerPGTypeCompiler
    preparer = PGIdentifierPreparer
    execution_ctx_cls = SpannerPGExecutionContext
    colspecs = {  # noqa: RUF012 - SQLAlchemy reads it as a class attribute
        **spanner_types.colspecs,
        # REAL is a 4-byte float in PostgreSQL (FLOAT64 in GoogleSQL): binding
        # it as FLOAT64 compares a widened column with a double, so `r = 0.1`
        # matches no row.
        sqltypes.REAL: spanner_types._Float32,
        sqltypes.Numeric: _PGNumeric,
        sqltypes.JSON: _PGJSON,
        sqltypes.ARRAY: _PGArray,
    }

    max_identifier_length = 63
    default_schema_name = "public"
    div_is_floordiv = True

    # What SQLAlchemy's PostgreSQL compiler reads from its dialect.
    _backslash_escapes = False
    _supports_jsonb_subscripting = False
    supports_smallserial = False
    supports_virtual_generated_columns = True

    # Reflection: what differs from GoogleSQL (see aiospanner.sqlalchemy.reflection).
    _schema = "'public'"
    _vector_index_type = "ScaNN"
    _has_property_graphs = False
    _not_managed = "i.SPANNER_IS_MANAGED = 'NO'"
    _sequence_schema, _sequence_name = "SEQUENCE_SCHEMA", "SEQUENCE_NAME"
    _names_ignore_case = False  # unquoted names are folded at creation; quoted ones are exact

    @staticmethod
    def _in_names(column: str, parameter: str = "names") -> str:
        return f"{column} = ANY(:{parameter})"

    @staticmethod
    def _flag(value: Any) -> bool:
        return value is True or value == "YES"

    @staticmethod
    def _parse_type(spanner_type: str) -> sqltypes.TypeEngine[Any]:
        return parse_pg_spanner_type(spanner_type)

    @staticmethod
    def _parse_row_deletion(policy: str) -> tuple[str, int] | None:
        return parse_pg_row_deletion(policy)

    @classmethod
    def import_dbapi(cls) -> AsyncAdaptSpannerDbapi:
        """Return the adapted async DB-API module, with PostgreSQL's ``$n`` parameters."""
        return AsyncAdaptSpannerDbapi(paramstyle="numeric_dollar")

    @classmethod
    def get_dialect_cls(cls, url: URL) -> type[SpannerDialect]:
        """This dialect serves the URL."""
        return cls

    def _get_default_schema_name(self, connection: Any) -> str:
        return "public"

    def do_set_input_sizes(self, cursor: Any, list_of_tuples: Any, context: Any) -> None:
        """Pass the Spanner type of every parameter to the cursor, as ``p1``, ``p2``..."""
        cursor.setinputsizes(
            {f"p{position}": dbtype for position, (_, dbtype, _) in enumerate(list_of_tuples, 1)}
        )

    def _deliver_insertmanyvalues_batches(
        self,
        connection: Connection,
        cursor: DBAPICursor,
        statement: str,
        parameters: _DBAPIMultiExecuteParams,
        generic_setinputsizes: _GenericSetInputSizesType | None,
        context: ExecutionContext,
    ) -> Iterator[_InsertManyValuesBatch]:
        """Give each insertmanyvalues batch the input sizes of its own parameters.

        Workaround for SQLAlchemy 2.1 (private API; the dependency is pinned
        below 2.2): for a positional paramstyle the base generator repeats the
        whole list of input sizes once per row, but a statement has parameters
        outside ``VALUES`` (in ``RETURNING``, for example) that appear only
        once, ahead of the rows: ``numeric_dollar`` numbers the parameters of
        ``VALUES`` last. The sizes of a batch are then the sizes of the
        parameters outside ``VALUES``, followed by those of one row, once per
        row. Batches that SQLAlchemy sends one row at a time keep the
        statement's own input sizes.
        """
        sizes = list(generic_setinputsizes or ())
        compiled: Any = context.compiled
        imv = getattr(compiled, "_insertmanyvalues", None)
        batches = default.DefaultDialect._deliver_insertmanyvalues_batches(
            self, connection, cursor, statement, parameters, generic_setinputsizes, context
        )
        for batch in batches:
            if not sizes or imv is None or is_row_at_a_time(batch):
                yield batch
                continue
            outside = len(sizes) - imv.num_positional_params_counted
            processed = sizes[:outside] + sizes[outside:] * batch.current_batch_size
            yield batch._replace(processed_setinputsizes=processed)
