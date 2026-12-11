"""Statement classification and splitting for the DB-API.

Statements compiled by the SQLAlchemy dialect carry their kind from the
execution context. Text statements are classified here by their first keyword,
after skipping comments and statement hints (``@{...}`` in GoogleSQL, ``/*@ ... */``
comments in PostgreSQL).

Both functions take the ``dialect`` of the database (``"googlesql"`` or
``"postgresql"``): the two lexers disagree on quoting, escapes and comments.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Iterable, Iterator

__all__ = ["StatementKind", "classify", "find_parameters", "split_statements"]


class StatementKind(enum.Enum):
    """How the DB-API routes a statement to Spanner."""

    QUERY = "query"
    DML = "dml"
    DML_RETURNING = "dml_returning"
    DDL = "ddl"


_DDL_KEYWORDS = frozenset({"CREATE", "ALTER", "DROP", "GRANT", "REVOKE", "RENAME", "ANALYZE"})
_PG_DDL_KEYWORDS = _DDL_KEYWORDS - {"RENAME"}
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
_PG_LEADING_NOISE = re.compile(r"(?:\s+|--[^\n]*(?:\n|\Z)|\()*")
_FIRST_WORD = re.compile(r"[A-Za-z_]+")
_THEN_RETURN = re.compile(r"\bTHEN\s+RETURN\b", re.IGNORECASE)
_RETURNING = re.compile(r"\bRETURNING\b", re.IGNORECASE)
_DOLLAR_TAG = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$")
_IDENTIFIER_CHARACTER = re.compile(r"[A-Za-z0-9_$]")


def classify(sql: str, dialect: str = "googlesql") -> StatementKind:
    """Classify a SQL statement by its first keyword.

    Args:
        sql: The statement text.
        dialect: ``"googlesql"`` or ``"postgresql"``.

    Returns:
        ``DDL`` for schema statements, ``DML`` or ``DML_RETURNING`` for
        ``INSERT``/``UPDATE``/``DELETE`` (the latter with ``THEN RETURN``, or
        ``RETURNING`` in PostgreSQL), and ``QUERY`` for everything else,
        including ``WITH`` and ``SELECT``.
    """
    postgresql = dialect == "postgresql"
    start = _skip_postgresql_noise(sql) if postgresql else _skip_googlesql_noise(sql)
    match = _FIRST_WORD.match(sql, start)
    word = match.group(0).upper() if match else ""
    if word in (_PG_DDL_KEYWORDS if postgresql else _DDL_KEYWORDS):
        return StatementKind.DDL
    if word in _DML_KEYWORDS:
        returning = _RETURNING if postgresql else _THEN_RETURN
        # The clause must be code, not text inside a literal, an identifier or a comment.
        # The cheap search first keeps the lexer off statements that cannot match.
        if returning.search(sql) and returning.search(_code_only(sql, postgresql)):
            return StatementKind.DML_RETURNING
        return StatementKind.DML
    return StatementKind.QUERY


def _skip_googlesql_noise(sql: str) -> int:
    """Return where the first keyword of a GoogleSQL statement starts."""
    return _LEADING_NOISE.match(sql).end()  # type: ignore[union-attr]


def _skip_postgresql_noise(sql: str) -> int:
    """Return where the first keyword of a PostgreSQL statement starts.

    Skips whitespace, ``--`` comments, ``/* */`` comments (which nest, and
    include ``/*@ hint */`` statement hints) and opening parentheses.
    """
    i = _PG_LEADING_NOISE.match(sql).end()  # type: ignore[union-attr]
    while sql.startswith("/*", i):
        after = _end_of_block_comment(sql, i)
        i = _PG_LEADING_NOISE.match(sql, after).end()  # type: ignore[union-attr]
    return i


def _end_of_block_comment(sql: str, start: int) -> int:
    """Return the index after the PostgreSQL block comment that begins at ``start``."""
    depth, i = 0, start
    while i < len(sql):
        if sql.startswith("/*", i):
            depth += 1
            i += 2
        elif sql.startswith("*/", i):
            depth -= 1
            i += 2
            if depth == 0:
                return i
        else:
            i += 1
    return len(sql)


def split_statements(sql: str, dialect: str = "googlesql") -> list[str]:
    """Split a script on top-level semicolons.

    Semicolons inside quoted strings, quoted identifiers and comments are
    ignored; PostgreSQL scripts also keep dollar-quoted bodies whole. Empty
    statements are dropped.

    Args:
        sql: One or more statements separated by ``;``.
        dialect: ``"googlesql"`` or ``"postgresql"``.

    Returns:
        The statements, stripped, without the separators.
    """
    if dialect == "postgresql":
        return _split_postgresql(sql)
    return _split_googlesql(sql)


def _split_googlesql(sql: str) -> list[str]:
    return _split_on_semicolons(_googlesql_segments(sql))


def _split_postgresql(sql: str) -> list[str]:
    """Split a PostgreSQL script.

    A single-quoted string has no escapes except in an ``E'...'`` string, where
    a backslash escapes the next character; doubled quotes need no handling,
    because the string closes and opens again. ``#`` and backticks mean nothing,
    block comments nest, and ``$tag$ ... $tag$`` quotes whatever it holds.
    """
    return _split_on_semicolons(_postgresql_segments(sql))


def _split_on_semicolons(segments: Iterable[tuple[str, bool]]) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    for text, literal in segments:
        if text == ";" and not literal:
            statements.append("".join(current))
            current = []
        else:
            current.append(text)
    statements.append("".join(current))
    return [statement.strip() for statement in statements if statement.strip()]


_PARAMETER_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def find_parameters(sql: str) -> list[tuple[int, int, str]]:
    """Find the named parameters of GoogleSQL text.

    A parameter is ``@name`` or ``@`name```, written in code. Quoted strings (raw
    and triple-quoted ones too), quoted identifiers and comments are never read,
    and neither are a statement hint (``@{...}``) or a system variable (``@@name``).
    The name of a quoted parameter is returned as written between the backticks,
    unescaped only for the quotes themselves.

    Args:
        sql: GoogleSQL text.

    Returns:
        One ``(start, end, name)`` per parameter, in order: ``sql[start:end]`` is
        the parameter with its ``@`` and backticks.
    """
    pieces: list[tuple[int, str, bool]] = []
    position = 0
    for text, literal in _googlesql_segments(sql):
        pieces.append((position, text, literal))
        position += len(text)

    found: list[tuple[int, int, str]] = []
    index = 0
    while index < len(pieces):
        start, text, literal = pieces[index]
        index += 1
        if literal or text != "@":
            continue
        following = pieces[index] if index < len(pieces) else None
        if following is not None and not following[2] and following[1] in ("@", "{"):
            index += following[1] == "@"  # @@name is a system variable, @{...} a hint
        elif following is not None and following[2] and following[1].startswith("`"):
            quoted = following[1]
            if len(quoted) >= 2 and quoted.endswith("`"):
                found.append((start, following[0] + len(quoted), quoted[1:-1].replace("\\`", "`")))
                index += 1
        else:
            match = _PARAMETER_NAME.match(sql, start + 1)
            if match:
                found.append((start, match.end(), match.group()))
    return found


def _code_only(sql: str, postgresql: bool) -> str:
    """``sql`` with every literal, quoted identifier and comment replaced by a space."""
    segments = _postgresql_segments(sql) if postgresql else _googlesql_segments(sql)
    return "".join(" " if literal else text for text, literal in segments)


def _googlesql_segments(sql: str) -> Iterator[tuple[str, bool]]:
    """Cut GoogleSQL text into ``(text, is_literal)`` pieces.

    A literal piece is a quoted string, a quoted identifier or a comment; the
    code between them comes one character at a time. Quotes that never close
    run to the end of the text.
    """
    i, length = 0, len(sql)
    while i < length:
        end = i + 1
        literal = True
        if sql.startswith(("'''", '"""'), i):
            end = _end_of_googlesql_quoted(sql, i, sql[i : i + 3])
        elif sql[i] in "'\"`":
            end = _end_of_googlesql_quoted(sql, i, sql[i])
        elif sql.startswith("--", i) or sql[i] == "#":
            newline = sql.find("\n", i)
            end = length if newline == -1 else newline
        elif sql.startswith("/*", i):
            close = sql.find("*/", i + 2)
            end = length if close == -1 else close + 2
        else:
            literal = False
        yield sql[i:end], literal
        i = end


def _end_of_googlesql_quoted(sql: str, start: int, quote: str) -> int:
    r"""Return the index after the quoted text that begins at ``start``.

    Backslash escapes the next character, in quoted identifiers too: GoogleSQL
    gives them the escape sequences of string literals, and the identifier
    preparer writes a backtick in a name as ``\```.
    """
    i = start + len(quote)
    while i < len(sql):
        if sql[i] == "\\":
            i += 2
        elif sql.startswith(quote, i):
            return i + len(quote)
        else:
            i += 1
    return len(sql)


def _postgresql_segments(sql: str) -> Iterator[tuple[str, bool]]:
    """Cut PostgreSQL text into ``(text, is_literal)`` pieces; see ``_googlesql_segments``."""
    i, length = 0, len(sql)
    while i < length:
        char = sql[i]
        end = i + 1
        literal = True
        if char == "'":
            escapes = i > 0 and sql[i - 1] in "eE" and not _is_identifier_before(sql, i - 1)
            end = _end_of_quoted(sql, i, "'", escapes)
        elif char == '"':
            end = _end_of_quoted(sql, i, '"', False)
        elif sql.startswith("--", i):
            newline = sql.find("\n", i)
            end = length if newline == -1 else newline
        elif sql.startswith("/*", i):
            end = _end_of_block_comment(sql, i)
        else:
            tag = (
                _DOLLAR_TAG.match(sql, i)
                if char == "$" and not _is_identifier_before(sql, i)
                else None
            )
            if tag is None:
                literal = False
            else:
                close = sql.find(tag.group(0), tag.end())
                end = length if close == -1 else close + len(tag.group(0))
        yield sql[i:end], literal
        i = end


def _is_identifier_before(sql: str, index: int) -> bool:
    """Whether the character before ``index`` continues an identifier."""
    return index > 0 and _IDENTIFIER_CHARACTER.match(sql[index - 1]) is not None


def _end_of_quoted(sql: str, start: int, quote: str, escapes: bool) -> int:
    """Return the index after the quoted text that begins at ``start``."""
    i = start + 1
    while i < len(sql):
        if escapes and sql[i] == "\\":
            i += 2
        elif sql[i] == quote:
            return i + 1
        else:
            i += 1
    return len(sql)
