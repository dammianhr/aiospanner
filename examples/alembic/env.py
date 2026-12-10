"""Alembic's async ``env.py``, with the database URL taken from the environment."""

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from models import metadata
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import async_engine_from_config


class Settings(BaseModel):
    """What the environment can override: the URL of ``alembic.ini``."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    database_url: str | None = Field(None, validation_alias="DATABASE_URL")

    @field_validator("database_url", mode="before")
    @classmethod
    def _check_url(cls, value: object) -> object:
        """Leave an empty value unset and reject a URL that is not a Spanner one."""
        if not value:
            return None
        try:
            url = make_url(str(value))
        except ArgumentError:
            raise ValueError("must be a database URL: spanner+aiospanner:///projects/...") from None
        if url.get_backend_name() != "spanner" or not url.database:
            raise ValueError(f"must be a spanner+aiospanner URL with a database, not {value!r}")
        return str(value)


config = context.config
if config.config_file_name is not None:
    # Keep the loggers of the application: the default disables them.
    fileConfig(config.config_file_name, disable_existing_loggers=False)
if url := Settings.model_validate(os.environ).database_url:
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))

# Compare types and defaults too, so autogenerate notices a widened column.
OPTIONS = {"target_metadata": metadata, "compare_type": True, "compare_server_default": True}


def run_migrations_offline() -> None:
    """Write the SQL of the migrations instead of running it: ``alembic upgrade head --sql``."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **OPTIONS,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, **OPTIONS)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run the migrations on an async engine: Alembic itself is synchronous."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
