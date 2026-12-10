"""Run examples/fastapi/app.py in process against the emulator, on both backends.

The web app chapter of the tutorial includes this file, so it is tested here
the way ``examples/fastapi/run.py`` exercises it by hand. The error handler is
also checked without a database, one error class at a time.
"""

import asyncio
import importlib.util
import sys
import uuid
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from google.api_core import exceptions as gexc
from sqlalchemy import exc as sa_exc

import aiospanner
import aiospanner.fastapi
import aiospanner.fastapi.lifespan
from aiospanner.testing import create_database, drop_database

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

APP = Path(__file__).resolve().parents[2] / "examples" / "fastapi" / "app.py"
MISSING = "00000000-0000-0000-0000-000000000000"


def load_app() -> ModuleType:
    spec = importlib.util.spec_from_file_location("examples_fastapi_app", APP)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    # app.py imports ``config`` from its own directory, and the Alembic example has one too.
    sys.path.insert(0, str(APP.parent))
    sys.modules.pop("config", None)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(APP.parent))
        sys.modules.pop("config", None)
    return module


@pytest.mark.integration
@pytest.mark.parametrize("backend", ["native", "threaded"])
async def test_fastapi_example(backend: str, monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_app()
    database = await create_database()
    monkeypatch.setenv("DATABASE_URL", f"spanner+aiospanner:///{database}?backend={backend}")
    monkeypatch.setenv("APP_PAGE_SIZE_MAX", "3")
    monkeypatch.setenv("APP_BATCH_MAX_ITEMS", "4")
    try:
        async with module.app.router.lifespan_context(module.app):
            transport = httpx.ASGITransport(app=module.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                await exercise(client)
                await exercise_errors(client, module, monkeypatch)
    finally:
        await drop_database(database)


async def exercise(client: Any) -> None:
    assert (await client.get("/health")).json() == {"select_1": 1}

    ids = {}
    for name, vector in [("north", [1, 0, 0]), ("east", [0, 1, 0]), ("up", [0.9, 0.1, 0])]:
        response = await client.post("/items", json={"name": name, "embedding": vector})
        assert response.status_code == 201, response.text
        ids[name] = response.json()["id"]

    assert (await client.get(f"/items/{ids['east']}")).json()["name"] == "east"

    params = [("q", 1), ("q", 0), ("q", 0), ("k", 2)]
    hits = (await client.get("/search", params=params)).json()
    assert [hit["name"] for hit in hits] == ["north", "up"]

    # The data API loads a batch over the engine's own client.
    batch = [
        {"id": str(uuid.uuid4()), "name": f"bulk{n}", "embedding": [n, 1, 0]} for n in range(4)
    ]
    loaded = await client.post("/items/batch", json={"items": batch})
    assert loaded.status_code == 201, loaded.text
    assert loaded.json() == {"rows": 4, "commits": 1}
    # Repeating the request, as a client does after a timeout, leaves the same rows.
    assert (await client.post("/items/batch", json={"items": batch})).status_code == 201

    # Keyset pages walk all 7 items once, in key order, 3 at a time.
    seen: list[str] = []
    after = None
    pages = 0
    while True:
        query: dict[str, Any] = {"limit": 3} | ({"after": after} if after else {})
        page = (await client.get("/items", params=query)).json()
        assert len(page["items"]) <= 3
        seen += [item["id"] for item in page["items"]]
        pages += 1
        after = page["next_after"]
        assert after is None or after == seen[-1]
        if after is None:
            break
    assert pages == 3
    assert len(seen) == len(set(seen)) == 7
    assert seen == sorted(seen)
    # The last page holds exactly one page size of items and still ends with a null cursor.
    last = (await client.get("/items", params={"limit": 3, "after": seen[3]})).json()
    assert [item["id"] for item in last["items"]] == seen[4:]
    assert last["next_after"] is None
    # An id that was never stored is a valid place to start: the page begins after it.
    assert (await client.get("/items", params={"after": MISSING})).status_code == 200

    deleted = await client.delete(f"/items/{ids['up']}")
    assert deleted.status_code == 204
    assert (await client.get(f"/items/{ids['up']}")).status_code == 404

    increments = await asyncio.gather(*[client.post("/counters/hits/incr") for _ in range(10)])
    assert all(r.status_code == 200 for r in increments), [r.text for r in increments]
    assert (await client.get("/counters/hits")).json() == {"value": 10}


async def exercise_errors(client: Any, module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    # 404: no row matches.
    for response in [
        await client.get(f"/items/{MISSING}"),
        await client.delete(f"/items/{MISSING}"),
        await client.get("/counters/nothing"),
    ]:
        assert response.status_code == 404, response.text
        assert response.json() == {"detail": "not found"}

    # 409: a repeated client id.
    item = {"id": str(uuid.uuid4()), "name": "once", "embedding": [1, 1, 1]}
    assert (await client.post("/items", json=item)).status_code == 201
    conflict = await client.post("/items", json=item)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json() == {"detail": "the request conflicts with the data or its constraints"}

    # 400: Spanner rejects a value that is valid JSON, such as a float outside FLOAT32.
    # The session path (SQLAlchemy's wrapper) and the data API path (the bare error) agree.
    huge = [1e39, 0, 0]
    rejected = await client.post("/items", json={"name": "x", "embedding": huge})
    assert rejected.status_code == 400, rejected.text
    assert rejected.json() == {"detail": "the database rejected a value in the request"}
    bulk = {"items": [{"id": str(uuid.uuid4()), "name": "x", "embedding": huge}]}
    assert (await client.post("/items/batch", json=bulk)).status_code == 400

    # 422 from the database: a counter name longer than its STRING(64) column.
    too_long = await client.post("/counters/" + "x" * 80 + "/incr")
    assert too_long.status_code == 422, too_long.text
    assert too_long.json() == {"detail": "a value is out of range for its column"}

    # 422 from FastAPI or the app: a malformed body, vector, cursor or page size.
    assert (await client.post("/items", json={"name": "x", "embedding": [1, 2]})).status_code == 422
    assert (
        await client.post("/items", json={"name": "", "embedding": [1, 2, 3]})
    ).status_code == 422
    assert (await client.get("/search", params=[("q", 1)])).status_code == 422
    assert (await client.get("/items", params={"after": "not-a-uuid"})).status_code == 422
    assert (await client.get("/items", params={"limit": 0})).status_code == 422
    assert (await client.get("/items", params={"limit": 4})).status_code == 422  # above the cap
    assert (await client.post("/items/batch", json={"items": []})).status_code == 422
    no_id = {"items": [{"name": "n", "embedding": [0, 0, 0]}]}
    assert (await client.post("/items/batch", json=no_id)).status_code == 422

    # 413: more items than APP_BATCH_MAX_ITEMS.
    many = [{"id": str(uuid.uuid4()), "name": f"n{n}", "embedding": [0, 0, n]} for n in range(5)]
    assert (await client.post("/items/batch", json={"items": many})).status_code == 413

    # Errors that cannot be produced on demand are raised in place of the real call, the way
    # the client library raises them. A route sees the SQLAlchemy wrapper for the session and
    # the bare error for the data API.
    async def fail_unit(error: Exception) -> None:
        async def raiser(*args: Any, **kwargs: Any) -> None:
            raise error

        monkeypatch.setattr(module, "run_transaction", raiser)
        monkeypatch.setattr(app_db(module), "insert_or_update", raiser)

    aborted = aiospanner.TransactionAbortedError("aborted", retry_delay=2.5)
    for raised in (aborted, sa_exc.DBAPIError("UPDATE", None, aborted)):
        await fail_unit(raised)
        busy = await client.post("/counters/hits/incr")
        assert busy.status_code == 503
        assert busy.headers["retry-after"] == "3"
    busy = await client.post("/items/batch", json={"items": many[:1]})
    assert busy.status_code == 503
    assert busy.headers["retry-after"] == "3"

    missing_database = with_cause(
        aiospanner.ProgrammingError("no database"), gexc.NotFound("Database not found")
    )
    await fail_unit(sa_exc.DBAPIError("SELECT", None, missing_database))
    assert (await client.post("/counters/hits/incr")).status_code == 500
    await fail_unit(sa_exc.TimeoutError("QueuePool limit reached"))
    pool = await client.post("/counters/hits/incr")
    assert (pool.status_code, pool.headers["retry-after"]) == (503, "1")


def app_db(module: ModuleType) -> Any:
    """The Database the lifespan opened."""
    return module.app.state.spanner.database


@pytest.mark.integration
async def test_read_only_sessions_do_not_write(monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_app()
    database = await create_database()
    monkeypatch.setenv("DATABASE_URL", f"spanner+aiospanner:///{database}")
    try:
        async with module.app.router.lifespan_context(module.app):
            readers, sessions = module.app.state.spanner.readers, module.app.state.spanner.sessions
            async with readers() as reader:
                with pytest.raises(sa_exc.ProgrammingError, match="read-only"):
                    await reader.execute(
                        sa.insert(module.Counter)
                        .values(name="x", value=1)
                        .returning(module.Counter.name)
                    )
            # The pool is shared: a writer that gets the same connection can still write.
            async with sessions() as session:
                session.add(module.Counter(name="after", value=1))
                await session.commit()
    finally:
        await drop_database(database)


@pytest.mark.integration
@pytest.mark.parametrize("fail_at", ["create_all", "engine"])
async def test_lifespan_closes_the_database_when_startup_fails(
    fail_at: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_app()
    database = await create_database()
    monkeypatch.setenv("DATABASE_URL", f"spanner+aiospanner:///{database}")
    closed: list[bool] = []
    real_close = aiospanner.Database.close

    async def close(self: aiospanner.Database) -> None:
        closed.append(True)
        await real_close(self)

    monkeypatch.setattr(aiospanner.Database, "close", close)
    if fail_at == "engine":

        def broken(*args: Any, **kwargs: Any) -> None:
            raise sa_exc.ArgumentError("bad url")

        monkeypatch.setattr(aiospanner.fastapi.lifespan, "create_async_engine", broken)
    else:

        def broken_create_all(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("schema failed")

        monkeypatch.setattr(module.Base.metadata, "create_all", broken_create_all)
    try:
        with pytest.raises((sa_exc.ArgumentError, RuntimeError)):
            async with module.app.router.lifespan_context(module.app):
                pytest.fail("the app must not start")
        assert closed == [True]
    finally:
        await drop_database(database)


class Request:
    """The handler reads the method and the path of the request, for its log line."""

    method = "GET"

    class url:
        path = "/items"


async def call_handler(module: ModuleType, error: Exception) -> Any:
    app = FastAPI()
    aiospanner.fastapi.register_error_handlers(app, programming_error_status=400)
    return await app.exception_handlers[aiospanner.Error](Request(), error)


def wrapped(error: aiospanner.Error) -> sa_exc.DBAPIError:
    return sa_exc.DBAPIError("SELECT 1", None, error)


def with_cause(error: aiospanner.Error, cause: Exception) -> aiospanner.Error:
    """Attach the client exception the way ``raise ... from`` does."""
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (aiospanner.IntegrityError("spanner-secret-1"), 409),
        (aiospanner.DataError("spanner-secret-2"), 422),
        (aiospanner.OperationalError("spanner-secret-3"), 503),
        (aiospanner.TransactionAbortedError("spanner-secret-4"), 503),
        (
            with_cause(aiospanner.ProgrammingError("spanner-secret-5"), gexc.InvalidArgument("x")),
            400,
        ),
        # A rejected statement of the service itself is a 500, not a fault of the client.
        (
            with_cause(
                aiospanner.ProgrammingError("spanner-secret-6"), gexc.NotFound("Database not found")
            ),
            500,
        ),
        (with_cause(aiospanner.ProgrammingError("spanner-secret-11"), gexc.NotFound("Row 1")), 404),
        (
            with_cause(aiospanner.ProgrammingError("spanner-secret-7"), gexc.PermissionDenied("x")),
            500,
        ),
        (aiospanner.ProgrammingError("spanner-secret-8"), 400),
        (aiospanner.InternalError("spanner-secret-9"), 500),
        (aiospanner.NotSupportedError("spanner-secret-10"), 500),
    ],
)
@pytest.mark.parametrize("wrap", [False, True], ids=["raw", "sqlalchemy"])
async def test_error_handler_status(error: aiospanner.Error, status: int, wrap: bool) -> None:
    raised = wrapped(error) if wrap else error
    response = await call_handler(load_app(), raised)
    assert response.status_code == status
    # Spanner's message, which names tables and columns, is never sent.
    assert "spanner-secret" not in response.body.decode()
    assert ("retry-after" in response.headers) == (status == 503)


async def test_error_handler_retry_after_follows_the_abort_delay() -> None:
    module = load_app()
    slow = aiospanner.TransactionAbortedError("aborted", retry_delay=2.5)
    assert (await call_handler(module, slow)).headers["retry-after"] == "3"
    quick = aiospanner.TransactionAbortedError("aborted", retry_delay=0.2)
    assert (await call_handler(module, quick)).headers["retry-after"] == "1"
    assert (await call_handler(module, aiospanner.OperationalError("x"))).headers[
        "retry-after"
    ] == "1"


URL = "spanner+aiospanner:///projects/p/instances/i/databases/d"


def test_settings_from_env() -> None:
    settings = load_app().Settings
    default = settings.from_env({"DATABASE_URL": URL})
    assert (default.database_path, default.backend) == (
        "projects/p/instances/i/databases/d",
        "native",
    )
    assert (default.create_schema, default.page_size_max) == (True, 100)
    assert (default.batch_max_items, default.transaction_timeout) == (1000, 30.0)
    custom = settings.from_env(
        {
            "DATABASE_URL": f"{URL}?backend=threaded",
            "APP_CREATE_SCHEMA": "false",
            "APP_PAGE_SIZE_MAX": "10",
            "APP_BATCH_MAX_ITEMS": "20",
            "APP_TRANSACTION_TIMEOUT": "5",
        }
    )
    assert (custom.database_path, custom.backend) == (
        "projects/p/instances/i/databases/d",
        "threaded",
    )
    assert (custom.create_schema, custom.page_size_max) == (False, 10)
    assert (custom.batch_max_items, custom.transaction_timeout) == (20, 5.0)


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("DATABASE_URL", ""),
        ("DATABASE_URL", "not a url"),
        ("DATABASE_URL", "postgresql://u@h/db"),
        ("DATABASE_URL", "spanner+aiospanner://"),
        ("DATABASE_URL", f"{URL}?backend=async"),
        ("DATABASE_URL", f"{URL}?dialect=postgresql"),
        ("APP_CREATE_SCHEMA", "flase"),
        ("APP_PAGE_SIZE_MAX", "0"),
        ("APP_PAGE_SIZE_MAX", "many"),
        ("APP_BATCH_MAX_ITEMS", "20001"),
        ("APP_TRANSACTION_TIMEOUT", "0"),
        ("APP_TRANSACTION_TIMEOUT", "nan"),
        ("APP_TRANSACTION_TIMEOUT", "soon"),
    ],
)
def test_settings_reject_invalid_values_and_name_the_variable(variable: str, value: str) -> None:
    env = {"DATABASE_URL": URL, variable: value}
    with pytest.raises(ValueError, match=variable):
        load_app().Settings.from_env(env)


def test_settings_require_the_database_url() -> None:
    with pytest.raises(ValueError, match="DATABASE_URL"):
        load_app().Settings.from_env({})
