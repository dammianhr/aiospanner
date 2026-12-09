"""aiospanner.fastapi on the emulator: the lifespan, the dependencies and the shared client.

Each test runs on the native and the threaded backend, on a GoogleSQL and on a
PostgreSQL-dialect database.
"""

from collections.abc import AsyncIterator
from typing import Annotated, Any

import pytest
import sqlalchemy as sa
from fastapi import Depends, FastAPI
from sqlalchemy import exc as sa_exc
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import aiospanner
from aiospanner.fastapi import (
    Reader,
    Session,
    Spanner,
    SpannerResources,
    register_error_handlers,
    spanner_dependencies,
    spanner_lifespan,
    spanner_resources,
)
from aiospanner.testing.pytest_plugin import DatabaseFactory

httpx = pytest.importorskip("httpx")

pytestmark = pytest.mark.integration

COMBINATIONS = [
    (backend, dialect)
    for backend in ("native", "threaded")
    for dialect in ("googlesql", "postgresql")
]
IDS = [f"{backend}-{dialect}" for backend, dialect in COMBINATIONS]


@pytest.fixture(params=COMBINATIONS, ids=IDS)
async def target(
    request: pytest.FixtureRequest, spanner_database_factory: DatabaseFactory
) -> AsyncIterator[tuple[str, str, Any]]:
    backend, dialect = request.param
    path = await spanner_database_factory(dialect=dialect)
    try:
        yield backend, dialect, path
    finally:
        await spanner_database_factory.drop(path)


def client_for(app: FastAPI) -> Any:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def build_app(path: Any, backend: str, dialect: str, **options: Any) -> FastAPI:
    app = FastAPI(lifespan=spanner_lifespan(path, backend=backend, dialect=dialect, **options))
    register_error_handlers(app)

    @app.get("/health")
    async def health(session: Session) -> dict[str, int]:
        return {"select_1": (await session.execute(sa.select(1))).scalar_one()}

    @app.get("/data-api")
    async def data_api(db: Spanner) -> dict[str, int]:
        await db.ping()
        return {"one": 1}

    @app.get("/read-only")
    async def read_only(reader: Reader) -> dict[str, bool]:
        try:
            await reader.execute(sa.text("CREATE TABLE nope (id INT64) PRIMARY KEY (id)"))
        except sa_exc.DBAPIError:
            return {"refused": True}
        return {"refused": False}

    return app


async def test_the_engine_and_the_data_api_share_one_client(
    target: tuple[str, str, Any],
) -> None:
    backend, dialect, path = target
    app = build_app(path, backend, dialect)
    async with app.router.lifespan_context(app), client_for(app) as client:
        assert (await client.get("/health")).json() == {"select_1": 1}
        assert (await client.get("/data-api")).json() == {"one": 1}
        resources = app.state.spanner
        assert isinstance(resources, SpannerResources)
        assert resources.engine.sync_engine.dialect.name == "spanner"


async def test_the_database_is_closed_with_the_app(target: tuple[str, str, Any]) -> None:
    backend, dialect, path = target
    app = build_app(path, backend, dialect)
    async with app.router.lifespan_context(app):
        resources = app.state.spanner
    assert not hasattr(app.state, "spanner")
    with pytest.raises(aiospanner.Error):
        await resources.database.ping()


async def test_a_failed_startup_closes_the_database(
    target: tuple[str, str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, dialect, path = target
    closed: list[bool] = []
    real_close = aiospanner.Database.close

    async def close(self: aiospanner.Database) -> None:
        closed.append(True)
        await real_close(self)

    monkeypatch.setattr(aiospanner.Database, "close", close)
    app = FastAPI(
        lifespan=spanner_lifespan(
            path, backend=backend, dialect=dialect, engine_options={"nope": 1}
        )
    )
    with pytest.raises(TypeError):
        async with app.router.lifespan_context(app):
            pytest.fail("the app must not start")
    assert closed == [True]


async def test_a_reader_cannot_write(target: tuple[str, str, Any]) -> None:
    backend, dialect, path = target
    ddl = (
        "CREATE TABLE notes (id INT64 NOT NULL, body STRING(20)) PRIMARY KEY (id)"
        if dialect == "googlesql"
        else "CREATE TABLE notes (id bigint PRIMARY KEY, body varchar(20))"
    )
    app = FastAPI(
        lifespan=spanner_lifespan(
            path,
            backend=backend,
            dialect=dialect,
            engine_options={"pool_size": 1, "max_overflow": 0},
        )
    )

    async def write(session: AsyncSession, note_id: int) -> None:
        await session.execute(
            sa.text("INSERT INTO notes (id, body) VALUES (:id, 'x')"), {"id": note_id}
        )

    @app.get("/read-then-write")
    async def read_then_write(reader: Reader) -> dict[str, bool]:
        with pytest.raises(sa_exc.DBAPIError, match="read-only"):
            await write(reader, 1)
        return {"refused": True}

    @app.get("/write")
    async def write_route(session: Session) -> dict[str, bool]:
        await write(session, 2)
        await session.commit()
        return {"written": True}

    async with app.router.lifespan_context(app), client_for(app) as client:
        await app.state.spanner.database.update_ddl([ddl])
        assert (await client.get("/read-then-write")).json() == {"refused": True}
        # The pool has one connection: the writer gets the reader's, and still writes.
        assert (await client.get("/write")).json() == {"written": True}


async def test_the_engine_is_disposed_before_the_database_closes(
    target: tuple[str, str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, dialect, path = target
    order: list[str] = []
    real_close = aiospanner.Database.close
    real_dispose = AsyncEngine.dispose

    async def close(self: aiospanner.Database) -> None:
        order.append("close")
        await real_close(self)

    async def dispose(self: AsyncEngine, *args: Any, **kwargs: Any) -> None:
        order.append("dispose")
        await real_dispose(self, *args, **kwargs)

    monkeypatch.setattr(aiospanner.Database, "close", close)
    monkeypatch.setattr(AsyncEngine, "dispose", dispose)
    app = build_app(path, backend, dialect)
    async with app.router.lifespan_context(app):
        pass
    assert order == ["dispose", "close"]


async def test_the_database_closes_even_if_the_engine_cannot_be_disposed(
    target: tuple[str, str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    backend, dialect, path = target
    closed: list[bool] = []
    real_close = aiospanner.Database.close

    async def close(self: aiospanner.Database) -> None:
        closed.append(True)
        await real_close(self)

    async def dispose(self: AsyncEngine, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("dispose failed")

    monkeypatch.setattr(aiospanner.Database, "close", close)
    monkeypatch.setattr(AsyncEngine, "dispose", dispose)
    app = build_app(path, backend, dialect)
    with pytest.raises(RuntimeError, match="dispose failed"):
        async with app.router.lifespan_context(app):
            pass
    assert closed == [True]


async def test_a_state_name_cannot_be_used_twice(target: tuple[str, str, Any]) -> None:
    backend, dialect, path = target
    app = FastAPI()
    async with spanner_resources(app, path, backend=backend, dialect=dialect) as resources:
        with pytest.raises(ValueError, match="state_name"):
            async with spanner_resources(app, path, backend=backend, dialect=dialect):
                pytest.fail("the second resources must not open")
        assert app.state.spanner is resources
        assert (await resources.database.ping()) is None


async def test_the_dependencies_work_in_a_mounted_sub_app(target: tuple[str, str, Any]) -> None:
    backend, dialect, path = target
    parent = build_app(path, backend, dialect)
    sub = FastAPI()

    @sub.get("/health")
    async def health(session: Session) -> dict[str, int]:
        return {"select_1": (await session.execute(sa.select(1))).scalar_one()}

    parent.mount("/v1", sub)

    async with parent.router.lifespan_context(parent) as state:

        async def with_state(scope: Any, receive: Any, send: Any) -> None:
            # What Starlette does for each request: the lifespan state travels in the scope.
            scope["state"] = dict(state)
            await parent(scope, receive, send)

        transport = httpx.ASGITransport(app=with_state)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/v1/health")).json() == {"select_1": 1}


async def test_two_databases_in_one_app(
    target: tuple[str, str, Any], spanner_database_factory: DatabaseFactory
) -> None:
    backend, dialect, path = target
    other = await spanner_database_factory(dialect=dialect)
    try:
        app = FastAPI()
        first, second = spanner_dependencies("first"), spanner_dependencies("second")

        @app.get("/paths")
        async def paths(
            a: Annotated[AsyncSession, Depends(first.get_session)],
            b: Annotated[AsyncSession, Depends(second.get_session)],
            db_a: Annotated[aiospanner.Database, Depends(first.get_database)],
            db_b: Annotated[aiospanner.Database, Depends(second.get_database)],
        ) -> dict[str, bool]:
            return {"different": str(db_a.path) != str(db_b.path), "sessions": a is not b}

        async with (
            spanner_resources(app, path, backend=backend, dialect=dialect, state_name="first"),
            spanner_resources(app, other, backend=backend, dialect=dialect, state_name="second"),
            client_for(app) as client,
        ):
            assert (await client.get("/paths")).json() == {"different": True, "sessions": True}
    finally:
        await spanner_database_factory.drop(other)


async def test_engine_and_session_options_are_applied(target: tuple[str, str, Any]) -> None:
    backend, dialect, path = target
    app = FastAPI()
    async with spanner_resources(
        app,
        path,
        backend=backend,
        dialect=dialect,
        engine_options={"pool_size": 2},
        session_options={"expire_on_commit": True},
    ) as resources:
        assert resources.engine.sync_engine.pool.size() == 2  # type: ignore[attr-defined]
        async with resources.sessions() as session:
            assert session.sync_session.expire_on_commit is True
            assert (await session.execute(sa.select(1))).scalar_one() == 1


async def test_connect_args_are_refused_with_the_alternative() -> None:
    app = FastAPI()
    with pytest.raises(TypeError, match="database_options"):
        async with spanner_resources(
            app, "projects/p/instances/i/databases/d", engine_options={"connect_args": {}}
        ):
            pytest.fail("the resources must not open")


async def test_a_missing_table_is_a_server_error_unless_the_statements_are_fixed(
    target: tuple[str, str, Any],
) -> None:
    backend, dialect, path = target
    for status, options in ((500, {}), (400, {"programming_error_status": 400})):
        app = FastAPI(lifespan=spanner_lifespan(path, backend=backend, dialect=dialect))
        register_error_handlers(app, **options)

        @app.get("/missing-table")
        async def missing_table(session: Session) -> None:
            await session.execute(sa.text("SELECT * FROM no_such_table"))

        @app.get("/health")
        async def health(session: Session) -> dict[str, int]:
            return {"select_1": (await session.execute(sa.select(1))).scalar_one()}

        async with app.router.lifespan_context(app), client_for(app) as client:
            assert (await client.get("/missing-table")).status_code == status
            assert (await client.get("/health")).status_code == 200


async def test_updating_a_missing_row_is_a_404(target: tuple[str, str, Any]) -> None:
    backend, dialect, path = target
    ddl = (
        "CREATE TABLE things (id INT64 NOT NULL, v STRING(10)) PRIMARY KEY (id)"
        if dialect == "googlesql"
        else "CREATE TABLE things (id bigint PRIMARY KEY, v varchar(10))"
    )
    app = build_app(path, backend, dialect)

    @app.put("/things/{thing_id}")
    async def put_thing(thing_id: int, db: Spanner) -> dict[str, bool]:
        await db.update("things", ["id", "v"], [(thing_id, "x")])
        return {"updated": True}

    async with app.router.lifespan_context(app), client_for(app) as client:
        await app.state.spanner.database.update_ddl([ddl])
        response = await client.put("/things/99")
        assert (response.status_code, response.json()) == (
            404,
            {"detail": "the row does not exist"},
        )
