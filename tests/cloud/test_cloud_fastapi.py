"""aiospanner.fastapi on real Spanner, on both backends and both dialects.

The emulator tests in ``tests/integration`` cover the package; these run its lifespan,
dependencies and error handlers against the service, which rejects some statements that
the emulator accepts and reports its errors with its own classes.
"""

from collections.abc import Awaitable, Callable

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy import exc as sa_exc

from aiospanner import DatabasePath
from aiospanner.fastapi import (
    Reader,
    Session,
    Spanner,
    register_error_handlers,
    spanner_lifespan,
)

pytestmark = pytest.mark.cloud

CloudDatabaseFactory = Callable[..., Awaitable[DatabasePath]]

httpx = pytest.importorskip("httpx")

COMBINATIONS = [
    (backend, dialect)
    for backend in ("native", "threaded")
    for dialect in ("googlesql", "postgresql")
]


@pytest.mark.parametrize(("backend", "dialect"), COMBINATIONS)
async def test_fastapi_package_on_cloud_spanner(
    backend: str, dialect: str, cloud_database_factory: CloudDatabaseFactory
) -> None:
    path = await cloud_database_factory((), dialect=dialect)
    app = FastAPI(lifespan=spanner_lifespan(path, backend=backend, dialect=dialect))
    register_error_handlers(app)

    @app.get("/health")
    async def health(session: Session) -> dict[str, int]:
        return {"select_1": (await session.execute(sa.select(1))).scalar_one()}

    @app.get("/data-api")
    async def data_api(db: Spanner) -> dict[str, int]:
        await db.ping()
        return {"ok": 1}

    @app.get("/read-only")
    async def read_only(reader: Reader) -> dict[str, bool]:
        try:
            await reader.execute(sa.text("CREATE TABLE nope (id bigint PRIMARY KEY)"))
        except sa_exc.DBAPIError:
            return {"refused": True}
        return {"refused": False}

    @app.get("/missing-table")
    async def missing_table(session: Session) -> None:
        await session.execute(sa.text("SELECT * FROM no_such_table"))

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/health")).json() == {"select_1": 1}
            assert (await client.get("/data-api")).json() == {"ok": 1}
            assert (await client.get("/read-only")).json() == {"refused": True}
            # Spanner reports a missing table as an invalid argument; the default is a 500.
            assert (await client.get("/missing-table")).status_code == 500
            assert (await client.get("/health")).status_code == 200
