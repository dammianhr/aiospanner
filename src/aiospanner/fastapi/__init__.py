"""FastAPI support for aiospanner: a lifespan, dependencies and error handlers.

Install the extra (``pip install "aiospanner[fastapi]"``)::

    from fastapi import FastAPI
    from sqlalchemy import select
    from aiospanner.fastapi import Session, register_error_handlers, spanner_lifespan

    app = FastAPI(lifespan=spanner_lifespan("projects/<p>/instances/<i>/databases/<d>"))
    register_error_handlers(app)

    @app.get("/health")
    async def health(session: Session) -> dict[str, int]:
        return {"select_1": (await session.execute(select(1))).scalar_one()}

The package opens one ``Database`` and one ``AsyncEngine`` over a shared Spanner client,
gives each request a session, and maps database errors to HTTP status codes. It reads no
environment variables, owns no routes and creates no tables: ``examples/fastapi`` shows
the rest of an app.
"""

from __future__ import annotations

try:
    import fastapi  # noqa: F401
except ImportError as error:  # pragma: no cover - exercised only without the extra
    raise ImportError(
        'aiospanner.fastapi needs FastAPI: pip install "aiospanner[fastapi]"'
    ) from error

from aiospanner.fastapi.dependencies import (
    Reader,
    Resources,
    Session,
    Spanner,
    SpannerDependencies,
    get_database,
    get_reader,
    get_resources,
    get_session,
    spanner_dependencies,
)
from aiospanner.fastapi.errors import (
    DatabaseHttpError,
    database_error_handler,
    map_database_error,
    pool_timeout_handler,
    register_error_handlers,
)
from aiospanner.fastapi.lifespan import (
    DEFAULT_STATE_NAME,
    SpannerResources,
    spanner_lifespan,
    spanner_resources,
)

__all__ = [
    "DEFAULT_STATE_NAME",
    "DatabaseHttpError",
    "Reader",
    "Resources",
    "Session",
    "Spanner",
    "SpannerDependencies",
    "SpannerResources",
    "database_error_handler",
    "get_database",
    "get_reader",
    "get_resources",
    "get_session",
    "map_database_error",
    "pool_timeout_handler",
    "register_error_handlers",
    "spanner_dependencies",
    "spanner_lifespan",
    "spanner_resources",
]
