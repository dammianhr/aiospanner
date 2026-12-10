"""The Alembic side of plain string server defaults: the SQL it renders and how it compares."""

import io
import re
from typing import Any

import pytest
import sqlalchemy as sa

pytest.importorskip("alembic")

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from aiospanner.alembic import SpannerImpl

URL = "spanner+aiospanner:///projects/p/instances/i/databases/d"


def offline(url: str, run: Any) -> str:
    buffer = io.StringIO()
    dialect = sa.engine.url.make_url(url).get_dialect()()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": buffer}
    )
    run(Operations(context))
    return re.sub(r"\s+", " ", buffer.getvalue()).strip()


@pytest.mark.parametrize("url", [URL, URL + "?dialect=postgresql"])
def test_add_column_reads_the_string_as_the_column_type(url: str) -> None:
    sql = offline(
        url,
        lambda op: op.add_column("t", sa.Column("n", sa.BigInteger, server_default="0")),
    )
    assert "ADD COLUMN n" in sql
    assert "DEFAULT (0)" in sql
    assert "'0'" not in sql


@pytest.mark.parametrize("url", [URL, URL + "?dialect=postgresql"])
def test_alter_column_reads_the_string_as_the_type_the_column_ends_with(url: str) -> None:
    sql = offline(
        url,
        lambda op: op.alter_column(
            "t", "n", existing_type=sa.BigInteger, existing_nullable=True, server_default="5"
        ),
    )
    assert "SET DEFAULT (5)" in sql
    assert "'5'" not in sql
    # With a new type in the same operation, the default follows the new type.
    sql = offline(
        url,
        lambda op: op.alter_column(
            "t",
            "n",
            existing_type=sa.String(10),
            existing_nullable=True,
            type_=sa.BigInteger,
            server_default="5",
        ),
    )
    assert "SET DEFAULT (5)" in sql


def test_alter_column_without_a_known_type_keeps_the_string_literal() -> None:
    sql = offline(URL, lambda op: op.alter_column("t", "c", server_default="0"))
    assert "SET DEFAULT ('0')" in sql


def test_the_postgresql_default_is_set_after_the_type_change() -> None:
    sql = offline(
        URL + "?dialect=postgresql",
        lambda op: op.alter_column(
            "t",
            "n",
            existing_type=sa.String(10),
            existing_nullable=True,
            type_=sa.BigInteger,
            server_default="5",
        ),
    )
    # Spanner drops a default when the type changes, so it has to come last.
    statements = [part.strip() for part in sql.split(";") if part.strip()]
    assert len(statements) == 2
    assert "TYPE" in statements[0]
    assert "SET DEFAULT (5)" in statements[1]


def impl(url: str) -> SpannerImpl:
    dialect = sa.engine.url.make_url(url).get_dialect()()
    return SpannerImpl(dialect, None, False, False, None, {})  # type: ignore[arg-type]


def column(column_type: Any, default: Any) -> sa.Column[Any]:
    return sa.Column("v", column_type, server_default=default)


@pytest.mark.parametrize(
    ("url", "column_type", "default", "reflected", "differs"),
    [
        (URL, sa.BigInteger, "0", "0", False),
        (URL, sa.BigInteger, "0", "1", True),
        (URL, sa.Float, "-1.5", "-1.5", False),
        (URL + "?dialect=postgresql", sa.Float, "-1.5", "(- (1.5)::double precision)", False),
        (
            URL + "?dialect=postgresql",
            sa.Float,
            "1e22",
            "('10000000000000000000000'::numeric)::double precision",
            False,
        ),
        (URL + "?dialect=postgresql", sa.Float, "1e-07", "(0.0000001)::double precision", False),
        (URL + "?dialect=postgresql", sa.Numeric, "1e3", "'1000'::numeric", False),
        (URL + "?dialect=postgresql", sa.Float, "-1.5", "(- (2.5)::double precision)", True),
        (URL, sa.String(10), "abc", "'abc'", False),
        (URL, sa.String(10), "abc", "'abd'", True),
        (URL, sa.Boolean, "0", "FALSE", False),
        (URL + "?dialect=postgresql", sa.Boolean, "true", "true", False),
    ],
)
def test_a_string_default_compares_as_the_database_reports_it(
    url: str, column_type: Any, default: Any, reflected: str, differs: bool
) -> None:
    metadata_column = column(column_type, default)
    assert impl(url).compare_server_default(None, metadata_column, default, reflected) is differs


def test_expression_and_clause_defaults_still_compare_as_text() -> None:
    expression = column(sa.BigInteger, sa.text("1 + 1"))
    assert impl(URL).compare_server_default(None, expression, "1 + 1", "(1 + 1)") is False
    assert impl(URL).compare_server_default(None, expression, "1 + 1", "3") is True
    clause = column(sa.BigInteger, sa.schema.DefaultClause("0"))
    assert impl(URL).compare_server_default(None, clause, "0", "0") is False


@pytest.mark.parametrize("url", [URL, URL + "?dialect=postgresql"])
def test_a_type_change_sets_a_string_default_again_as_the_new_type(url: str) -> None:
    sql = offline(
        url,
        lambda op: op.alter_column(
            "t",
            "n",
            existing_type=sa.String(10),
            existing_nullable=True,
            existing_server_default="5",
            type_=sa.BigInteger,
        ),
    )
    assert "SET DEFAULT (5)" in sql
    assert "'5'" not in sql


def test_the_postgresql_default_is_dropped_with_none_after_a_type_change() -> None:
    sql = offline(
        URL + "?dialect=postgresql",
        lambda op: op.alter_column(
            "t",
            "n",
            existing_type=sa.String(10),
            existing_nullable=True,
            type_=sa.BigInteger,
            server_default=None,
        ),
    )
    assert "DROP DEFAULT" in sql
