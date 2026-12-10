"""A plain string as a server default is read as a value of the column's type.

SQLAlchemy renders ``server_default="0"`` as the string literal ``'0'``, which Spanner
rejects for a column that is not a string. These tests cover the DDL of both dialects and
the Alembic operations, without a database.
"""

import re
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import exc
from sqlalchemy.schema import CreateTable

from aiospanner.sqlalchemy import FLOAT32
from aiospanner.sqlalchemy.dialect import SpannerDialect
from aiospanner.sqlalchemy.postgresql import SpannerPGDialect

GOOGLESQL = SpannerDialect()
POSTGRESQL = SpannerPGDialect()


def default_clause(column_type: Any, default: Any, dialect: Any) -> str:
    table = sa.Table(
        "t",
        sa.MetaData(),
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column("v", column_type, server_default=default),
    )
    sql = re.sub(r"\s+", " ", str(CreateTable(table).compile(dialect=dialect)))
    match = re.search(r"DEFAULT \((.*)\)(?: \)|,) PRIMARY", sql)
    assert match, sql
    return match.group(1)


@pytest.mark.parametrize(
    ("column_type", "value", "googlesql", "postgresql"),
    [
        (sa.BigInteger, "0", "0", "0"),
        (sa.Integer, " 7 ", "7", "7"),
        (sa.SmallInteger, "-3", "-3", "-3"),
        (sa.Float, "1.5", "1.5", "1.5::double precision"),
        (sa.Float, "2", "2.0", "2.0::double precision"),
        (sa.Float(24), "1.5", "1.5", "1.5::double precision"),
        (sa.Float, "-1.5", "-1.5", "-1.5::double precision"),
        (sa.Float, "1e22", "1e+22", "1e+22::double precision"),
        (FLOAT32(), "1.5", "1.5", "1.5::real"),
        (sa.Numeric(10, 2), "2.50", "2.50", "2.50"),
        (sa.Numeric, "1E-8", "1E-8", "1E-8"),
        (
            sa.Numeric,
            "12345678901234567.123456789",
            "12345678901234567.123456789",
            "12345678901234567.123456789",
        ),
        (sa.Boolean, "true", "TRUE", "true"),
        (sa.Boolean, "False", "FALSE", "false"),
        (sa.Boolean, "1", "TRUE", "true"),
        (sa.Boolean, "0", "FALSE", "false"),
    ],
)
def test_a_string_is_read_as_a_value_of_the_column_type(
    column_type: Any, value: str, googlesql: str, postgresql: str
) -> None:
    assert default_clause(column_type, value, GOOGLESQL) == googlesql
    assert default_clause(column_type, value, POSTGRESQL) == postgresql


@pytest.mark.parametrize(
    ("column_type", "value"),
    [
        (sa.String(20), "abc"),
        (sa.Text, "0"),
        (sa.Date, "2026-01-01"),
        (sa.DateTime, "2026-01-01 00:00:00"),
    ],
)
def test_other_columns_keep_the_string_literal(column_type: Any, value: str) -> None:
    for dialect in (GOOGLESQL, POSTGRESQL):
        assert default_clause(column_type, value, dialect) == f"'{value}'"


@pytest.mark.parametrize("dialect", [GOOGLESQL, POSTGRESQL])
def test_an_expression_is_left_as_written(dialect: Any) -> None:
    assert default_clause(sa.BigInteger, sa.text("1 + 1"), dialect) == "1 + 1"


@pytest.mark.parametrize(
    ("column_type", "value"),
    [
        (sa.BigInteger, "abc"),
        (sa.BigInteger, "1.5"),
        (sa.Float, "nan"),
        (sa.Float, "x"),
        (sa.Numeric, "inf"),
        (sa.Boolean, "maybe"),
        (sa.BigInteger, "1_0"),
        (sa.BigInteger, "\u0663"),
        (sa.BigInteger, "1\n2"),
        (sa.BigInteger, "9223372036854775808"),
        (sa.Float, "1_0.5"),
        (sa.Numeric, "\u0663.5"),
    ],
)
def test_a_string_that_is_not_a_value_of_the_type_names_the_fix(
    column_type: Any, value: str
) -> None:
    for dialect in (GOOGLESQL, POSTGRESQL):
        with pytest.raises(exc.CompileError, match=r"sa\.text"):
            default_clause(column_type, value, dialect)
