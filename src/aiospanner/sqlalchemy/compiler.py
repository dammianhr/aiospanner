"""SQL, DDL and type compilers for the GoogleSQL dialect of Spanner."""

from __future__ import annotations

import base64
import datetime as dt
import decimal
import json
import math
import re
import uuid
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from google.cloud.spanner_v1 import TypeCode
from google.cloud.spanner_v1.types import Type
from sqlalchemy import exc, schema, true, util
from sqlalchemy import types as sqltypes
from sqlalchemy.sql import compiler
from sqlalchemy.sql.expression import TableClause

from aiospanner.sqlalchemy.types import (
    BYTES_MAX_LENGTH,
    STRING_MAX_LENGTH,
    Vector,
    spanner_param_type,
)

__all__ = [
    "DISTANCE_TYPES",
    "RESERVED_WORDS",
    "SpannerDDLCompiler",
    "SpannerIdentifierPreparer",
    "SpannerSQLCompiler",
    "SpannerTypeCompiler",
    "quote_force_index",
    "quote_string",
    "render_literal",
    "render_typed_literal",
]

_BIND_TEMPLATE = "@%(name)s"
_FORCE_INDEX = re.compile(r"\A\s*FORCE_INDEX\s*=\s*(.*?)\s*\Z", re.DOTALL | re.IGNORECASE)
_INT64_MAX = 9_223_372_036_854_775_807
"""Largest ``INT64`` value."""
# GoogleSQL needs a LIMIT before OFFSET. Spanner adds the two values, so the
# largest INT64 would overflow: half of the range leaves room for any realistic offset.
_UNBOUNDED_LIMIT = 2**62

DISTANCE_TYPES = ("COSINE", "EUCLIDEAN", "DOT_PRODUCT")
"""Values of ``spanner_distance_type`` for a vector index."""

_VECTOR_INDEX_OPTIONS = (
    "distance_type",
    "tree_depth",
    "num_leaves",
    "num_branches",
    "disable_search",
    "null_filtered_columns",
)
"""``spanner_*`` index options that only vector indexes take."""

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


def quote_force_index(preparer: compiler.IdentifierPreparer, text: str | None) -> str | None:
    """Quote the index name of a ``FORCE_INDEX=<index>`` hint with ``preparer``.

    Args:
        preparer: The identifier preparer of the compiling dialect.
        text: The hint text.

    Returns:
        The text with the index quoted when it needs quotes. The text may hold
        several comma-separated hints, such as
        ``FORCE_INDEX=ix,GROUPBY_SCAN_OPTIMIZATION=TRUE``: only the value of
        ``FORCE_INDEX`` is quoted. ``_BASE_TABLE``, a name already in quotes
        and the other hints come back unchanged.
        :func:`~aiospanner.sqlalchemy.force_index` accepts only Spanner names,
        so nothing it adds can hold a comma.

    Raises:
        sqlalchemy.exc.ArgumentError: If a ``FORCE_INDEX`` item has no name.
    """
    if text is None:
        return None
    items = text.split(",")
    matches = [_FORCE_INDEX.match(item) for item in items]
    if not any(matches):
        return text
    for match in matches:
        if match is not None and not match.group(1):
            raise exc.ArgumentError(f"FORCE_INDEX needs an index name: {text!r}")
    return ",".join(
        item
        if match is None or match.group(1) == "_BASE_TABLE" or _is_quoted(preparer, match.group(1))
        else "FORCE_INDEX=" + preparer.quote(match.group(1))
        for item, match in zip(items, matches, strict=True)
    )


def _is_quoted(preparer: compiler.IdentifierPreparer, name: str) -> bool:
    return (
        len(name) > 1
        and name.startswith(preparer.initial_quote)
        and name.endswith(preparer.final_quote)
    )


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


def for_update_text(select: Any) -> str:
    """Return ``" FOR UPDATE"`` for a statement that asks for nothing else.

    Args:
        select: The compiled ``Select``.

    Returns:
        The clause.

    Raises:
        sqlalchemy.exc.CompileError: If ``with_for_update()`` carries ``nowait``,
            ``skip_locked``, ``of``, ``read`` or ``key_share``. Spanner has none of
            them, and a query that skips locked rows would otherwise wait for them.
    """
    arg = select._for_update_arg
    unsupported = [
        name
        for name, used in (
            ("nowait", arg.nowait),
            ("skip_locked", arg.skip_locked),
            ("of", arg.of),
            ("read", arg.read),
            ("key_share", arg.key_share),
        )
        if used
    ]
    if unsupported:
        raise exc.CompileError(
            "Spanner supports a plain FOR UPDATE, "
            f"not with_for_update({', '.join(unsupported)}=...)"
        )
    return " FOR UPDATE"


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


_IDENTIFIER_ESCAPES = {
    "\\": "\\\\",
    "`": "\\`",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
    "\x00": "\\x00",
}
_IDENTIFIER_ESCAPE = re.compile("[\\\\`\n\r\t\x00]")
_IDENTIFIER_UNESCAPE = re.compile(
    r"\\([xX][0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|U[0-9A-Fa-f]{8}|[0-7]{3}|.)", re.DOTALL
)
_UNESCAPED_CHARACTERS = {
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


def _unescape_character(match: re.Match[str]) -> str:
    r"""Decode one GoogleSQL escape sequence (the text after the backslash).

    ``\xHH``, ``\uXXXX``, ``\UXXXXXXXX`` and ``\ooo`` (octal) give a code
    point, the letters above a control character, and any other character
    (a quote, ``?`` or a backslash) stands for itself.
    """
    sequence = match.group(1)
    if len(sequence) == 1:
        return _UNESCAPED_CHARACTERS.get(sequence, sequence)
    if sequence[0] in "xXuU":
        return chr(int(sequence[1:], 16))
    return chr(int(sequence, 8))


class SpannerIdentifierPreparer(compiler.IdentifierPreparer):
    """Quotes identifiers with backticks when they are reserved or unusual.

    A quoted GoogleSQL identifier takes the escape sequences of a string
    literal, so backslashes, backticks and control characters inside a name
    are escaped with a backslash; a name can never end its own quotes.
    """

    reserved_words = RESERVED_WORDS
    illegal_initial_characters = compiler.ILLEGAL_INITIAL_CHARACTERS
    legal_characters = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

    def __init__(self, dialect: Any) -> None:
        super().__init__(dialect, initial_quote="`", escape_quote="`")
        self.escape_to_quote = "\\`"

    def _escape_identifier(self, value: str) -> str:
        return _IDENTIFIER_ESCAPE.sub(lambda match: _IDENTIFIER_ESCAPES[match.group()], value)

    def _unescape_identifier(self, value: str) -> str:
        return _IDENTIFIER_UNESCAPE.sub(_unescape_character, value)

    @util.memoized_property
    def _r_identifiers(self) -> re.Pattern[str]:
        # Splits "a.`b.c`" into its parts for unformat_identifiers(). Inside
        # backticks, a backslash escapes the next character.
        return re.compile(r"(?:(?:`((?:\\.|[^\\`])+)`|([^\.]+))(?=\.|$))+", re.DOTALL)

    def _requires_quotes(self, value: str) -> bool:
        lowered = value.lower()
        return (
            lowered in self.reserved_words
            or value[0] in self.illegal_initial_characters
            or not self.legal_characters.match(value)
        )


_UNSAFE_BIND_NAME = re.compile(r"^(?=[0-9])|[^A-Za-z0-9_]")
"""What a GoogleSQL parameter name cannot hold: a leading digit (matched as the
empty string before it) or any character other than an ASCII letter, digit or
underscore. Keywords are valid parameter names."""


class _Underscores(Mapping[str, str]):
    """Replacement of every match of ``_UNSAFE_BIND_NAME``: ``_``."""

    def __getitem__(self, key: str) -> str:
        return "_"

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


class SpannerSQLCompiler(compiler.SQLCompiler):
    """Compiles SQL expressions to GoogleSQL with ``@name`` parameters.

    Parameter names come from column keys and ``bindparam()`` names, which can
    hold any character. A name that GoogleSQL would not parse is rendered with
    each disallowed character replaced by ``_`` and with ``_`` before a leading
    digit; SQLAlchemy keeps the escaped names unique and uses them as the keys
    of the parameters it sends.
    """

    # SQLAlchemy assigns both attributes in __init__ from the dialect's
    # paramstyle; these data descriptors keep the GoogleSQL ``@name`` form.
    bindtemplate = property(lambda self: _BIND_TEMPLATE, lambda self, value: None)
    compilation_bindtemplate = property(lambda self: _BIND_TEMPLATE, lambda self, value: None)

    @classmethod
    def _init_bind_translate(cls) -> None:
        # SQLAlchemy builds its pattern from bindname_escape_characters, a map of
        # single characters; GoogleSQL needs an allowlist instead.
        cls._bind_translate_re = _UNSAFE_BIND_NAME
        cls._bind_translate_chars = _Underscores()

    def limit_clause(self, select: Any, **kw: Any) -> str:
        """Render ``LIMIT``/``OFFSET``; GoogleSQL needs a ``LIMIT`` before ``OFFSET``."""
        text = ""
        if select._limit_clause is not None:
            text += "\n LIMIT " + self.process(select._limit_clause, **kw)
        if select._offset_clause is not None:
            if select._limit_clause is None:
                text += f"\n LIMIT {_UNBOUNDED_LIMIT}"
            text += " OFFSET " + self.process(select._offset_clause, **kw)
        return text

    def returning_clause(self, stmt: Any, returning_cols: Any, **kw: Any) -> str:
        """Render ``RETURNING`` as GoogleSQL ``THEN RETURN``."""
        text = super().returning_clause(stmt, returning_cols, **kw)
        return "THEN RETURN " + text.removeprefix("RETURNING ")

    def for_update_clause(self, select: Any, **kw: Any) -> str:
        """Render ``FOR UPDATE``; Spanner has no ``NOWAIT``, ``SKIP LOCKED`` or ``OF``.

        Raises:
            sqlalchemy.exc.CompileError: If the statement asks for an option Spanner
                does not have, since dropping it would change what the query does.
        """
        return for_update_text(select)

    def format_from_hint_text(self, sqltext: str, table: Any, hint: Any, iscrud: bool) -> str:
        """Attach a table hint as ``table@{hint}``."""
        hint_text = self.get_from_hint_text(table, hint)
        return f"{sqltext}@{{{hint_text}}}" if hint_text else sqltext

    def visit_alias(self, alias: Any, **kw: Any) -> str:
        """Render an alias, moving a table hint between the table name and ``AS``.

        GoogleSQL takes ``singers@{FORCE_INDEX=idx} AS s``; SQLAlchemy would
        append the hint after the alias name. Only an alias of a table is
        moved: the hint is handed to :meth:`visit_table` instead.
        """
        fromhints = kw.get("fromhints")
        if (
            kw.get("asfrom")
            and fromhints
            and alias in fromhints
            and isinstance(alias.element, TableClause)
        ):
            # pop() matches the key the way ``in`` did: an ORM alias arrives
            # as an annotated copy that hashes like the hinted original.
            rest = dict(fromhints)
            kw["spanner_alias_hint"] = rest.pop(alias)
            kw["fromhints"] = rest
        return str(super().visit_alias(alias, **kw))

    def visit_table(self, table: Any, spanner_alias_hint: str | None = None, **kw: Any) -> str:
        """Render a table, adding a hint that :meth:`visit_alias` handed down."""
        text = str(super().visit_table(table, **kw))
        if spanner_alias_hint is not None and text:
            text = self.format_from_hint_text(
                text, table, spanner_alias_hint, kw.get("iscrud", False)
            )
        return text

    def get_from_hint_text(self, table: Any, text: str | None) -> str | None:
        """Return the hint text; the index of ``FORCE_INDEX=my_index`` is quoted if needed."""
        return quote_force_index(self.preparer, text)

    def get_crud_hint_text(self, table: Any, text: str | None) -> str | None:
        """Return the hint text for ``UPDATE`` and ``DELETE`` targets, index quoted."""
        return quote_force_index(self.preparer, text)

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
        """Floor division: integers round down as in Python, the rest floors a FLOAT64 division.

        ``DIV`` truncates toward zero, so ``DIV(-7, 2)`` is ``-3`` where ``-7 // 2`` is ``-4``.
        One is taken off when the division is inexact and the operands have different signs.
        """
        left, right = self.process(binary.left, **kw), self.process(binary.right, **kw)
        if isinstance(binary.left.type, sqltypes.Integer) and isinstance(
            binary.right.type, sqltypes.Integer
        ):
            return (
                f"(DIV({left}, {right}) - "
                f"IF(MOD({left}, {right}) != 0 AND ({left} < 0) != ({right} < 0), 1, 0))"
            )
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
            f"JSON_QUERY({self.process(binary.left, **kw)}, {quote_string(_json_path(path))})"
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


def _json_path(elements_: Any) -> str:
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


_INTEGER = re.compile(r"[+-]?[0-9]+")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_INT64 = range(-(2**63), 2**63)


def _typed_default(
    text: str,
    type_: sqltypes.TypeEngine[Any],
    *,
    postgresql: bool,
    float_type: Callable[[], str],
) -> str | None:
    """The SQL literal for a plain string default on a numeric or boolean column.

    SQLAlchemy renders ``server_default="0"`` as the string literal ``'0'``, which Spanner
    rejects for a column that is not a string: it does not convert between types in a
    default. The string is read as a value of the column's type instead.

    Args:
        text: The string the model gave as the default.
        type_: The type of the column.
        postgresql: Whether the database uses the PostgreSQL dialect. It reads ``1.5`` as
            ``numeric``, so a ``FLOAT`` literal gets a cast, and prints booleans in lower case.
        float_type: Gives the SQL name of the column type, for the cast of a ``FLOAT`` literal.

    Returns:
        The literal, or ``None`` when the column is not an integer, a number or a boolean,
        so that the default stays a string.

    Raises:
        sqlalchemy.exc.CompileError: If the string is not a value of the column's type: not
            an ASCII decimal number, an integer outside ``INT64``, or not finite.
    """
    affinity = type_._type_affinity
    if affinity is None:
        return None
    value = text.strip()
    try:
        if issubclass(affinity, sqltypes.Boolean):
            lowered = value.lower()
            if lowered in {"true", "1"}:
                return "true" if postgresql else "TRUE"
            if lowered in {"false", "0"}:
                return "false" if postgresql else "FALSE"
            raise ValueError
        if issubclass(affinity, sqltypes.Integer):
            if not _INTEGER.fullmatch(value) or int(value) not in _INT64:
                raise ValueError
            return str(int(value))
        if issubclass(affinity, sqltypes.Float):
            if not _DECIMAL.fullmatch(value):
                raise ValueError
            number = float(value)
            if not math.isfinite(number):
                raise ValueError
            literal = repr(number)
            return f"{literal}::{float_type()}" if postgresql else literal
        if issubclass(affinity, sqltypes.Numeric):
            if not _DECIMAL.fullmatch(value):
                raise ValueError
            return str(decimal.Decimal(value))
    except (ValueError, decimal.InvalidOperation):
        raise exc.CompileError(
            f"server_default {text!r} is a string, but the column is {type_!r}: "
            "write the value as server_default=sa.text(...) or as a number of that type"
        ) from None
    return None


class SpannerDDLCompiler(compiler.DDLCompiler):
    """Compiles schema constructs to Spanner DDL."""

    _postgresql = False

    def get_column_default_string(self, column: Any) -> str | None:
        """Render the default of a column, reading a plain string as a value of its type.

        Args:
            column: The column.

        Returns:
            The SQL of the default, or ``None`` when the column has none.

        Raises:
            sqlalchemy.exc.CompileError: If a string default is not a value of a numeric or
                boolean column's type.
        """
        clause = column.server_default
        if isinstance(clause, schema.DefaultClause) and isinstance(clause.arg, str):
            literal = _typed_default(
                clause.arg,
                column.type,
                postgresql=self._postgresql,
                float_type=lambda: self._column_type(column),
            )
            if literal is not None:
                return literal
        return super().get_column_default_string(column)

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

        pk = ", ".join(preparer.format_column(c) for c in table.primary_key.columns)
        text = self._table_statement(create, parts, pk)
        for constraint in uniques:
            text += ";\n" + self._unique_index(constraint)
        return text

    def _table_statement(self, create: Any, parts: list[str], pk: str) -> str:
        """The ``CREATE TABLE`` text: columns and constraints, key and table options."""
        table = create.element
        if_not_exists = "IF NOT EXISTS " if create.if_not_exists else ""
        return (
            f"\nCREATE TABLE {if_not_exists}{self.preparer.format_table(table)} (\n\t"
            + ",\n\t".join(parts)
            + f"\n) PRIMARY KEY ({pk}){self.post_create_table(table)}"
        )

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
        spec = f"{self.preparer.format_column(column)} {self._column_type(column)}"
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
        return spec + self._column_options(column)

    def _column_type(self, column: Any) -> str:
        return str(self.dialect.type_compiler_instance.process(column.type, type_expression=column))

    def _column_options(self, column: Any) -> str:
        if column.dialect_options["spanner"]["allow_commit_timestamp"]:
            return " OPTIONS (allow_commit_timestamp = true)"
        return ""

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

    def _unique_index_name(self, constraint: Any) -> str:
        """The quoted name of the index behind a unique constraint.

        An unnamed constraint gets ``uq_<table>_<columns>``. CREATE and DROP
        both use this name, so a DROP matches what its CREATE made.
        """
        name = constraint.name
        if isinstance(name, str) and name:
            return self.preparer.quote(name)
        if name is not None:  # a naming convention that SQLAlchemy resolves at compile time
            formatted = self.preparer.format_constraint(constraint)
            if formatted:
                return str(formatted)
        columns = "_".join(c.name for c in constraint.columns)
        return self.preparer.quote(f"uq_{constraint.table.name}_{columns}")

    def _unique_index(self, constraint: Any) -> str:
        columns = ", ".join(self.preparer.format_column(c) for c in constraint.columns)
        return (
            f"CREATE UNIQUE NULL_FILTERED INDEX {self._unique_index_name(constraint)} "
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
            exists = "IF EXISTS " if drop.if_exists else ""
            return f"DROP INDEX {exists}{self._unique_index_name(drop.element)}"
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
        """``CREATE [UNIQUE] [NULL_FILTERED] INDEX`` with ``STORING`` and ``INTERLEAVE IN``.

        An index with ``spanner_vector=True`` renders ``CREATE VECTOR INDEX``
        instead (see :meth:`_create_vector_index`).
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

    @staticmethod
    def _reject_vector_options(index: Any, options: Any) -> None:
        vector_only = [
            f"spanner_{key}" for key in _VECTOR_INDEX_OPTIONS if options[key] is not None
        ]
        if vector_only:
            raise exc.CompileError(
                f"index {index.name!r}: {', '.join(vector_only)} apply to vector indexes "
                "only; add spanner_vector=True"
            )

    def _create_vector_index(self, create: Any, index: Any, options: Any) -> str:
        """``CREATE VECTOR INDEX ... [STORING (...)] [WHERE ... IS NOT NULL] OPTIONS (...)``.

        The first indexed column is the embedding: a ``Vector``, which Spanner
        requires to have a ``vector_length``. Further key columns are plain
        columns that are not arrays, vectors or ``JSON``. A nullable embedding
        gets ``WHERE embedding IS NOT NULL``, which Spanner requires, followed
        by ``AND col IS NOT NULL`` for each of ``spanner_null_filtered_columns``,
        which must be key or ``STORING`` columns. ``spanner_distance_type`` is
        required; ``spanner_tree_depth`` is 2 or 3, ``spanner_num_leaves`` and
        ``spanner_num_branches`` are positive, ``spanner_num_branches`` needs
        ``spanner_tree_depth=3`` and must be fewer than ``spanner_num_leaves``,
        and ``spanner_disable_search`` is a bool. Option values are validated
        and rendered as literals: DDL takes no parameters.

        Raises:
            sqlalchemy.exc.CompileError: For an invalid option or column, or a
                ``UNIQUE``, ``NULL_FILTERED`` or interleaved vector index.
        """

        def invalid(message: str) -> exc.CompileError:
            return exc.CompileError(f"vector index {index.name!r}: {message}")

        if index.unique:
            raise invalid("a vector index cannot be UNIQUE")
        if options["null_filtered"]:
            raise invalid(
                "a vector index cannot be NULL_FILTERED; a nullable embedding gets "
                "WHERE ... IS NOT NULL, and spanner_null_filtered_columns filters others"
            )
        if options["interleave_in"] is not None:
            raise invalid("a vector index cannot be interleaved")
        expressions = list(index.expressions)
        if not expressions or not all(isinstance(e, schema.Column) for e in expressions):
            raise invalid("a vector index takes plain columns, without ordering or expressions")
        column, *key_columns = expressions
        # An Alembic migration names the columns without their types (NullType): Spanner
        # validates those; a column whose type is known has to be a Vector.
        embedding = column.type._unwrapped_dialect_impl(self.dialect)
        if not isinstance(embedding, Vector | sqltypes.NullType):
            raise invalid(
                f"its first column {column.name!r} must be a Vector: Spanner indexes only "
                "ARRAY<FLOAT32|FLOAT64>(vector_length=>N) columns"
            )
        for key in key_columns:
            impl = key.type._unwrapped_dialect_impl(self.dialect)
            if isinstance(impl, Vector | sqltypes.ARRAY | sqltypes.JSON):
                raise invalid(
                    f"key column {key.name!r} cannot be an array, a vector or JSON; "
                    "only the first column is the embedding"
                )

        rendered = self._vector_index_options(options, invalid)

        storing = [_name(c) for c in options["storing"] or ()]
        filtered = options["null_filtered_columns"]
        if filtered is not None and (
            isinstance(filtered, str) or not isinstance(filtered, list | tuple)
        ):
            raise invalid("spanner_null_filtered_columns must be a list of columns")
        allowed = [c.name for c in expressions] + storing
        predicates = [column.name] if column.nullable else []
        for name in (_name(c) for c in filtered or ()):
            if name not in allowed:
                raise invalid(
                    f"spanner_null_filtered_columns names {name!r}, which is neither "
                    "an indexed nor a STORING column"
                )
            if name not in predicates:
                predicates.append(name)

        return self._render_vector_index(create, index, expressions, storing, predicates, rendered)

    def _render_vector_index(
        self,
        create: Any,
        index: Any,
        columns: list[Any],
        storing: list[str],
        predicates: list[str],
        options: list[str],
    ) -> str:
        """Render a validated vector index: its columns, stored columns, filter and options."""
        text = "CREATE VECTOR INDEX "
        if create.if_not_exists:
            text += "IF NOT EXISTS "
        names = ", ".join(self.preparer.format_column(c) for c in columns)
        text += (
            f"{self._prepared_index_name(index)} ON "
            f"{self.preparer.format_table(index.table)} ({names})"
        )
        if storing:
            text += " STORING (" + ", ".join(self.preparer.quote(c) for c in storing) + ")"
        if predicates:
            text += " WHERE " + " AND ".join(
                f"{self.preparer.quote(name)} IS NOT NULL" for name in predicates
            )
        return text + " OPTIONS (" + ", ".join(options) + ")"

    @staticmethod
    def _vector_index_options(options: Any, invalid: Any) -> list[str]:
        """Validate the ``OPTIONS (...)`` values of a vector index and render them."""
        distance_type = options["distance_type"]
        if distance_type is None:
            raise invalid("spanner_distance_type is required")
        if not isinstance(distance_type, str) or distance_type.upper() not in DISTANCE_TYPES:
            raise invalid(
                f"spanner_distance_type must be one of {', '.join(DISTANCE_TYPES)}, "
                f"got {distance_type!r}"
            )
        rendered = [f"distance_type = {quote_string(distance_type.upper())}"]
        tree_depth = options["tree_depth"]
        if tree_depth is not None:
            if (
                not isinstance(tree_depth, int)
                or isinstance(tree_depth, bool)
                or tree_depth not in (2, 3)
            ):
                raise invalid(f"spanner_tree_depth must be 2 or 3, got {tree_depth!r}")
            rendered.append(f"tree_depth = {int(tree_depth)}")
        for key in ("num_leaves", "num_branches"):
            value = options[key]
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or not 1 <= value <= _INT64_MAX
            ):
                raise invalid(
                    f"spanner_{key} must be a positive int of at most {_INT64_MAX}, got {value!r}"
                )
            rendered.append(f"{key} = {int(value)}")
        num_leaves, num_branches = options["num_leaves"], options["num_branches"]
        if num_branches is not None:
            if tree_depth != 3:
                raise invalid("spanner_num_branches needs spanner_tree_depth=3")
            if num_leaves is not None and num_branches >= num_leaves:
                raise invalid(
                    f"spanner_num_branches ({num_branches}) must be fewer than "
                    f"spanner_num_leaves ({num_leaves})"
                )
        disable_search = options["disable_search"]
        if disable_search is not None:
            if not isinstance(disable_search, bool):
                raise invalid(f"spanner_disable_search must be a bool, got {disable_search!r}")
            rendered.append(f"disable_search = {'true' if disable_search else 'false'}")
        return rendered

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
