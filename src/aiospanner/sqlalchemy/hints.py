"""Helpers for Spanner table and statement hints."""

from __future__ import annotations

import re
from typing import Any, TypeVar

from sqlalchemy import exc
from sqlalchemy.sql import Select
from sqlalchemy.sql.expression import FromClause

__all__ = ["force_index", "statement_hint"]

S = TypeVar("S", bound=Select[Any])

# Spanner names start with a letter and hold letters, digits and underscores.
_INDEX_NAME = re.compile(r"\A(?:_BASE_TABLE|[A-Za-z][A-Za-z0-9_]{0,127})\Z")


def force_index(statement: S, table: FromClause, index: str) -> S:
    """Add ``@{FORCE_INDEX=index}`` to a table in a SELECT.

    The compiler quotes the index name like any other identifier, with the
    quoting of the dialect it compiles for, so a reserved word or a name with
    unusual characters cannot change the statement. On an alias of a table,
    such as ``aliased(Singer)`` or ``table.alias("s")``, the hint goes after
    the table name: ``singers@{FORCE_INDEX=idx} AS s``.

    Args:
        statement: The SELECT.
        table: The table, or an alias of it, the hint applies to.
        index: Index name, or ``_BASE_TABLE`` to force a base table scan.

    Returns:
        A new SELECT with the hint, rendered only by the Spanner dialect
        (``table@{FORCE_INDEX=index}`` in GoogleSQL, ``table /*@ FORCE_INDEX=index */``
        in PostgreSQL).

    Raises:
        sqlalchemy.exc.ArgumentError: If ``index`` is not a Spanner name: a
            letter followed by up to 127 letters, digits or underscores. Such a
            name cannot hold a comma, which would separate hints, nor close a
            PostgreSQL hint comment.
    """
    if not _INDEX_NAME.match(index):
        raise exc.ArgumentError(f"force_index() needs a Spanner index name, not {index!r}")
    return statement.with_hint(table, f"FORCE_INDEX={index}", dialect_name="spanner")


def statement_hint(statement: S, hint: str) -> S:
    """Add a statement hint, rendered as a leading ``@{hint}``.

    The hint is inserted into the SQL as written, like SQLAlchemy's
    ``with_statement_hint()``: never build it from untrusted input.

    Args:
        statement: The SELECT.
        hint: For example ``USE_ADDITIONAL_PARALLELISM=TRUE``.

    Returns:
        A new SELECT with the hint, rendered only by the Spanner dialect.
    """
    return statement.with_statement_hint(hint, dialect_name="spanner")
