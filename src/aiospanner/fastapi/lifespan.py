"""Open a ``Database`` and an ``AsyncEngine`` over one Spanner client, for an app's lifetime."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from aiospanner import Database, DatabasePath

__all__ = ["DEFAULT_STATE_NAME", "SpannerResources", "spanner_lifespan", "spanner_resources"]

DEFAULT_STATE_NAME = "spanner"
"""Attribute of ``app.state`` that holds the :class:`SpannerResources` by default."""


@dataclass(frozen=True, slots=True)
class SpannerResources:
    """What :func:`spanner_resources` opens, for the dependencies and for your own code.

    Attributes:
        database: The data API, over the same Spanner client as ``engine``.
        engine: The SQLAlchemy engine.
        sessions: A factory of read-write sessions.
        readers: A factory of read-only sessions. Reads take no locks.
    """

    database: Database
    engine: AsyncEngine
    sessions: async_sessionmaker[AsyncSession]
    readers: async_sessionmaker[AsyncSession]


def _engine_url(path: DatabasePath | str, dialect: str) -> str:
    url = f"spanner+aiospanner:///{path}"
    return url + "?dialect=postgresql" if dialect == "postgresql" else url


@asynccontextmanager
async def spanner_resources(
    app: FastAPI,
    path: DatabasePath | str,
    *,
    backend: str = "native",
    dialect: str = "googlesql",
    state_name: str = DEFAULT_STATE_NAME,
    database_options: Mapping[str, Any] | None = None,
    engine_options: Mapping[str, Any] | None = None,
    session_options: Mapping[str, Any] | None = None,
) -> AsyncIterator[SpannerResources]:
    """Open the database and the engine, and store them on ``app.state`` while the block runs.

    The data API and the engine share one Spanner client: the engine receives the backend
    of the ``Database`` instead of opening a second channel. On exit the engine is
    disposed first and the database closed after it, whatever fails.

    Use it inside your own lifespan when the app opens other resources too;
    :func:`spanner_lifespan` is the shortcut for an app that opens only this one.

    Args:
        app: The app whose ``state`` receives the resources.
        path: ``projects/<p>/instances/<i>/databases/<d>``.
        backend: ``"native"`` (default) or ``"threaded"``.
        dialect: ``"googlesql"`` (default) or ``"postgresql"``.
        state_name: The ``app.state`` attribute that holds the resources. Give each of two
            databases its own name, and the same name to :func:`spanner_dependencies`.
        database_options: More options for ``Database.from_path``, such as ``credentials``.
        engine_options: More keyword arguments for ``create_async_engine``, such as
            ``pool_size``. Not ``connect_args``: the engine receives the backend of the
            ``Database``, so give Spanner options as ``database_options``.
        session_options: Keyword arguments for ``async_sessionmaker``. ``expire_on_commit``
            is ``False`` unless you set it: a route returns objects after the commit.

    Yields:
        The resources, also available as ``getattr(app.state, state_name)``.

    Raises:
        aiospanner.errors.ConfigurationError: If the path or an option is invalid.
        TypeError: If ``engine_options`` has ``connect_args``.
        ValueError: If ``app.state`` already has an attribute called ``state_name``.
    """
    if hasattr(app.state, state_name):
        raise ValueError(
            f"app.state.{state_name} is already set: give each database its own state_name"
        )
    engine_kwargs = dict(engine_options or {})
    if "connect_args" in engine_kwargs:
        raise TypeError(
            "engine_options cannot carry connect_args: the engine receives the backend of the "
            "Database, so pass Spanner options as database_options"
        )
    async with AsyncExitStack() as stack:
        # Registered first, so it runs last: requests that still drain during shutdown find the
        # resources until the engine is disposed.
        stack.callback(
            lambda: delattr(app.state, state_name) if hasattr(app.state, state_name) else None
        )
        database = Database.from_path(
            path, backend=backend, dialect=dialect, **dict(database_options or {})
        )
        await stack.enter_async_context(database)
        engine = create_async_engine(
            _engine_url(path, dialect), connect_args={"backend": database.backend}, **engine_kwargs
        )
        stack.push_async_callback(engine.dispose)  # runs before the database closes
        sessions_kwargs = {"expire_on_commit": False, **dict(session_options or {})}
        resources = SpannerResources(
            database=database,
            engine=engine,
            sessions=async_sessionmaker(engine, **sessions_kwargs),
            # A copy of the engine that shares its pool and client.
            readers=async_sessionmaker(engine.execution_options(read_only=True), **sessions_kwargs),
        )
        setattr(app.state, state_name, resources)
        yield resources


def spanner_lifespan(
    path: DatabasePath | str,
    *,
    backend: str = "native",
    dialect: str = "googlesql",
    state_name: str = DEFAULT_STATE_NAME,
    database_options: Mapping[str, Any] | None = None,
    engine_options: Mapping[str, Any] | None = None,
    session_options: Mapping[str, Any] | None = None,
) -> Callable[[FastAPI], AbstractAsyncContextManager[dict[str, SpannerResources]]]:
    """Return a lifespan for ``FastAPI(lifespan=...)`` that opens one database.

    The lifespan yields ``{state_name: resources}``, the lifespan state that Starlette
    passes to mounted sub-apps, so the dependencies also work inside a ``Mount``.

    Args:
        path: ``projects/<p>/instances/<i>/databases/<d>``.
        backend: ``"native"`` (default) or ``"threaded"``.
        dialect: ``"googlesql"`` (default) or ``"postgresql"``.
        state_name: The name the resources are stored under.
        database_options: See :func:`spanner_resources`.
        engine_options: See :func:`spanner_resources`.
        session_options: See :func:`spanner_resources`.

    Returns:
        A lifespan function.

    Example:
        ``app = FastAPI(lifespan=spanner_lifespan("projects/p/instances/i/databases/d"))``
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[dict[str, SpannerResources]]:
        async with spanner_resources(
            app,
            path,
            backend=backend,
            dialect=dialect,
            state_name=state_name,
            database_options=database_options,
            engine_options=engine_options,
            session_options=session_options,
        ) as resources:
            yield {state_name: resources}

    return lifespan
