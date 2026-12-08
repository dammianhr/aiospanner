"""Run examples/fastapi/app.py in process against the emulator, on both backends.

The web app chapter of the tutorial includes this file, so it is tested here
the way ``examples/fastapi/run.py`` exercises it by hand.
"""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from aiospanner.testing import create_database, drop_database

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

APP = Path(__file__).resolve().parents[2] / "examples" / "fastapi" / "app.py"

pytestmark = pytest.mark.integration


def load_app() -> ModuleType:
    spec = importlib.util.spec_from_file_location("examples_fastapi_app", APP)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("backend", ["native", "threaded"])
async def test_fastapi_example(backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    app = load_app().app
    database = await create_database()
    monkeypatch.setenv("DATABASE_PATH", str(database))
    monkeypatch.setenv("AIOSPANNER_BACKEND", backend)
    try:
        await exercise(app)
    finally:
        await drop_database(database)


async def exercise(app: Any) -> None:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/health")).json() == {"select_1": 1}

            ids = {}
            for name, vector in [("north", [1, 0, 0]), ("east", [0, 1, 0]), ("up", [0.9, 0.1, 0])]:
                response = await client.post("/items", json={"name": name, "embedding": vector})
                assert response.status_code == 201, response.text
                ids[name] = response.json()["id"]

            assert (await client.get(f"/items/{ids['east']}")).json()["name"] == "east"
            missing = await client.get("/items/00000000-0000-0000-0000-000000000000")
            assert missing.status_code == 404

            params = [("q", 1), ("q", 0), ("q", 0), ("k", 2)]
            hits = (await client.get("/search", params=params)).json()
            assert [hit["name"] for hit in hits] == ["north", "up"]

            increments = await asyncio.gather(
                *[client.post("/counters/hits/incr") for _ in range(10)]
            )
            assert all(r.status_code == 200 for r in increments), [r.text for r in increments]
            assert (await client.get("/counters/hits")).json() == {"value": 10}
