"""FastAPI dependencies for the resources that :mod:`aiospanner.fastapi.lifespan` opens."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from aiospanner import Database
from aiospanner.fastapi.lifespan import DEFAULT_STATE_NAME, SpannerResources

__all__ = [
    "Reader",
    "Resources",
    "Session",
    "Spanner",
    "SpannerDependencies",
    "get_database",
    "get_reader",
    "get_resources",
    "get_session",
    "spanner_dependencies",
]


@dataclass(frozen=True, slots=True)
class SpannerDependencies:
    """The dependency functions for one ``state_name``.

    Attributes:
        get_resources: Return the :class:`SpannerResources`.
        get_session: Yield a read-write ``AsyncSession`` and close it after the request.
        get_reader: Yield a read-only ``AsyncSession``.
        get_database: Return the ``Database`` of the data API.
    """

    get_resources: Callable[[Request], Awaitable[SpannerResources]]
    get_session: Callable[[Request], AsyncIterator[AsyncSession]]
    get_reader: Callable[[Request], AsyncIterator[AsyncSession]]
    get_database: Callable[[Request], Awaitable[Database]]


def spanner_dependencies(state_name: str = DEFAULT_STATE_NAME) -> SpannerDependencies:
    """Build the dependencies for the resources stored under ``state_name``.

    Call it once per database of an app that has more than one, and annotate routes with
    ``Annotated[AsyncSession, Depends(deps.get_session)]``.

    Args:
        state_name: The ``state_name`` given to :func:`~aiospanner.fastapi.spanner_resources`.

    Returns:
        The dependency functions.
    """

    def lookup(request: Request) -> SpannerResources:
        # Lifespan state first: it reaches the routes of a mounted sub-app, whose own
        # ``app.state`` is empty.
        state = request.scope.get("state") or {}
        resources = state.get(state_name, getattr(request.app.state, state_name, None))
        if not isinstance(resources, SpannerResources):
            raise RuntimeError(
                f"no Spanner resources under {state_name!r}: open them in the app's lifespan "
                "with spanner_lifespan(...) or spanner_resources(...)"
            )
        return resources

    async def get_resources(request: Request) -> SpannerResources:
        """Return the resources that the lifespan opened.

        Args:
            request: The request, which FastAPI supplies.

        Returns:
            The :class:`SpannerResources` stored under ``state_name``.

        Raises:
            RuntimeError: If the lifespan did not open them.
        """
        return lookup(request)

    async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
        """Yield a read-write ``AsyncSession`` and close it when the request ends.

        Args:
            request: The request, which FastAPI supplies.

        Yields:
            The session.

        Raises:
            RuntimeError: If the lifespan did not open the resources.
        """
        async with lookup(request).sessions() as session:
            yield session

    async def get_reader(request: Request) -> AsyncIterator[AsyncSession]:
        """Yield a read-only ``AsyncSession`` and close it when the request ends.

        Args:
            request: The request, which FastAPI supplies.

        Yields:
            The session.

        Raises:
            RuntimeError: If the lifespan did not open the resources.
        """
        async with lookup(request).readers() as session:
            yield session

    async def get_database(request: Request) -> Database:
        """Return the ``Database`` of the data API.

        Args:
            request: The request, which FastAPI supplies.

        Returns:
            The database.

        Raises:
            RuntimeError: If the lifespan did not open the resources.
        """
        return lookup(request).database

    return SpannerDependencies(get_resources, get_session, get_reader, get_database)


_default = spanner_dependencies()
get_resources = _default.get_resources
get_session = _default.get_session
get_reader = _default.get_reader
get_database = _default.get_database

Session = Annotated[AsyncSession, Depends(get_session)]
"""A read-write session for the request."""
Reader = Annotated[AsyncSession, Depends(get_reader)]
"""A read-only session for the request."""
Spanner = Annotated[Database, Depends(get_database)]
"""The ``Database`` of the data API."""
Resources = Annotated[SpannerResources, Depends(get_resources)]
"""Everything the lifespan opened, for code that needs the session factories."""
