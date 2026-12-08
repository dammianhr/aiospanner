"""Helpers to create and drop throwaway databases on the Spanner emulator.

They use the stable synchronous admin client in a worker thread, so they work
regardless of the backend under test.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from typing import Any

from aiospanner.backends._common import client_kwargs
from aiospanner.config import (
    EMULATOR_HOST_ENV,
    DatabaseConfig,
    DatabasePath,
    DialectKind,
    _emulator_host_from_env,
)
from aiospanner.errors import ConfigurationError

__all__ = [
    "DEFAULT_INSTANCE",
    "DEFAULT_PROJECT",
    "create_database",
    "drop_database",
    "emulator_host",
]

DEFAULT_PROJECT = "aiospanner-test"
DEFAULT_INSTANCE = "aiospanner-test"


def emulator_host() -> str | None:
    """Return ``SPANNER_EMULATOR_HOST`` or ``None`` when it is unset."""
    return _emulator_host_from_env()


def _client(path: DatabasePath, host: str) -> Any:
    from google.cloud.spanner_v1 import Client

    return Client(**client_kwargs(DatabaseConfig(path=path, emulator_host=host)))


def _create(path: DatabasePath, ddl: Sequence[str], host: str, dialect: str) -> None:
    from google.cloud.spanner_admin_database_v1 import DatabaseDialect

    client = _client(path, host)
    config = f"projects/{path.project}/instanceConfigs/emulator-config"
    instance = client.instance(path.instance, configuration_name=config, node_count=1)
    if not instance.exists():
        try:
            instance.create().result(timeout=60)
        except Exception as exc:
            if "already exists" not in str(exc).lower():
                raise
    if dialect == "postgresql":
        # Cloud Spanner rejects a schema in the CREATE DATABASE request of a
        # PostgreSQL-dialect database, so the schema goes in a second step.
        database = instance.database(path.database, database_dialect=DatabaseDialect.POSTGRESQL)
        database.create().result(timeout=120)
        if ddl:
            database.update_ddl(list(ddl)).result(timeout=120)
        return
    database = instance.database(path.database, ddl_statements=list(ddl))
    database.create().result(timeout=120)


def _drop(path: DatabasePath, host: str) -> None:
    client = _client(path, host)
    client.instance(path.instance).database(path.database).drop()


async def create_database(
    ddl: Sequence[str] = (),
    *,
    project: str = DEFAULT_PROJECT,
    instance: str = DEFAULT_INSTANCE,
    database: str | None = None,
    host: str | None = None,
    dialect: DialectKind = "googlesql",
) -> DatabasePath:
    """Create a database on the emulator, creating the instance if needed.

    Args:
        ddl: Schema statements, applied at creation (GoogleSQL) or right after
            it (PostgreSQL, whose databases take no schema when created).
        project: Project id; the emulator accepts any.
        instance: Instance id.
        database: Database id. Defaults to a random ``t<hex>`` id.
        host: Emulator ``host:port``. Defaults to ``SPANNER_EMULATOR_HOST``.
        dialect: ``"googlesql"`` (default) or ``"postgresql"``.

    Returns:
        The path of the new database.

    Raises:
        ConfigurationError: If no emulator host is configured, the dialect is
            unknown, or ``host`` differs from a non-empty ``SPANNER_EMULATOR_HOST``:
            the Spanner client reads the variable itself, so ``host`` cannot override it.
    """
    host = host or emulator_host()
    if not host:
        raise ConfigurationError(f"{EMULATOR_HOST_ENV} is not set")
    if dialect not in ("googlesql", "postgresql"):
        raise ConfigurationError(f"unknown dialect {dialect!r}")
    path = DatabasePath(project, instance, database or f"t{uuid.uuid4().hex[:20]}")
    await asyncio.to_thread(_create, path, ddl, host, dialect)
    return path


async def drop_database(path: DatabasePath, *, host: str | None = None) -> None:
    """Drop a database created on the emulator.

    Args:
        path: The database to drop.
        host: Emulator ``host:port``. Defaults to ``SPANNER_EMULATOR_HOST``.

    Raises:
        ConfigurationError: If no emulator host is configured, or ``host`` differs
            from a non-empty ``SPANNER_EMULATOR_HOST``.
    """
    host = host or emulator_host()
    if not host:
        raise ConfigurationError(f"{EMULATOR_HOST_ENV} is not set")
    await asyncio.to_thread(_drop, path, host)
