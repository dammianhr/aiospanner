"""Helpers for Spanner table and statement hints."""

from __future__ import annotations

from typing import Any, TypeVar

from sqlalchemy.sql import Select
from sqlalchemy.sql.expression import FromClause

__all__ = ["force_index", "statement_hint"]

S = TypeVar("S", bound=Select[Any])


def force_index(statement: S, table: FromClause, index: str) -> S:
    """Add ``@{FORCE_INDEX=index}`` to a table in a SELECT.

    Args:
        statement: The SELECT.
        table: The table or alias the hint applies to.
        index: Index name, or ``_BASE_TABLE`` to force a base table scan.

    Returns:
        A new SELECT with the hint, rendered only by the Spanner dialect.
    """
    return statement.with_hint(table, f"FORCE_INDEX={index}", dialect_name="spanner")


def statement_hint(statement: S, hint: str) -> S:
    """Add a statement hint, rendered as a leading ``@{hint}``.

    Args:
        statement: The SELECT.
        hint: For example ``USE_ADDITIONAL_PARALLELISM=TRUE``.

    Returns:
        A new SELECT with the hint, rendered only by the Spanner dialect.
    """
    return statement.with_statement_hint(hint, dialect_name="spanner")
