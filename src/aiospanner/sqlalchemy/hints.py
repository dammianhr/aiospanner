"""Helpers for Spanner table and statement hints."""

from __future__ import annotations

import functools
from typing import Any, TypeVar

from sqlalchemy import exc
from sqlalchemy.sql import Select
from sqlalchemy.sql.compiler import IdentifierPreparer
from sqlalchemy.sql.expression import FromClause

__all__ = ["force_index", "statement_hint"]

S = TypeVar("S", bound=Select[Any])


def force_index(statement: S, table: FromClause, index: str) -> S:
    """Add ``@{FORCE_INDEX=index}`` to a table in a SELECT.

    The index name is quoted like any other identifier, so a reserved word or
    a name with unusual characters cannot change the statement. On an alias
    of a table, such as ``aliased(Singer)`` or ``table.alias("s")``, the hint
    goes after the table name: ``singers@{FORCE_INDEX=idx} AS s``.

    Args:
        statement: The SELECT.
        table: The table, or an alias of it, the hint applies to.
        index: Index name, or ``_BASE_TABLE`` to force a base table scan.

    Returns:
        A new SELECT with the hint, rendered only by the Spanner dialect.

    Raises:
        sqlalchemy.exc.ArgumentError: If ``index`` is empty.
    """
    if not index:
        raise exc.ArgumentError("force_index() needs an index name")
    # SQLAlchemy formats table hints with %, so a literal % is doubled.
    quoted = _preparer().quote(index).replace("%", "%%")
    return statement.with_hint(table, f"FORCE_INDEX={quoted}", dialect_name="spanner")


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


@functools.cache
def _preparer() -> IdentifierPreparer:
    # Imported here: the dialect module imports this package.
    from aiospanner.sqlalchemy.dialect import SpannerDialect

    return SpannerDialect().identifier_preparer
