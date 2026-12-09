"""Migrate a database on the Spanner emulator, on both backends and both dialects.

Start the emulator and run it from the repository root::

    docker compose -f docker/compose.yml up -d
    SPANNER_EMULATOR_HOST=localhost:9010 python examples/alembic/run.py

For each backend (``native``, ``threaded``) and dialect (GoogleSQL, PostgreSQL) it
upgrades to the first revision, adds a row, upgrades to the head (which fills in
the new column of that row), checks that the migrations match ``models.py``, and
downgrades back to an empty schema.
"""

import asyncio
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from models import metadata
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner.testing.emulator import create_database, drop_database

HERE = Path(__file__).resolve().parent


def migrations_config(url: str) -> Config:
    """Alembic's configuration for this directory, pointed at one database."""
    config = Config(str(HERE / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def pending_changes(connection: sa.Connection) -> list[object]:
    """What autogenerate would still write: nothing, when the migrations match the models."""
    context = MigrationContext.configure(
        connection, opts={"compare_type": True, "compare_server_default": True}
    )
    return compare_metadata(context, metadata)


async def run(backend: str, dialect: str) -> None:
    path = await create_database(dialect=dialect)
    url = f"spanner+aiospanner:///{path}?backend={backend}"
    if dialect == "postgresql":
        url += "&dialect=postgresql"
    config = migrations_config(url)
    engine = create_async_engine(url)
    print(f"\n=== backend: {backend}, dialect: {dialect} ===")
    try:
        # Alembic runs the async env.py with asyncio.run: give it a thread of its own.
        await asyncio.to_thread(command.upgrade, config, "0001")
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("INSERT INTO singers (singer_id, name) VALUES (1, 'Ada')")
            )
        await asyncio.to_thread(command.upgrade, config, "head")
        async with engine.connect() as connection:
            rows = (await connection.execute(sa.text("SELECT name, country FROM singers"))).all()
            print("singers after the upgrade ->", [tuple(row) for row in rows])
            assert [tuple(row) for row in rows] == [("Ada", "AR")]
            changes = await connection.run_sync(pending_changes)
            print("differences from models.py ->", changes)
            assert changes == []

        await asyncio.to_thread(command.downgrade, config, "base")
        async with engine.connect() as connection:
            tables = await connection.run_sync(lambda c: sa.inspect(c).get_table_names())
        print("tables after the downgrade ->", tables)
        assert tables == ["alembic_version"]
    finally:
        await engine.dispose()
        await drop_database(path)


async def main() -> None:
    for backend in ("native", "threaded"):
        for dialect in ("googlesql", "postgresql"):
            await run(backend, dialect)
    print("\nall examples ok")


asyncio.run(main())
