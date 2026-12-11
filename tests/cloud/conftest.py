"""Fixtures for tests against a real Cloud Spanner instance.

Opt in with ``--run-cloud`` and set ``AIOSPANNER_CLOUD_INSTANCE`` to
``projects/<project>/instances/<instance>``. Authentication uses Application
Default Credentials. Without ``--run-cloud`` every test of this directory is
skipped before anything touches the network; with it, a missing instance or a
set ``SPANNER_EMULATOR_HOST`` fails the run instead of skipping it.

Every database the session creates is named ``aiosp-<yymmddhhmm>-<hex>`` (UTC),
so a leftover is recognizable and dated, and is dropped when the session ends.
Drops that fail are reported once, after all drops were tried, as a
:class:`CloudCleanupWarning` naming every leftover database.

Creating a database on real Spanner takes seconds and DDL takes longer, so the
modules share a few databases and isolate their tests with unique keys:

- ``core_database_path`` (session): the data API, reads and transactions modules.
- One database per module for access control, vector search and SQLAlchemy.

The session keeps every database until it ends, and an instance allows 10 databases
per 100 processing units. The whole directory in one session reached the limit of
20 databases on an instance of 200 PU, so give it more or run the modules in
separate sessions; the modules that failed for that reason passed that way.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import os
import re
import uuid
import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
import pytest_asyncio

from aiospanner import Database
from aiospanner.config import EMULATOR_HOST_ENV, DatabasePath

INSTANCE_ENV = "AIOSPANNER_CLOUD_INSTANCE"
CREATE_TIMEOUT = 900.0
"""Seconds to wait for a database (and its schema) to be created."""
CLOSE_TIMEOUT = 15.0
"""Seconds ``Database.close()`` may take before the test fails."""

_INSTANCE_RE = re.compile(r"^projects/(?P<project>[^/]+)/instances/(?P<instance>[^/]+)$")

CloudDatabaseFactory = Callable[..., Awaitable[DatabasePath]]
CloudDatabaseOpener = Callable[..., AbstractAsyncContextManager[Database]]

CORE_SCHEMA = [
    """CREATE TABLE things (
        id INT64 NOT NULL,
        name STRING(MAX),
        active BOOL,
        score FLOAT64,
        price NUMERIC,
        meta JSON,
        data BYTES(MAX),
        day DATE,
        created TIMESTAMP,
        uid UUID,
        tags ARRAY<STRING(MAX)>,
        embedding ARRAY<FLOAT32>(vector_length=>3),
    ) PRIMARY KEY (id)""",
    "CREATE TABLE counters (name STRING(128) NOT NULL, value INT64 NOT NULL) PRIMARY KEY (name)",
    "CREATE TABLE stale (id STRING(64) NOT NULL, v INT64) PRIMARY KEY (id)",
    """CREATE TABLE bulk (
        run STRING(32) NOT NULL,
        id INT64 NOT NULL,
        a INT64,
        b INT64,
        c STRING(16),
    ) PRIMARY KEY (run, id)""",
    "CREATE TABLE watched (id STRING(64) NOT NULL, v INT64) PRIMARY KEY (id)",
    "CREATE CHANGE STREAM watched_changes FOR watched OPTIONS (allow_txn_exclusion = true)",
    "CREATE TABLE ddl_native (id INT64 NOT NULL) PRIMARY KEY (id)",
    "CREATE TABLE ddl_threaded (id INT64 NOT NULL) PRIMARY KEY (id)",
]
"""Schema of the shared database; ``ddl_<backend>`` tables are altered by the DDL test."""


class CloudCleanupWarning(UserWarning):
    """A database created by the cloud tests could not be dropped."""


@dataclass(frozen=True, slots=True)
class CloudInstance:
    """The instance named by ``AIOSPANNER_CLOUD_INSTANCE``."""

    project: str
    instance: str


@pytest.fixture(scope="session")
def cloud_instance(request: pytest.FixtureRequest) -> Iterator[CloudInstance]:
    """Read the target instance; touch the cloud only when ``--run-cloud`` is given.

    Without ``--run-cloud`` every test of this directory is skipped here, so a
    module that forgets ``pytestmark`` cannot reach a real instance. With it, an
    environment that cannot run the tests fails instead of skipping: an explicit
    opt-in must not look green.

    An empty ``SPANNER_EMULATOR_HOST`` is removed for the rest of the session:
    google-cloud-spanner's ``Client`` checks it with ``is not None`` and would
    open a channel to ``''`` instead of the real endpoint.
    """
    if not request.config.getoption("--run-cloud", default=False):
        pytest.skip("cloud tests need --run-cloud and a real Spanner instance")
    if os.environ.get(EMULATOR_HOST_ENV):
        pytest.fail(
            f"{EMULATOR_HOST_ENV} is set: google-cloud-spanner's Client reads it directly "
            "and would send cloud tests to the emulator; neither emulator_host=None nor "
            "the spanner+aiospanner URL can override it. Unset it (or set it empty)."
        )
    value = os.environ.get(INSTANCE_ENV, "").strip()
    if not value:
        pytest.fail(
            f"--run-cloud was given but {INSTANCE_ENV} is not set; export it as "
            "projects/<project>/instances/<instance>"
        )
    match = _INSTANCE_RE.match(value)
    if match is None:
        pytest.fail(f"{INSTANCE_ENV}={value!r} is not projects/<project>/instances/<instance>")
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv(EMULATOR_HOST_ENV, raising=False)
        yield CloudInstance(**match.groupdict())


@pytest.fixture(autouse=True)
def _cloud_only(cloud_instance: CloudInstance) -> None:
    """Apply the instance checks to every test of this directory."""


def _new_database_id() -> str:
    """Return ``aiosp-<yymmddhhmm>-<12 hex>``: 29 characters, a valid Spanner id."""
    stamp = dt.datetime.now(dt.UTC).strftime("%y%m%d%H%M")
    return f"aiosp-{stamp}-{uuid.uuid4().hex[:12]}"


def _drop(spanner_instance: Any, database_id: str) -> None:
    from google.api_core import exceptions as gexc

    with contextlib.suppress(gexc.NotFound):  # creation failed before the database existed
        spanner_instance.database(database_id).drop()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def cloud_database_factory(
    cloud_instance: CloudInstance,
) -> AsyncIterator[CloudDatabaseFactory]:
    """Create databases on the cloud instance and drop them when the session ends."""
    from google.cloud.spanner_v1 import Client

    client = Client(project=cloud_instance.project, disable_builtin_metrics=True)
    spanner_instance = client.instance(cloud_instance.instance)
    created: list[DatabasePath] = []

    async def create(ddl: Sequence[str] = (), dialect: str = "googlesql") -> DatabasePath:
        from google.cloud.spanner_admin_database_v1 import DatabaseDialect

        database_id = _new_database_id()
        path = DatabasePath(cloud_instance.project, cloud_instance.instance, database_id)
        created.append(path)  # registered first: a create that times out may still finish
        if dialect == "postgresql":
            # PostgreSQL databases take no schema when created: apply it afterwards.
            database = spanner_instance.database(
                database_id, database_dialect=DatabaseDialect.POSTGRESQL
            )
            await asyncio.to_thread(lambda: database.create().result(timeout=CREATE_TIMEOUT))
            if ddl:
                await asyncio.to_thread(
                    lambda: database.update_ddl(list(ddl)).result(timeout=CREATE_TIMEOUT)
                )
            return path
        database = spanner_instance.database(database_id, ddl_statements=list(ddl))
        await asyncio.to_thread(lambda: database.create().result(timeout=CREATE_TIMEOUT))
        return path

    yield create
    leftovers: list[str] = []
    for path in created:
        try:
            await asyncio.to_thread(_drop, spanner_instance, path.database)
        except Exception as exc:  # noqa: BLE001 - keep dropping the rest; the warning names it
            leftovers.append(f"{path} ({exc!r})")
    if leftovers:
        # One warning after the loop: with `-W error` it raises, and must not skip a drop.
        warnings.warn(
            "could not drop cloud test databases, drop them by hand: " + "; ".join(leftovers),
            CloudCleanupWarning,
            stacklevel=1,
        )


@pytest.fixture(scope="session")
def open_cloud_database() -> CloudDatabaseOpener:
    """Return an opener for :class:`Database` that always targets the real endpoint."""

    @asynccontextmanager
    async def opener(path: DatabasePath, backend: str, **options: Any) -> AsyncIterator[Database]:
        database = Database.from_path(path, backend=backend, emulator_host=None, **options)
        try:
            await database.open()
            yield database
        finally:
            await asyncio.wait_for(database.close(), CLOSE_TIMEOUT)

    return opener


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def core_database_path(cloud_database_factory: CloudDatabaseFactory) -> DatabasePath:
    """The database shared by the data API, reads and transactions modules."""
    return await cloud_database_factory(CORE_SCHEMA)
