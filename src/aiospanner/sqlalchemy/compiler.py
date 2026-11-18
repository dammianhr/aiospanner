"""SQL, DDL and type compilers for the GoogleSQL dialect of Spanner."""

from __future__ import annotations

import base64
import datetime as dt
import decimal
import json
import math
import re
import uuid
from typing import Any

from google.cloud.spanner_v1 import TypeCode
from google.cloud.spanner_v1.types import Type
from sqlalchemy import exc, schema, true
from sqlalchemy import types as sqltypes
from sqlalchemy.sql import compiler

from aiospanner.sqlalchemy.types import BYTES_MAX_LENGTH, STRING_MAX_LENGTH, spanner_param_type

__all__ = [
    "RESERVED_WORDS",
    "SpannerDDLCompiler",
    "SpannerIdentifierPreparer",
    "SpannerSQLCompiler",
    "SpannerTypeCompiler",
    "quote_string",
    "render_literal",
    "render_typed_literal",
]

_BIND_TEMPLATE = "@%(name)s"
_INT64_MAX = 9_223_372_036_854_775_807

RESERVED_WORDS = frozenset(
    [
        "all",
        "and",
        "any",
        "array",
        "as",
        "asc",
        "assert_rows_modified",
        "at",
        "between",
        "by",
        "case",
        "cast",
        "collate",
        "contains",
        "create",
        "cross",
        "cube",
        "current",
        "default",
        "define",
        "desc",
        "distinct",
        "else",
        "end",
        "enum",
        "escape",
        "except",
        "exclude",
        "exists",
        "extract",
        "false",
        "fetch",
        "following",
        "for",
        "from",
        "full",
        "graph_table",
        "group",
        "grouping",
        "groups",
        "hash",
        "having",
        "if",
        "ignore",
        "in",
        "inner",
        "intersect",
        "interval",
        "into",
        "is",
        "join",
        "lateral",
        "left",
        "like",
        "limit",
        "lookup",
        "merge",
        "natural",
        "new",
        "no",
        "not",
        "null",
        "nulls",
        "of",
        "on",
        "or",
        "order",
        "outer",
        "over",
        "partition",
        "preceding",
        "proto",
        "range",
        "recursive",
        "respect",
        "right",
        "rollup",
        "rows",
        "select",
        "set",
        "some",
        "struct",
        "tablesample",
        "then",
        "to",
        "treat",
        "true",
        "unbounded",
        "union",
        "unnest",
        "using",
        "when",
        "where",
        "window",
        "with",
        "within",
    ]
)
"""GoogleSQL reserved keywords; identifiers that match one are quoted.

The list follows
https://cloud.google.com/spanner/docs/reference/standard-sql/lexical#reserved_keywords.
"""


def quote_string(value: str) -> str:
    """Render a GoogleSQL string literal.

    GoogleSQL escapes with backslashes; the standard ``''`` doubling is not
    supported.

    Args:
        value: The string.

    Returns:
        The quoted literal.
    """
    escaped = (
        value.replace("\\", "\\\\")
        .replace("'", "\\'")
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
        .replace("\x00", "\\x00")
    )
    return f"'{escaped}'"


def render_literal(value: Any) -> str:
    """Render a Python value as a GoogleSQL literal.

    Args:
        value: A scalar, a list or a mapping (rendered as ``JSON``).

    Returns:
        The literal SQL.

    Raises:
        sqlalchemy.exc.CompileError: For values without a literal form.
    """
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "CAST('nan' AS FLOAT64)"
        if math.isinf(value):
            return "CAST('inf' AS FLOAT64)" if value > 0 else "CAST('-inf' AS FLOAT64)"
        return repr(value)
    if isinstance(value, decimal.Decimal):
        return f"NUMERIC '{value}'"
    if isinstance(value, str):
        return quote_string(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return f"FROM_BASE64('{base64.b64encode(bytes(value)).decode('ascii')}')"
    if isinstance(value, dt.datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=dt.UTC)
        return f"TIMESTAMP '{aware.isoformat()}'"
    if isinstance(value, dt.date):
        return f"DATE '{value.isoformat()}'"
    if isinstance(value, uuid.UUID):
        return f"CAST('{value}' AS UUID)"
    if isinstance(value, dict):
        return f"JSON {quote_string(json.dumps(value))}"
    if isinstance(value, list | tuple):
        return "[" + ", ".join(render_literal(item) for item in value) + "]"
    raise exc.CompileError(f"no GoogleSQL literal for {type(value).__name__} values")


def render_typed_literal(value: Any, spanner_type: Type | None) -> str:
    """Render a value as a GoogleSQL literal of a known Spanner type.

    Args:
        value: The value as it would be bound as a parameter: ``JSON`` values
            are already serialized to text.
        spanner_type: The Spanner type of the value, or ``None`` when unknown.

    Returns:
        The literal SQL. ``JSON`` renders as ``JSON '...'`` and arrays carry
        their element type (``ARRAY<FLOAT32>[...]``): an untyped ``[...]``
        literal is ``ARRAY<FLOAT64>`` or ``ARRAY<INT64>``, which Spanner does not
        coerce to other element types.

    Raises:
        sqlalchemy.exc.CompileError: For values without a literal form.
    """
    if value is None:
        return "NULL"
    if spanner_type is None:
        return render_literal(value)
    code = spanner_type.code
    if code == TypeCode.JSON:
        return f"JSON {quote_string(value if isinstance(value, str) else json.dumps(value))}"
    if code == TypeCode.ARRAY:
        element = spanner_type.array_element_type
        items = ", ".join(render_typed_literal(item, element) for item in value)
        return f"ARRAY<{TypeCode(element.code).name}>[{items}]"
    if code == TypeCode.FLOAT32 and isinstance(value, float) and not math.isfinite(value):
        return render_literal(value).replace("FLOAT64", "FLOAT32")
    return render_literal(value)


class SpannerIdentifierPreparer(compiler.IdentifierPreparer):
    """Quotes identifiers with backticks when they are reserved or unusual."""

    reserved_words = RESERVED_WORDS
    illegal_initial_characters = compiler.ILLEGAL_INITIAL_CHARACTERS
    legal_characters = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

    def __init__(self, dialect: Any) -> None:
        super().__init__(dialect, initial_quote="`", escape_quote="\\`")

    def _requires_quotes(self, value: str) -> bool:
        lowered = value.lower()
        return (
            lowered in self.reserved_words
            or value[0] in self.illegal_initial_characters
            or not self.legal_characters.match(value)
        )


class SpannerSQLCompiler(compiler.SQLCompiler):
    """Compiles SQL expressions to GoogleSQL with ``@name`` parameters."""

    # SQLAlchemy assigns both attributes in __init__ from the dialect's
    # paramstyle; these data descriptors keep the GoogleSQL ``@name`` form.
    bindtemplate = property(lambda self: _BIND_TEMPLATE, lambda self, value: None)
    compilation_bindtemplate = property(lambda self: _BIND_TEMPLATE, lambda self, value: None)

    def limit_clause(self, select: Any, **kw: Any) -> str:
        """Render ``LIMIT``/``OFFSET``; GoogleSQL needs a ``LIMIT`` before ``OFFSET``."""
        text = ""
        if select._limit_clause is not None:
            text += "\n LIMIT " + self.process(select._limit_clause, **kw)
        if select._offset_clause is not None:
            if select._limit_clause is None:
                text += f"\n LIMIT {_INT64_MAX}"
            text += " OFFSET " + self.process(select._offset_clause, **kw)
        return text

    def returning_clause(self, stmt: Any, returning_cols: Any, **kw: Any) -> str:
        """Render ``RETURNING`` as GoogleSQL ``THEN RETURN``."""
        text = super().returning_clause(stmt, returning_cols, **kw)
        return "THEN RETURN " + text.removeprefix("RETURNING ")

    def for_update_clause(self, select: Any, **kw: Any) -> str:
        """Render ``FOR UPDATE``; Spanner has no ``NOWAIT``, ``SKIP LOCKED`` or ``OF``."""
        return " FOR UPDATE"

    def format_from_hint_text(self, sqltext: str, table: Any, hint: Any, iscrud: bool) -> str:
        """Attach a table hint as ``table@{hint}``."""
        hint_text = self.get_from_hint_text(table, hint)
        return f"{sqltext}@{{{hint_text}}}" if hint_text else sqltext

    def get_from_hint_text(self, table: Any, text: str | None) -> str | None:
        """Return the hint text unchanged, for example ``FORCE_INDEX=my_index``."""
        return text

    def get_crud_hint_text(self, table: Any, text: str | None) -> str | None:
        """Return the hint text unchanged for ``UPDATE`` and ``DELETE`` targets."""
        return text

    def get_statement_hint_text(self, hint_texts: list[str]) -> str:
        """Statement hints are rendered as a prefix by :meth:`visit_select`."""
        return ""

    def visit_select(self, select_stmt: Any, **kw: Any) -> str:
        """Render a SELECT, moving statement hints to a leading ``@{...}``."""
        text: str = super().visit_select(select_stmt, **kw)
        toplevel = not self.stack
        hints = [
            hint
            for dialect_name, hint in select_stmt._statement_hints
            if dialect_name in ("*", self.dialect.name)
        ]
        if hints and toplevel:
            text = "@{" + ", ".join(hints) + "} " + text
        return text

    def visit_delete(self, delete_stmt: Any, **kw: Any) -> str:
        """Add ``WHERE TRUE`` to an unfiltered DELETE; GoogleSQL requires a WHERE."""
        if not delete_stmt._where_criteria:
            delete_stmt = delete_stmt.where(true())
        return str(super().visit_delete(delete_stmt, **kw))

    def visit_update(self, update_stmt: Any, **kw: Any) -> str:
        """Add ``WHERE TRUE`` to an unfiltered UPDATE; GoogleSQL requires a WHERE."""
        if not update_stmt._where_criteria:
            update_stmt = update_stmt.where(true())
        return str(super().visit_update(update_stmt, **kw))

    def visit_mod_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """GoogleSQL has no ``%`` operator: render ``MOD(x, y)``."""
        return f"MOD({self.process(binary.left, **kw)}, {self.process(binary.right, **kw)})"

    def visit_floordiv_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """Integer floor division is ``DIV``; anything else floors a FLOAT64 division."""
        left, right = self.process(binary.left, **kw), self.process(binary.right, **kw)
        if isinstance(binary.left.type, sqltypes.Integer) and isinstance(
            binary.right.type, sqltypes.Integer
        ):
            return f"DIV({left}, {right})"
        return f"FLOOR({left} / {right})"

    def visit_ilike_op_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """``ILIKE`` as ``LOWER(x) LIKE LOWER(y)``."""
        escape = binary.modifiers.get("escape")
        left, right = self.process(binary.left, **kw), self.process(binary.right, **kw)
        text = f"LOWER({left}) LIKE LOWER({right})"
        return text + (f" ESCAPE {render_literal(escape)}" if escape else "")

    def visit_not_ilike_op_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """``NOT ILIKE`` as ``LOWER(x) NOT LIKE LOWER(y)``."""
        escape = binary.modifiers.get("escape")
        text = (
            f"LOWER({self.process(binary.left, **kw)}) NOT LIKE "
            f"LOWER({self.process(binary.right, **kw)})"
        )
        return text + (f" ESCAPE {render_literal(escape)}" if escape else "")

    def _regexp_pattern(self, binary: Any, **kw: Any) -> str:
        pattern = self.process(binary.right, **kw)
        flags = binary.modifiers.get("flags")
        if flags:
            return f"CONCAT({quote_string('(?' + flags + ')')}, {pattern})"
        return pattern

    def visit_regexp_match_op_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """``regexp_match`` as RE2 ``REGEXP_CONTAINS``; flags become ``(?flags)``."""
        value = self.process(binary.left, **kw)
        return f"REGEXP_CONTAINS({value}, {self._regexp_pattern(binary, **kw)})"

    def visit_not_regexp_match_op_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """``NOT REGEXP_CONTAINS``."""
        return "NOT " + self.visit_regexp_match_op_binary(binary, operator, **kw)

    def visit_regexp_replace_op_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """``REGEXP_REPLACE(value, pattern, replacement)``."""
        pattern, replacement = binary.right.clauses
        flags = binary.modifiers.get("flags")
        rendered_pattern = self.process(pattern, **kw)
        if flags:
            rendered_pattern = f"CONCAT({quote_string('(?' + flags + ')')}, {rendered_pattern})"
        return (
            f"REGEXP_REPLACE({self.process(binary.left, **kw)}, {rendered_pattern}, "
            f"{self.process(replacement, **kw)})"
        )

    def visit_empty_set_expr(self, element_types: Any, **kw: Any) -> str:
        """An empty row source for ``IN ()`` against a subquery."""
        columns = ", ".join("NULL" for _ in element_types) or "NULL"
        return f"SELECT {columns} FROM UNNEST(ARRAY<INT64>[]) WHERE FALSE"

    def visit_sequence(self, sequence: Any, **kw: Any) -> str:
        """Next value of a bit-reversed sequence."""
        return f"GET_NEXT_SEQUENCE_VALUE(SEQUENCE {self.preparer.format_sequence(sequence)})"

    def visit_now_func(self, fn: Any, **kw: Any) -> str:
        """``func.now()`` is ``CURRENT_TIMESTAMP()``."""
        return "CURRENT_TIMESTAMP()"

    def visit_current_timestamp_func(self, fn: Any, **kw: Any) -> str:
        """``CURRENT_TIMESTAMP()``."""
        return "CURRENT_TIMESTAMP()"

    def visit_localtimestamp_func(self, fn: Any, **kw: Any) -> str:
        """Spanner timestamps carry no zone: ``CURRENT_TIMESTAMP()``."""
        return "CURRENT_TIMESTAMP()"

    def visit_current_date_func(self, fn: Any, **kw: Any) -> str:
        """``CURRENT_DATE()``."""
        return "CURRENT_DATE()"

    def visit_char_length_func(self, fn: Any, **kw: Any) -> str:
        """``CHAR_LENGTH(x)``."""
        return f"CHAR_LENGTH{self.function_argspec(fn, **kw)}"

    def visit_random_func(self, fn: Any, **kw: Any) -> str:
        """``func.random()`` is ``RAND()``."""
        return "RAND()"

    def visit_json_getitem_op_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """``json_col[key]`` with a cast when the expression is typed."""
        expression = f"{self.process(binary.left, **kw)}[{self.process(binary.right, **kw)}]"
        return _cast_json(expression, binary.type)

    def visit_json_path_getitem_op_binary(self, binary: Any, operator: Any, **kw: Any) -> str:
        """``json_col[("a", 0)]`` as ``JSON_QUERY(json_col, '$.a[0]')``."""
        path = binary.right.effective_value
        if path is None:
            raise exc.CompileError("JSON path operations need a literal path")
        expression = (
            f"JSON_QUERY({self.process(binary.left, **kw)}, {quote_string(json_path(path))})"
        )
        return _cast_json(expression, binary.type)

    def render_literal_value(self, value: Any, type_: Any) -> str:
        """Render a GoogleSQL literal for offline SQL and ``literal_binds``.

        The value goes through the bind processor of its type first, so the
        literal is what a bound parameter would send: enums as their stored
        string, ``JSON`` serialized, vectors as typed arrays.
        """
        if value is None and not type_.should_evaluate_none:
            return "NULL"
        # The dialect implementation, not the declared type, decides both the
        # conversion and the Spanner type: a variant or a TypeDecorator can
        # swap the type for this dialect.
        impl = type_.dialect_impl(self.dialect)
        processor = impl.bind_processor(self.dialect)
        if processor is not None:
            value = processor(value)
        return render_typed_literal(value, spanner_param_type(impl))


def json_path(elements_: Any) -> str:
    """Build a JSONPath such as ``$.a[0]."b c"`` from path elements.

    Args:
        elements_: Keys (``str``) and indexes (``int``).

    Returns:
        The JSONPath expression.
    """
    path = "$"
    for element in elements_:
        if isinstance(element, int):
            path += f"[{element}]"
        elif re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", element):
            path += f".{element}"
        else:
            path += "." + json.dumps(element)
    return path


def _cast_json(expression: str, type_: Any) -> str:
    if isinstance(type_, sqltypes.JSON) or type_._type_affinity is sqltypes.JSON:
        return expression
    if isinstance(type_, sqltypes.Boolean):
        return f"BOOL({expression})"
    if isinstance(type_, sqltypes.Integer):
        return f"INT64({expression})"
    if isinstance(type_, sqltypes.Float | sqltypes.Numeric):
        return f"FLOAT64({expression})"
    if isinstance(type_, sqltypes.String):
        return f"STRING({expression})"
    return expression


class SpannerDDLCompiler(compiler.DDLCompiler):
    """Compiles schema constructs to Spanner DDL."""

    def visit_create_table(self, create: Any, **kw: Any) -> str:
        """``CREATE TABLE`` with the primary key after the column list.

        Unique constraints become ``CREATE UNIQUE NULL_FILTERED INDEX``
        statements appended after the table, separated by ``;``: Spanner has
        no unique constraints, and ``NULL_FILTERED`` keeps the SQL semantics
        of allowing several rows with ``NULL``.
        """
        table = create.element
        if not table.primary_key.columns:
            raise exc.CompileError(f"Spanner table {table.name!r} needs a primary key")
        preparer = self.preparer
        parts: list[str] = []
        for create_column in create.columns:
            column = create_column.element
            try:
                processed = self.process(create_column)
            except exc.CompileError as error:
                raise exc.CompileError(
                    f"(in table '{table.description}', column '{column.name}'): {error.args[0]}"
                ) from error
            if processed is not None:
                parts.append(processed)

        include_fks = create.include_foreign_key_constraints
        uniques: list[schema.UniqueConstraint] = []
        for constraint in table._sorted_constraints:
            if constraint is table.primary_key or not constraint._should_create_for_compiler(self):
                continue
            if isinstance(constraint, schema.UniqueConstraint):
                uniques.append(constraint)
                continue
            if isinstance(constraint, schema.ForeignKeyConstraint) and (
                (include_fks is not None and constraint not in include_fks) or constraint.use_alter
            ):
                continue
            rendered = self.process(constraint)
            if rendered:
                parts.append(rendered)

        if_not_exists = "IF NOT EXISTS " if create.if_not_exists else ""
        pk = ", ".join(preparer.format_column(c) for c in table.primary_key.columns)
        text = (
            f"\nCREATE TABLE {if_not_exists}{preparer.format_table(table)} (\n\t"
            + ",\n\t".join(parts)
            + f"\n) PRIMARY KEY ({pk}){self.post_create_table(table)}"
        )
        for constraint in uniques:
            text += ";\n" + self._unique_index(constraint)
        return text

    def post_create_table(self, table: Any) -> str:
        """Render ``INTERLEAVE IN PARENT`` and ``ROW DELETION POLICY`` options."""
        options = table.dialect_options["spanner"]
        text = ""
        parent = options["interleave_in"]
        if parent is not None:
            parent_name = parent.name if isinstance(parent, schema.Table) else str(parent)
            text += f",\n  INTERLEAVE IN PARENT {self.preparer.quote(parent_name)}"
            if options["interleave_on_delete_cascade"]:
                text += " ON DELETE CASCADE"
        policy = options["row_deletion_policy"]
        if policy is not None:
            column, days = policy
            text += (
                f",\n  ROW DELETION POLICY (OLDER_THAN({self.preparer.quote(column)}, "
                f"INTERVAL {int(days)} DAY))"
            )
        return text

    def get_column_specification(self, column: Any, **kw: Any) -> str:
        """Column definition in Spanner's order: type, NOT NULL, default or generation, options."""
        type_text = self.dialect.type_compiler_instance.process(column.type, type_expression=column)
        spec = f"{self.preparer.format_column(column)} {type_text}"
        if not column.nullable:
            spec += " NOT NULL"
        if column.computed is not None:
            spec += " " + self.process(column.computed)
        elif column.identity is not None:
            spec += " " + self.process(column.identity)
        elif self._is_implicit_identity(column):
            spec += " GENERATED BY DEFAULT AS IDENTITY (BIT_REVERSED_POSITIVE)"
        else:
            default = self.get_column_default_string(column)
            if default is not None:
                spec += f" DEFAULT ({default})"
        if column.dialect_options["spanner"]["allow_commit_timestamp"]:
            spec += " OPTIONS (allow_commit_timestamp = true)"
        return spec

    @staticmethod
    def _is_implicit_identity(column: Any) -> bool:
        table = column.table
        return (
            table is not None
            and column is table._autoincrement_column
            and column.server_default is None
            and column.default is None
            and isinstance(column.type, sqltypes.Integer)
        )

    def visit_computed_column(self, generated: Any, **kw: Any) -> str:
        """``AS (expr) STORED``; ``persisted=False`` renders a non-stored column."""
        expression = self.sql_compiler.process(
            generated.sqltext, include_table=False, literal_binds=True
        )
        return f"AS ({expression})" + ("" if generated.persisted is False else " STORED")

    def visit_identity_column(self, identity: Any, **kw: Any) -> str:
        """``GENERATED BY DEFAULT AS IDENTITY (BIT_REVERSED_POSITIVE ...)``."""
        if identity.always:
            raise exc.CompileError("Spanner identity columns are GENERATED BY DEFAULT only")
        options = "BIT_REVERSED_POSITIVE"
        if identity.start is not None:
            options += f" START COUNTER WITH {int(identity.start)}"
        return f"GENERATED BY DEFAULT AS IDENTITY ({options})"

    def visit_primary_key_constraint(self, constraint: Any, **kw: Any) -> str:
        """The primary key is rendered after the column list, never inline."""
        return ""

    def visit_unique_constraint(self, constraint: Any, **kw: Any) -> str:
        """Unique constraints are rendered as unique indexes, never inline."""
        return ""

    def _unique_index(self, constraint: Any) -> str:
        name = constraint.name if isinstance(constraint.name, str) and constraint.name else None
        if name is None:
            columns = "_".join(c.name for c in constraint.columns)
            name = f"uq_{constraint.table.name}_{columns}"
        columns = ", ".join(self.preparer.format_column(c) for c in constraint.columns)
        return (
            f"CREATE UNIQUE NULL_FILTERED INDEX {self.preparer.quote(str(name))} "
            f"ON {self.preparer.format_table(constraint.table)} ({columns})"
        )

    def visit_add_constraint(self, create: Any, **kw: Any) -> str:
        """``ALTER TABLE ... ADD CONSTRAINT``, or a unique index for unique constraints."""
        if isinstance(create.element, schema.UniqueConstraint):
            return self._unique_index(create.element)
        return str(super().visit_add_constraint(create, **kw))

    def visit_drop_constraint(self, drop: Any, **kw: Any) -> str:
        """``ALTER TABLE ... DROP CONSTRAINT``, or ``DROP INDEX`` for unique constraints."""
        if isinstance(drop.element, schema.UniqueConstraint):
            return f"DROP INDEX {self.preparer.format_constraint(drop.element)}"
        return str(super().visit_drop_constraint(drop, **kw))

    def define_constraint_cascades(self, constraint: Any) -> str:
        """``ON DELETE CASCADE`` or ``NO ACTION``; Spanner has no ``ON UPDATE``."""
        if constraint.onupdate is not None and constraint.onupdate.upper() != "NO ACTION":
            raise exc.CompileError("Spanner foreign keys do not support ON UPDATE")
        text = ""
        if constraint.ondelete is not None:
            action = constraint.ondelete.upper()
            if action not in ("CASCADE", "NO ACTION"):
                raise exc.CompileError(
                    f"Spanner foreign keys support ON DELETE CASCADE or NO ACTION, not {action}"
                )
            text += f" ON DELETE {action}"
        if constraint.dialect_options["spanner"]["not_enforced"]:
            text += " NOT ENFORCED"
        return text

    def define_constraint_deferrability(self, constraint: Any) -> str:
        """Spanner constraints are not deferrable."""
        if constraint.deferrable or constraint.initially is not None:
            raise exc.CompileError("Spanner constraints cannot be deferrable")
        return ""

    def visit_create_index(self, create: Any, **kw: Any) -> str:
        """``CREATE [UNIQUE] [NULL_FILTERED] INDEX`` with ``STORING`` and ``INTERLEAVE IN``."""
        index = create.element
        self._verify_index_table(index)
        if index.name is None:
            raise exc.CompileError("CREATE INDEX requires that the index have a name")
        options = index.dialect_options["spanner"]
        text = "CREATE "
        if index.unique:
            text += "UNIQUE "
        if options["null_filtered"]:
            text += "NULL_FILTERED "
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
            text += " STORING (" + ", ".join(self.preparer.quote(_name(c)) for c in storing) + ")"
        parent = options["interleave_in"]
        if parent is not None:
            text += f", INTERLEAVE IN {self.preparer.quote(_name(parent))}"
        return text

    def visit_create_sequence(self, create: Any, prefix: Any = None, **kw: Any) -> str:
        """``CREATE SEQUENCE ... OPTIONS (sequence_kind = 'bit_reversed_positive')``."""
        sequence = create.element
        text = "CREATE SEQUENCE "
        if create.if_not_exists:
            text += "IF NOT EXISTS "
        text += self.preparer.format_sequence(sequence)
        options = ["sequence_kind = 'bit_reversed_positive'"]
        if sequence.start is not None:
            options.append(f"start_with_counter = {int(sequence.start)}")
        return text + " OPTIONS (" + ", ".join(options) + ")"

    def visit_set_table_comment(self, create: Any, **kw: Any) -> str:
        """Spanner has no table comments."""
        raise exc.CompileError("Spanner does not support table comments")

    def visit_set_column_comment(self, create: Any, **kw: Any) -> str:
        """Spanner has no column comments."""
        raise exc.CompileError("Spanner does not support column comments")


def _name(value: Any) -> str:
    return str(getattr(value, "name", value))


class SpannerTypeCompiler(compiler.GenericTypeCompiler):
    """Maps SQLAlchemy types to Spanner column types."""

    def _sized(self, base: str, length: int | None, maximum: int) -> str:
        return f"{base}(MAX)" if length is None or length > maximum else f"{base}({length})"

    def visit_INT64(self, type_: Any, **kw: Any) -> str:
        """``INT64``."""
        return "INT64"

    visit_INTEGER = visit_BIGINT = visit_SMALLINT = visit_INT64
    visit_integer = visit_big_integer = visit_small_integer = visit_INT64

    def visit_FLOAT64(self, type_: Any, **kw: Any) -> str:
        """``FLOAT64``."""
        return "FLOAT64"

    visit_FLOAT = visit_DOUBLE = visit_DOUBLE_PRECISION = visit_REAL = visit_FLOAT64
    visit_float = visit_double = visit_FLOAT64

    def visit_FLOAT32(self, type_: Any, **kw: Any) -> str:
        """``FLOAT32``."""
        return "FLOAT32"

    def visit_NUMERIC(self, type_: Any, **kw: Any) -> str:
        """``NUMERIC``: precision and scale are fixed by Spanner."""
        return "NUMERIC"

    visit_DECIMAL = visit_numeric = visit_NUMERIC

    def visit_STRING(self, type_: Any, **kw: Any) -> str:
        """``STRING(N)`` or ``STRING(MAX)``."""
        return self._sized("STRING", getattr(type_, "length", None), STRING_MAX_LENGTH)

    visit_VARCHAR = visit_NVARCHAR = visit_CHAR = visit_NCHAR = visit_TEXT = visit_CLOB = (
        visit_STRING
    )
    visit_string = visit_unicode = visit_text = visit_unicode_text = visit_STRING

    def visit_enum(self, type_: Any, **kw: Any) -> str:
        """Enums are stored as ``STRING``."""
        return self.visit_STRING(type_, **kw)

    def visit_BYTES(self, type_: Any, **kw: Any) -> str:
        """``BYTES(N)`` or ``BYTES(MAX)``."""
        return self._sized("BYTES", getattr(type_, "length", None), BYTES_MAX_LENGTH)

    visit_BLOB = visit_BINARY = visit_VARBINARY = visit_BYTES
    visit_large_binary = visit_BYTES

    def visit_BOOL(self, type_: Any, **kw: Any) -> str:
        """``BOOL``."""
        return "BOOL"

    visit_BOOLEAN = visit_boolean = visit_BOOL

    def visit_DATE(self, type_: Any, **kw: Any) -> str:
        """``DATE``."""
        return "DATE"

    visit_date = visit_DATE

    def visit_TIMESTAMP(self, type_: Any, **kw: Any) -> str:
        """``TIMESTAMP``."""
        return "TIMESTAMP"

    visit_DATETIME = visit_datetime = visit_TIMESTAMP

    def visit_TIME(self, type_: Any, **kw: Any) -> str:
        """Spanner has no time-of-day type."""
        raise exc.CompileError("Spanner has no TIME type; use TIMESTAMP or STRING")

    visit_time = visit_TIME

    def visit_interval(self, type_: Any, **kw: Any) -> str:
        """Spanner has no INTERVAL column type."""
        raise exc.CompileError("Spanner has no INTERVAL column type")

    def visit_JSON(self, type_: Any, **kw: Any) -> str:
        """``JSON``."""
        return "JSON"

    def visit_UUID(self, type_: Any, **kw: Any) -> str:
        """Native ``UUID``."""
        return "UUID"

    visit_uuid = visit_UUID

    def visit_ARRAY(self, type_: Any, **kw: Any) -> str:
        """``ARRAY<T>``; Spanner has no nested arrays."""
        if getattr(type_, "dimensions", None) not in (None, 1):
            raise exc.CompileError("Spanner arrays have one dimension")
        return f"ARRAY<{self.process(type_.item_type, **kw)}>"

    def visit_VECTOR(self, type_: Any, **kw: Any) -> str:
        """``ARRAY<FLOAT32>(vector_length=>N)``."""
        return f"ARRAY<{type_.element}>(vector_length=>{type_.dimensions})"
