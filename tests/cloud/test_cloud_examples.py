"""The FastAPI and Alembic examples on real Spanner, on both backends.

The examples are tested against the emulator by ``tests/docs``. These tests run them
on a real database: the emulator accepted some DDL that the service rejects, and the
migrations change a schema while Spanner may abort the first transaction after it.
Alembic runs on GoogleSQL and PostgreSQL-dialect databases.
"""

import asyncio
import importlib.util
import sys
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner import DatabasePath

pytestmark = pytest.mark.cloud

CloudDatabaseFactory = Callable[..., Awaitable[DatabasePath]]

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")
pytest.importorskip("alembic")

from alembic import command  # noqa: E402
from alembic.autogenerate import compare_metadata  # noqa: E402
from alembic.config import Config  # noqa: E402
from alembic.runtime.migration import MigrationContext  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
BACKENDS = ["native", "threaded"]


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


async def test_fastapi_example_on_cloud_spanner(
    backend: str, cloud_database_factory: CloudDatabaseFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = await cloud_database_factory(())
    sys.path.insert(0, str(EXAMPLES / "fastapi"))
    sys.modules.pop("config", None)
    try:
        module = load_module("cloud_examples_fastapi_app", EXAMPLES / "fastapi" / "app.py")
    finally:
        sys.path.remove(str(EXAMPLES / "fastapi"))
        sys.modules.pop("config", None)
    monkeypatch.setenv("DATABASE_URL", f"spanner+aiospanner:///{path}?backend={backend}")
    async with module.app.router.lifespan_context(module.app):
        transport = httpx.ASGITransport(app=module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/health")).json() == {"select_1": 1}

            ids = {}
            for name, vector in [("north", [1, 0, 0]), ("east", [0, 1, 0]), ("up", [0.9, 0.1, 0])]:
                response = await client.post("/items", json={"name": name, "embedding": vector})
                assert response.status_code == 201, response.text
                ids[name] = response.json()["id"]
            assert (await client.get(f"/items/{ids['east']}")).json()["name"] == "east"

            hits = (
                await client.get("/search", params=[("q", 1), ("q", 0), ("q", 0), ("k", 2)])
            ).json()
            assert [hit["name"] for hit in hits] == ["north", "up"]

            batch = [
                {"id": str(uuid.uuid4()), "name": f"bulk{n}", "embedding": [n, 1, 0]}
                for n in range(4)
            ]
            loaded = await client.post("/items/batch", json={"items": batch})
            assert loaded.status_code == 201, loaded.text
            assert loaded.json() == {"rows": 4, "commits": 1}
            assert (await client.post("/items/batch", json={"items": batch})).status_code == 201

            item = {"id": ids["east"], "name": "east", "embedding": [0, 1, 0]}
            assert (await client.post("/items", json=item)).status_code == 409
            assert (await client.delete(f"/items/{ids['up']}")).status_code == 204
            assert (await client.get(f"/items/{ids['up']}")).status_code == 404

            # Concurrent increments of one counter are retried when Spanner aborts them.
            results = await asyncio.gather(*[client.post("/counters/hits/incr") for _ in range(10)])
            assert all(r.status_code == 200 for r in results), [r.text for r in results]
            assert (await client.get("/counters/hits")).json() == {"value": 10}


@pytest.fixture
def alembic_example() -> Iterator[Path]:
    """``env.py`` imports ``models`` from the example directory."""
    directory = EXAMPLES / "alembic"
    sys.path.insert(0, str(directory))
    sys.modules.pop("models", None)
    sys.modules.pop("config", None)
    try:
        yield directory
    finally:
        sys.path.remove(str(directory))
        sys.modules.pop("models", None)
        sys.modules.pop("config", None)


def _url(path: DatabasePath, backend: str, dialect: str) -> str:
    url = f"spanner+aiospanner:///{path}?backend={backend}"
    return url + "&dialect=postgresql" if dialect == "postgresql" else url


@pytest.mark.parametrize("dialect", ["googlesql", "postgresql"])
async def test_alembic_example_on_cloud_spanner(
    backend: str,
    dialect: str,
    alembic_example: Path,
    cloud_database_factory: CloudDatabaseFactory,
) -> None:
    from models import metadata

    path = await cloud_database_factory((), dialect=dialect)
    url = _url(path, backend, dialect)
    cfg = Config(str(alembic_example / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    # Cloud Spanner can abort the first read-write transaction on a connection that did not
    # apply the schema change. Autocommit runs the INSERT in a retried transaction and the
    # reads as single-use reads, which a schema change cannot abort.
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        await asyncio.to_thread(command.upgrade, cfg, "0001")
        async with engine.begin() as connection:
            await connection.execute(
                sa.text("INSERT INTO singers (singer_id, name) VALUES (1, 'Ada'), (2, 'Grace')")
            )
        await asyncio.to_thread(command.upgrade, cfg, "head")

        def pending(connection: sa.Connection) -> list[Any]:
            context = MigrationContext.configure(
                connection, opts={"compare_type": True, "compare_server_default": True}
            )
            return compare_metadata(context, metadata)

        async with engine.connect() as connection:
            rows = (await connection.execute(sa.text("SELECT country FROM singers"))).all()
            differences = await connection.run_sync(pending)
            versions = (
                await connection.execute(sa.text("SELECT version_num FROM alembic_version"))
            ).all()
        assert [row[0] for row in rows] == ["AR", "AR"]
        assert differences == []
        assert [row[0] for row in versions] == ["0002"]

        await asyncio.to_thread(command.downgrade, cfg, "base")
        async with engine.connect() as connection:
            tables = await connection.run_sync(lambda c: sa.inspect(c).get_table_names())
        assert tables == ["alembic_version"]
    finally:
        await engine.dispose()
