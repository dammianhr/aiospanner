"""Fine-grained access control on real Spanner: a read-only database role."""

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager

import pytest
import pytest_asyncio
from google.api_core import exceptions as gexc
from sqlalchemy import exc, text
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner import Database, DatabasePath, Mutation, ProgrammingError

pytestmark = pytest.mark.cloud

BACKENDS = ["native", "threaded"]
ROLE = "reader"

Opener = Callable[..., AbstractAsyncContextManager[Database]]
Factory = Callable[[Sequence[str]], Awaitable[DatabasePath]]

SCHEMA = [
    "CREATE TABLE granted (id INT64 NOT NULL, v STRING(MAX)) PRIMARY KEY (id)",
    "CREATE TABLE hidden (id INT64 NOT NULL) PRIMARY KEY (id)",
    f"CREATE ROLE {ROLE}",
    f"GRANT SELECT ON TABLE granted TO ROLE {ROLE}",
]
SEED = [(1, "one"), (2, "two")]


@pytest_asyncio.fixture(scope="module")
async def fgac_path(cloud_database_factory: Factory, open_cloud_database: Opener) -> DatabasePath:
    path = await cloud_database_factory(SCHEMA)
    async with open_cloud_database(path, "native") as admin:
        await admin.insert("granted", ["id", "v"], SEED)
        await admin.insert("hidden", ["id"], [(1,)])
    return path


def _denied(error: ProgrammingError) -> None:
    assert isinstance(error.__cause__, gexc.PermissionDenied), repr(error.__cause__)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_role_can_select_granted_table(
    backend: str, fgac_path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(fgac_path, backend, database_role=ROLE) as db:
        rows = await db.execute("SELECT id, v FROM granted ORDER BY id")
        assert rows.rows == SEED
        streamed = [row async for row in db.stream("SELECT id FROM granted ORDER BY id")]
        assert streamed == [(1,), (2,)]
        with pytest.raises(ProgrammingError) as hidden:
            await db.execute("SELECT id FROM hidden")
        _denied(hidden.value)


@pytest.mark.parametrize("backend", BACKENDS)
async def test_role_cannot_write(
    backend: str, fgac_path: DatabasePath, open_cloud_database: Opener
) -> None:
    async with open_cloud_database(fgac_path, backend, database_role=ROLE) as db:
        with pytest.raises(ProgrammingError) as dml:
            async with db.transaction() as txn:
                await txn.execute_update("UPDATE granted SET v = 'changed' WHERE id = 1")
        _denied(dml.value)

        with pytest.raises(ProgrammingError) as mutation:
            await db.insert("granted", ["id", "v"], [(3, "three")])
        _denied(mutation.value)

        with pytest.raises(ProgrammingError) as applied:
            await db.apply([Mutation.delete("granted", [(1,)])])
        _denied(applied.value)

        assert (await db.execute("SELECT id, v FROM granted ORDER BY id")).rows == SEED


@pytest.mark.parametrize("backend", BACKENDS)
async def test_sqlalchemy_url_database_role(backend: str, fgac_path: DatabasePath) -> None:
    engine = create_async_engine(
        f"spanner+aiospanner:///{fgac_path}?backend={backend}&database_role={ROLE}"
    )
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(text("SELECT id, v FROM granted ORDER BY id"))).all()
            assert [tuple(row) for row in rows] == SEED
        with pytest.raises(exc.ProgrammingError) as info:
            async with engine.begin() as conn:
                await conn.execute(text("INSERT INTO granted (id, v) VALUES (3, 'three')"))
        assert isinstance(info.value.orig, ProgrammingError)
        _denied(info.value.orig)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT COUNT(*) FROM granted")) == len(SEED)
    finally:
        await engine.dispose()
