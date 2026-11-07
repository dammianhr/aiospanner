"""Helpers to create and drop throwaway databases on the Spanner emulator.

They use the stable synchronous admin client in a worker thread, so they work
regardless of the backend under test.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Sequence
from typing import Any

from aiospanner.config import EMULATOR_HOST_ENV, DatabasePath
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
    return os.environ.get(EMULATOR_HOST_ENV) or None


def _client(project: str, host: str) -> Any:
    from google.auth.credentials import AnonymousCredentials
    from google.cloud.spanner_v1 import Client

    return Client(
        project=project,
        credentials=AnonymousCredentials(),
        client_options={"api_endpoint": host},
        disable_builtin_metrics=True,
    )


def _create(
    project: str, instance_id: str, database_id: str, ddl: Sequence[str], host: str
) -> None:
    client = _client(project, host)
    config = f"projects/{project}/instanceConfigs/emulator-config"
    instance = client.instance(instance_id, configuration_name=config, node_count=1)
    if not instance.exists():
        try:
            instance.create().result(timeout=60)
        except Exception as exc:
            if "already exists" not in str(exc).lower():
                raise
    database = instance.database(database_id, ddl_statements=list(ddl))
    database.create().result(timeout=120)


def _drop(path: DatabasePath, host: str) -> None:
    client = _client(path.project, host)
    client.instance(path.instance).database(path.database).drop()


async def create_database(
    ddl: Sequence[str] = (),
    *,
    project: str = DEFAULT_PROJECT,
    instance: str = DEFAULT_INSTANCE,
    database: str | None = None,
    host: str | None = None,
) -> DatabasePath:
    """Create a database on the emulator, creating the instance if needed.

    Args:
        ddl: Schema statements applied at creation.
        project: Project id; the emulator accepts any.
        instance: Instance id.
        database: Database id. Defaults to a random ``t<hex>`` id.
        host: Emulator ``host:port``. Defaults to ``SPANNER_EMULATOR_HOST``.

    Returns:
        The path of the new database.

    Raises:
        ConfigurationError: If no emulator host is configured.
    """
    host = host or emulator_host()
    if not host:
        raise ConfigurationError(f"{EMULATOR_HOST_ENV} is not set")
    database = database or f"t{uuid.uuid4().hex[:20]}"
    await asyncio.to_thread(_create, project, instance, database, ddl, host)
    return DatabasePath(project, instance, database)


async def drop_database(path: DatabasePath, *, host: str | None = None) -> None:
    """Drop a database created on the emulator.

    Args:
        path: The database to drop.
        host: Emulator ``host:port``. Defaults to ``SPANNER_EMULATOR_HOST``.

    Raises:
        ConfigurationError: If no emulator host is configured.
    """
    host = host or emulator_host()
    if not host:
        raise ConfigurationError(f"{EMULATOR_HOST_ENV} is not set")
    await asyncio.to_thread(_drop, path, host)
