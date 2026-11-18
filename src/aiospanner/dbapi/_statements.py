"""Statement classification and splitting for the DB-API.

Statements compiled by the SQLAlchemy dialect carry their kind from the
execution context. Text statements are classified here by their first keyword,
after skipping comments and statement hints (``@{...}``).
"""

from __future__ import annotations

import enum
import re

__all__ = ["StatementKind", "classify", "split_statements"]


class StatementKind(enum.Enum):
    """How the DB-API routes a statement to Spanner."""

    QUERY = "query"
    DML = "dml"
    DML_RETURNING = "dml_returning"
    DDL = "ddl"


_DDL_KEYWORDS = frozenset({"CREATE", "ALTER", "DROP", "GRANT", "REVOKE", "RENAME", "ANALYZE"})
_DML_KEYWORDS = frozenset({"INSERT", "UPDATE", "DELETE"})
_LEADING_NOISE = re.compile(
    r"""\A(?:
        \s+
      | --[^\n]*(?:\n|\Z)
      | \#[^\n]*(?:\n|\Z)
      | /\*.*?\*/
      | @\{[^}]*\}
      | \(
    )*""",
    re.VERBOSE | re.DOTALL,
)
_FIRST_WORD = re.compile(r"[A-Za-z_]+")
_THEN_RETURN = re.compile(r"\bTHEN\s+RETURN\b", re.IGNORECASE)


def classify(sql: str) -> StatementKind:
    """Classify a SQL statement by its first keyword.

    Args:
        sql: The statement text.

    Returns:
        ``DDL`` for schema statements, ``DML`` or ``DML_RETURNING`` for
        ``INSERT``/``UPDATE``/``DELETE`` (the latter with ``THEN RETURN``), and
        ``QUERY`` for everything else, including ``WITH`` and ``SELECT``.
    """
    rest = sql[_LEADING_NOISE.match(sql).end() :]  # type: ignore[union-attr]
    match = _FIRST_WORD.match(rest)
    word = match.group(0).upper() if match else ""
    if word in _DDL_KEYWORDS:
        return StatementKind.DDL
    if word in _DML_KEYWORDS:
        return StatementKind.DML_RETURNING if _THEN_RETURN.search(sql) else StatementKind.DML
    return StatementKind.QUERY


def split_statements(sql: str) -> list[str]:
    """Split a script on top-level semicolons.

    Semicolons inside quoted strings, backtick identifiers and comments are
    ignored. Empty statements are dropped.

    Args:
        sql: One or more statements separated by ``;``.

    Returns:
        The statements, stripped, without the separators.
    """
    statements: list[str] = []
    current: list[str] = []
    i, length = 0, len(sql)
    quote: str | None = None
    while i < length:
        char = sql[i]
        if quote is not None:
            current.append(char)
            if char == "\\" and quote != "`" and i + 1 < length:
                current.append(sql[i + 1])
                i += 2
                continue
            if sql.startswith(quote, i):
                current.extend(quote[1:])
                i += len(quote)
                quote = None
                continue
            i += 1
            continue
        if sql.startswith(("'''", '"""'), i):
            quote = sql[i : i + 3]
            current.append(quote)
            i += 3
            continue
        if char in "'\"`":
            quote = char
            current.append(char)
            i += 1
            continue
        if sql.startswith("--", i) or char == "#":
            end = sql.find("\n", i)
            end = length if end == -1 else end
            current.append(sql[i:end])
            i = end
            continue
        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            end = length if end == -1 else end + 2
            current.append(sql[i:end])
            i = end
            continue
        if char == ";":
            statements.append("".join(current))
            current = []
            i += 1
            continue
        current.append(char)
        i += 1
    statements.append("".join(current))
    return [statement.strip() for statement in statements if statement.strip()]
