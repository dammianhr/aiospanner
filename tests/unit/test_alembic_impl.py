"""The Alembic implementation: the SQL it renders and the cases it refuses, offline."""

import io
from collections.abc import Callable
from typing import Any

import pytest
import sqlalchemy as sa

pytest.importorskip("alembic")

from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError

from aiospanner.alembic import SpannerImpl
from aiospanner.alembic.impl import _normalize_default


def render(url: str, run: Callable[[Operations], None]) -> str:
    """Run an operation in offline mode and return the SQL it wrote."""
    buffer = io.StringIO()
    dialect = sa.engine.url.make_url(url).get_dialect()()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": buffer}
    )
    run(Operations(context))
    return buffer.getvalue()


GOOGLESQL = "spanner+aiospanner:///projects/p/instances/i/databases/d"
POSTGRESQL = GOOGLESQL + "?dialect=postgresql"


def test_the_impl_serves_the_dialect_name() -> None:
    from alembic.ddl.impl import DefaultImpl

    assert (
        DefaultImpl.get_by_dialect(sa.engine.url.make_url(GOOGLESQL).get_dialect()()) is SpannerImpl
    )
    assert not SpannerImpl.transactional_ddl


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        (
            {"nullable": False, "existing_type": sa.String(20)},
            "ALTER TABLE t ALTER COLUMN c STRING(20) NOT NULL",
        ),
        (
            {"nullable": True, "existing_type": sa.String(20)},
            "ALTER TABLE t ALTER COLUMN c STRING(20)",
        ),
        (
            {"type_": sa.String(40), "existing_nullable": False},
            "ALTER TABLE t ALTER COLUMN c STRING(40) NOT NULL",
        ),
        (
            {"type_": sa.String(40), "nullable": True},
            "ALTER TABLE t ALTER COLUMN c STRING(40)",
        ),
        (
            {"server_default": sa.text("'x'")},
            "ALTER TABLE t ALTER COLUMN c SET DEFAULT ('x')",
        ),
        ({"server_default": None}, "ALTER TABLE t ALTER COLUMN c DROP DEFAULT"),
    ],
)
def test_googlesql_alter_column_renders_one_statement_in_spanner_syntax(
    kwargs: dict[str, Any], expected: str
) -> None:
    sql = render(GOOGLESQL, lambda op: op.alter_column("t", "c", **kwargs))
    assert expected in sql


def test_googlesql_alter_column_with_type_and_default_is_two_statements() -> None:
    sql = render(
        GOOGLESQL,
        lambda op: op.alter_column(
            "t",
            "c",
            type_=sa.String(40),
            existing_nullable=True,
            server_default=sa.text("'x'"),
        ),
    )
    assert "ALTER COLUMN c STRING(40);" in sql
    assert "SET DEFAULT ('x')" in sql


def test_postgresql_alter_column_uses_the_standard_forms() -> None:
    sql = render(
        POSTGRESQL,
        lambda op: op.alter_column(
            "t", "c", nullable=False, existing_type=sa.String(20), server_default=sa.text("'x'")
        ),
    )
    assert "SET NOT NULL" in sql
    assert "SET DEFAULT ('x')" in sql


def test_postgresql_type_change_restates_not_null() -> None:
    sql = render(
        POSTGRESQL,
        lambda op: op.alter_column(
            "t", "c", type_=sa.String(40), existing_type=sa.String(20), existing_nullable=False
        ),
    )
    assert "TYPE character varying(40)" in sql
    assert "SET NOT NULL" in sql


@pytest.mark.parametrize("url", [GOOGLESQL, POSTGRESQL])
@pytest.mark.parametrize(
    ("run", "message"),
    [
        (lambda op: op.alter_column("t", "c", new_column_name="d"), "cannot rename column t.c"),
        (lambda op: op.alter_column("t", "c", comment="x"), "no comments"),
        (lambda op: op.create_table_comment("t", "x"), "no comments"),
        (lambda op: op.drop_table_comment("t"), "no comments"),
        (lambda op: op.create_primary_key("pk", "t", ["c"]), "cannot add a primary key"),
        (lambda op: op.drop_constraint("pk", "t", type_="primary"), "cannot drop the primary key"),
    ],
)
def test_what_spanner_cannot_do_raises_before_any_ddl(
    url: str, run: Callable[[Operations], None], message: str
) -> None:
    with pytest.raises(CommandError, match=message):
        render(url, run)


def test_googlesql_asks_for_what_it_must_restate() -> None:
    with pytest.raises(CommandError, match="existing_type"):
        render(GOOGLESQL, lambda op: op.alter_column("t", "c", nullable=False))
    with pytest.raises(CommandError, match="existing_nullable"):
        render(GOOGLESQL, lambda op: op.alter_column("t", "c", type_=sa.String(4)))


@pytest.mark.parametrize(
    ("url", "generator"),
    [(GOOGLESQL, "GENERATE_UUID()"), (POSTGRESQL, "spanner.generate_uuid()")],
)
def test_the_version_table_has_a_generated_key_and_a_unique_version(
    url: str, generator: str
) -> None:
    sql = render(url, lambda op: op.get_context()._ensure_version_table())
    assert "row_id" in sql
    assert generator in sql
    assert "alembic_version_version_num_key" in sql


@pytest.mark.parametrize("url", [GOOGLESQL, POSTGRESQL])
def test_the_version_insert_is_plain_dml(url: str) -> None:
    """``THEN RETURN`` would stop the DB-API from running the first migration again on an abort."""
    captured: dict[str, str] = {}

    def insert(op: Operations) -> None:
        table = op.get_context()._version
        statement = table.insert().values(version_num="0001")
        captured["sql"] = str(statement.compile(dialect=op.get_bind().dialect))

    render(url, insert)
    assert "RETURN" not in captured["sql"].upper()


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("'0'::bigint", "0"),
        ("0", "0"),
        ("'-5'::bigint", "-5"),
        ("(0)", "0"),
        ("'a'::character varying", "'a'"),
        ("'a'::text", "'a'"),
        ("'a'", "'a'"),
        ("'a::b'", "'a::b'"),
        ("'v1::stable'", "'v1::stable'"),
        ("CASE WHEN x THEN 'a'::text ELSE 'b'::text END", "CASE WHEN x THEN 'a' ELSE 'b' END"),
        ("(1) + (2)", "(1) + (2)"),
        ("((1) + (2))", "(1) + (2)"),
        ("CURRENT_TIMESTAMP()", "CURRENT_TIMESTAMP()"),
        (None, None),
    ],
)
def test_postgresql_default_normalization(raw: str | None, normalized: str | None) -> None:
    assert _normalize_default(raw, postgresql=True) == normalized


def test_googlesql_defaults_are_compared_as_reported() -> None:
    assert _normalize_default("'0'", postgresql=False) == "'0'"
    assert _normalize_default("(0)", postgresql=False) == "0"
    assert _normalize_default("'a'::text", postgresql=False) == "'a'::text"


@pytest.mark.parametrize("query", ["", "?dialect=postgresql"])
def test_resolving_the_url_registers_the_impl_in_a_fresh_interpreter(query: str) -> None:
    """Alembic has no entry point for impls: the dialect class imports the package itself."""
    import subprocess
    import sys

    code = (
        "from sqlalchemy.engine import make_url\n"
        "from alembic.ddl.impl import DefaultImpl\n"
        f"dialect = make_url({GOOGLESQL + query!r}).get_dialect()()\n"
        "print(DefaultImpl.get_by_dialect(dialect).__name__)\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "SpannerImpl"


def test_importing_the_package_first_has_no_import_cycle() -> None:
    import subprocess
    import sys

    subprocess.run(
        [sys.executable, "-I", "-c", "import aiospanner.alembic"], check=True, capture_output=True
    )


@pytest.mark.parametrize("url", [GOOGLESQL, POSTGRESQL])
def test_a_type_change_sets_the_default_again(url: str) -> None:
    """Spanner drops the default of a column whose type changes."""
    sql = render(
        url,
        lambda op: op.alter_column(
            "t",
            "c",
            type_=sa.String(40),
            existing_type=sa.String(20),
            existing_nullable=True,
            existing_server_default=sa.text("'x'"),
        ),
    )
    assert sql.index("40") < sql.index("SET DEFAULT ('x')")


def test_a_new_default_is_not_set_twice() -> None:
    sql = render(
        GOOGLESQL,
        lambda op: op.alter_column(
            "t",
            "c",
            type_=sa.String(40),
            existing_nullable=True,
            server_default=sa.text("'y'"),
            existing_server_default=sa.text("'x'"),
        ),
    )
    assert sql.count("SET DEFAULT") == 1
    assert "'y'" in sql


def test_postgresql_type_change_without_existing_nullable_is_refused() -> None:
    with pytest.raises(CommandError, match="existing_nullable"):
        render(POSTGRESQL, lambda op: op.alter_column("t", "c", type_=sa.String(40)))


@pytest.mark.parametrize("url", [GOOGLESQL, POSTGRESQL])
def test_a_computed_default_is_refused_before_any_ddl(url: str) -> None:
    buffer = io.StringIO()
    dialect = sa.engine.url.make_url(url).get_dialect()()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": buffer}
    )
    with pytest.raises(CommandError, match="computed or identity"):
        Operations(context).alter_column(
            "t",
            "c",
            nullable=False,
            existing_type=sa.BigInteger(),
            server_default=sa.Computed("1"),
        )
    assert buffer.getvalue() == ""


def test_an_alembic_that_cannot_be_imported_does_not_break_the_dialect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Registration is best effort: engines of applications that never migrate keep working."""
    from types import SimpleNamespace

    from aiospanner.sqlalchemy import dialect as dialect_module

    def fail(name: str) -> None:
        raise ImportError("cannot import name 'ComparisonResult'")

    # A stand-in for the module, so the real package is not imported twice.
    stub = SimpleNamespace(
        util=SimpleNamespace(find_spec=lambda name: object()), import_module=fail
    )
    monkeypatch.setattr(dialect_module, "importlib", stub)
    with pytest.warns(UserWarning, match="could not be imported"):
        dialect_module._register_alembic_impl()
