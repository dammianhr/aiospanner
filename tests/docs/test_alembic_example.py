"""Run examples/alembic against the emulator: the project the docs page describes."""

import asyncio
import io
import logging
import sys
from collections.abc import Iterator
from contextlib import redirect_stdout
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner.testing import create_database, drop_database

pytest.importorskip("alembic")

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory

EXAMPLE = Path(__file__).resolve().parents[2] / "examples" / "alembic"


@pytest.fixture(autouse=True)
def example_on_path() -> Iterator[None]:
    """``env.py`` imports ``models`` from the example directory."""
    sys.path.insert(0, str(EXAMPLE))
    sys.modules.pop("models", None)
    sys.modules.pop("config", None)
    # env.py configures logging from alembic.ini: put the root logger back afterwards.
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    alembic_level = logging.getLogger("alembic").level
    try:
        yield
    finally:
        sys.path.remove(str(EXAMPLE))
        sys.modules.pop("models", None)
        sys.modules.pop("config", None)
        root.handlers[:] = handlers
        root.setLevel(level)
        logging.getLogger("alembic").setLevel(alembic_level)


def config(url: str) -> Config:
    cfg = Config(str(EXAMPLE / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def test_the_example_has_one_linear_history() -> None:
    script = ScriptDirectory.from_config(
        config("spanner+aiospanner:///projects/p/instances/i/databases/d")
    )
    assert script.get_heads() == ["0002"]
    assert [r.revision for r in script.walk_revisions()] == ["0002", "0001"]


def test_offline_mode_writes_the_sql_of_the_example() -> None:
    buffer = io.StringIO()
    cfg = config("spanner+aiospanner:///projects/p/instances/i/databases/d")
    with redirect_stdout(buffer):
        command.upgrade(cfg, "head", sql=True)
    sql = buffer.getvalue()
    assert "CREATE TABLE singers" in sql
    assert "INTERLEAVE IN PARENT singers ON DELETE CASCADE" in sql
    assert "UPDATE singers SET country = 'AR'" in sql
    assert "ALTER COLUMN country STRING(2) NOT NULL" in sql


def test_database_url_in_the_environment_overrides_the_ini_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", "spanner+aiospanner:///projects/p/instances/i/databases/env")
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        command.upgrade(
            config("spanner+aiospanner:///projects/p/instances/i/databases/d"), "head", sql=True
        )
    assert "CREATE TABLE singers" in buffer.getvalue()


def test_an_empty_database_url_counts_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "")
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        command.upgrade(
            config("spanner+aiospanner:///projects/p/instances/i/databases/d"), "head", sql=True
        )
    assert "CREATE TABLE singers" in buffer.getvalue()


@pytest.mark.parametrize("value", ["not a url", "postgresql://u@h/db", "spanner+aiospanner://"])
def test_a_database_url_that_is_not_a_spanner_url_names_the_variable(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", value)
    cfg = config("spanner+aiospanner:///projects/p/instances/i/databases/d")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        command.upgrade(cfg, "head", sql=True)


@pytest.mark.integration
@pytest.mark.parametrize("dialect", ["googlesql", "postgresql"])
@pytest.mark.parametrize("backend", ["native", "threaded"])
async def test_the_example_migrates_and_matches_its_models(backend: str, dialect: str) -> None:
    from models import metadata

    path = await create_database(dialect=dialect)
    url = f"spanner+aiospanner:///{path}?backend={backend}"
    if dialect == "postgresql":
        url += "&dialect=postgresql"
    cfg = config(url)
    engine = create_async_engine(url)
    try:
        await asyncio.to_thread(command.upgrade, cfg, "0001")
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("INSERT INTO singers (singer_id, name) VALUES (1, 'Ada'), (2, 'Grace')")
            )
        await asyncio.to_thread(command.upgrade, cfg, "head")

        def inspect_database(connection: sa.Connection) -> tuple[list[object], bool]:
            context = MigrationContext.configure(
                connection, opts={"compare_type": True, "compare_server_default": True}
            )
            columns = sa.inspect(connection).get_columns("singers")
            nullable = next(c["nullable"] for c in columns if c["name"] == "country")
            return compare_metadata(context, metadata), bool(nullable)

        async with engine.connect() as connection:
            rows = (await connection.execute(sa.text("SELECT country FROM singers"))).all()
            differences, country_nullable = await connection.run_sync(inspect_database)
        assert [row[0] for row in rows] == ["AR", "AR"]
        assert differences == []
        assert country_nullable is False

        await asyncio.to_thread(command.downgrade, cfg, "base")
        async with engine.connect() as connection:
            tables = await connection.run_sync(lambda c: sa.inspect(c).get_table_names())
        assert tables == ["alembic_version"]
    finally:
        await engine.dispose()
        await drop_database(path)
