"""Call the app in process against the Spanner emulator, on both backends.

Start the emulator and run it from the repository root::

    docker compose -f docker/compose.yml up -d
    SPANNER_EMULATOR_HOST=localhost:9010 python examples/fastapi/run.py
"""

import asyncio
import logging
import os
import uuid

import httpx
from app import app

from aiospanner.testing.emulator import create_database, drop_database

# The 400 below is expected, and the app logs a rejected statement as a warning.
logging.getLogger("aiospanner.fastapi").setLevel(logging.ERROR)


async def run(backend: str) -> None:
    path = await create_database(())
    os.environ["DATABASE_PATH"] = str(path)
    os.environ["AIOSPANNER_BACKEND"] = backend
    try:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                print(f"\n=== backend: {backend} ===")
                r = await client.get("/health")
                print("GET /health ->", r.status_code, r.json())

                ids = {}
                for name, vec in [("north", [1, 0, 0]), ("east", [0, 1, 0]), ("up", [0.9, 0.1, 0])]:
                    r = await client.post("/items", json={"name": name, "embedding": vec})
                    assert r.status_code == 201, r.text
                    ids[name] = r.json()["id"]
                    print("POST /items", name, "->", r.status_code)

                r = await client.get(f"/items/{ids['east']}")
                print("GET /items/{id} ->", r.status_code, r.json()["name"], r.json()["embedding"])
                r = await client.get("/items/00000000-0000-0000-0000-000000000000")
                print("GET /items/<missing> ->", r.status_code, r.json())

                r = await client.get("/search", params=[("q", 1), ("q", 0), ("q", 0), ("k", 2)])
                print("GET /search?q=1,0,0 ->", r.status_code, r.json())
                assert [h["name"] for h in r.json()] == ["north", "up"]

                batch = [
                    {"id": str(uuid.uuid4()), "name": f"bulk{n}", "embedding": [n, 1, 0]}
                    for n in range(5)
                ]
                r = await client.post("/items/batch", json={"items": batch})
                print("POST /items/batch (5 items) ->", r.status_code, r.json())
                assert r.json() == {"rows": 5, "commits": 1}
                r = await client.post("/items/batch", json={"items": batch})
                print("POST /items/batch (same 5 again) ->", r.status_code, r.json())
                assert r.status_code == 201

                names, after = [], None
                while True:
                    params = {"limit": 3} | ({"after": after} if after else {})
                    page = (await client.get("/items", params=params)).json()
                    names += [item["name"] for item in page["items"]]
                    after = page["next_after"]
                    if after is None:
                        break
                print("GET /items?limit=3, page by page ->", len(names), "items")
                assert len(names) == 8

                item = {"id": ids["east"], "name": "east", "embedding": [0, 1, 0]}
                r = await client.post("/items", json=item)
                print("POST /items (repeated id) ->", r.status_code, r.json())
                assert r.status_code == 409
                r = await client.post("/items", json={"name": "big", "embedding": [1e39, 0, 0]})
                print("POST /items (value out of range) ->", r.status_code, r.json())
                assert r.status_code == 400
                r = await client.post("/counters/" + "x" * 80 + "/incr")
                print("POST /counters/<name too long>/incr ->", r.status_code, r.json())
                assert r.status_code == 422
                r = await client.delete(f"/items/{ids['up']}")
                print("DELETE /items/{id} ->", r.status_code)
                r = await client.delete(f"/items/{ids['up']}")
                print("DELETE /items/{id} again ->", r.status_code, r.json())

                results = await asyncio.gather(
                    *[client.post("/counters/hits/incr") for _ in range(20)]
                )
                assert all(x.status_code == 200 for x in results), [x.text for x in results]
                r = await client.get("/counters/hits")
                print("20 concurrent POST /counters/hits/incr -> GET /counters/hits ->", r.json())
                assert r.json() == {"value": 20}
    finally:
        await drop_database(path)


async def main() -> None:
    for backend in ("native", "threaded"):
        await run(backend)
    print("\nall examples ok")


asyncio.run(main())
