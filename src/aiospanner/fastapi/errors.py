"""Map aiospanner and SQLAlchemy database errors to HTTP responses.

The mapping never puts Spanner's message in a response: it names tables and columns.
:func:`map_database_error` is the pure part, usable in any framework; the handlers
log what a client must not see and answer with :class:`fastapi.responses.JSONResponse`.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from google.api_core import exceptions as google_exc
from sqlalchemy import exc as sa_exc

import aiospanner

__all__ = [
    "DatabaseHttpError",
    "database_error_handler",
    "map_database_error",
    "pool_timeout_handler",
    "register_error_handlers",
]

logger = logging.getLogger("aiospanner.fastapi")


@dataclass(frozen=True, slots=True)
class DatabaseHttpError:
    """The HTTP response for a database error.

    Attributes:
        status_code: The status code.
        detail: A message that is safe to send to a client.
        headers: Headers of the response, such as ``Retry-After``.
        log_level: The level to log the error at, or ``None`` for an error that is the
            client's to fix and needs no log line.
    """

    status_code: int
    detail: str
    headers: dict[str, str] = field(default_factory=dict)
    log_level: int | None = None


_SERVICE_NOT_FOUND = ("database not found", "instance not found", "session not found")


def _is_service_fault(error: BaseException) -> bool:
    """Whether the client exception behind a ``ProgrammingError`` blames the service.

    A missing database, instance or session and a denied permission are the deployment's
    fault, not the request's. A ``NotFound`` for anything else is a row that a mutation
    named and that does not exist.
    """
    cause = error.__cause__
    if isinstance(cause, google_exc.PermissionDenied):
        return True
    return isinstance(cause, google_exc.NotFound) and any(
        marker in str(cause).lower() for marker in _SERVICE_NOT_FOUND
    )


def _is_missing_row(error: BaseException) -> bool:
    return isinstance(error.__cause__, google_exc.NotFound) and not _is_service_fault(error)


def _retry_after(error: aiospanner.Error) -> str:
    delay = getattr(error, "retry_delay", None)
    return str(max(1, math.ceil(delay))) if delay else "1"


def map_database_error(
    error: BaseException, *, programming_error_status: Literal[400, 500] = 500
) -> DatabaseHttpError:
    """Choose the HTTP response for a database error.

    SQLAlchemy wraps the aiospanner error of a session in a ``DBAPIError``; the data API
    raises it as is. Both give the same response.

    Args:
        error: A ``sqlalchemy.exc.DBAPIError``, an ``aiospanner.Error`` or any other
            exception.
        programming_error_status: The status of a ``ProgrammingError``: 500 (default) or
            400. Spanner reports a mistake in a statement, a missing table or column and a
            rejected value the same way, so the library cannot tell them apart. Choose 400
            when your statements are fixed and only the values come from the client.

    Returns:
        409 for an ``IntegrityError``, 422 for a ``DataError``, 404 for a mutation of a row
        that does not exist, 503 with ``Retry-After`` for an ``OperationalError`` (including
        aborts that outlast ``run_transaction``), ``programming_error_status`` for a
        ``ProgrammingError``, and 500 for anything else, including a missing database and
        a denied permission.
    """
    cause = error.orig if isinstance(error, sa_exc.DBAPIError) else error
    if isinstance(cause, aiospanner.IntegrityError):
        return DatabaseHttpError(409, "the request conflicts with the data or its constraints")
    if isinstance(cause, aiospanner.DataError):
        return DatabaseHttpError(422, "a value is out of range for its column")
    if isinstance(cause, aiospanner.OperationalError):
        # Credentials that Spanner refuses are permanent: say so in the log, since the client
        # can only be told to retry.
        level = (
            logging.ERROR
            if isinstance(cause.__cause__, google_exc.Unauthenticated)
            else logging.WARNING
        )
        return DatabaseHttpError(
            503,
            "the database is busy or unavailable, retry later",
            {"Retry-After": _retry_after(cause)},
            log_level=level,
        )
    if isinstance(cause, aiospanner.ProgrammingError):
        if _is_missing_row(cause):
            return DatabaseHttpError(404, "the row does not exist")
        if not _is_service_fault(cause) and programming_error_status == 400:
            return DatabaseHttpError(
                400, "the database rejected a value in the request", log_level=logging.WARNING
            )
    return DatabaseHttpError(500, "internal error", log_level=logging.ERROR)


def _make_handler(
    programming_error_status: Literal[400, 500],
) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
    async def handler(request: Request, error: Exception) -> JSONResponse:
        response = map_database_error(error, programming_error_status=programming_error_status)
        if response.log_level is not None:
            cause = error.orig if isinstance(error, sa_exc.DBAPIError) else error
            logger.log(
                response.log_level,
                "database error on %s %s",
                request.method,
                request.url.path,
                exc_info=cause,
            )
        return JSONResponse(
            {"detail": response.detail},
            status_code=response.status_code,
            headers=response.headers,
        )

    return handler


database_error_handler = _make_handler(500)
"""Answer a database error with the response of :func:`map_database_error`.

Args:
    request: The request that failed.
    error: The ``DBAPIError`` or ``aiospanner.Error`` that its route raised.

Returns:
    The JSON response, with ``{"detail": ...}`` as its body.
"""


async def pool_timeout_handler(request: Request, error: Exception) -> JSONResponse:
    """Answer 503 when no connection came free in time: the app is overloaded.

    Args:
        request: The request that failed.
        error: The ``sqlalchemy.exc.TimeoutError`` of the pool.

    Returns:
        A 503 response with ``Retry-After: 1``.
    """
    logger.warning("no connection came free in time on %s %s", request.method, request.url.path)
    return JSONResponse(
        {"detail": "the service is busy, retry later"},
        status_code=503,
        headers={"Retry-After": "1"},
    )


def register_error_handlers(
    app: FastAPI, *, programming_error_status: Literal[400, 500] = 500
) -> None:
    """Register the handlers for database errors on an app.

    Handlers for ``sqlalchemy.exc.DBAPIError``, ``aiospanner.Error`` and the pool's
    ``sqlalchemy.exc.TimeoutError``. Register your own handler for a narrower class
    afterwards to change one response: FastAPI picks the most specific class.

    Args:
        app: The FastAPI app.
        programming_error_status: The status of a ``ProgrammingError``: 500 (default) or
            400; see :func:`map_database_error`.
    """
    handler = (
        database_error_handler
        if programming_error_status == 500
        else _make_handler(programming_error_status)
    )
    app.add_exception_handler(sa_exc.TimeoutError, pool_timeout_handler)
    app.add_exception_handler(sa_exc.DBAPIError, handler)
    app.add_exception_handler(aiospanner.Error, handler)
