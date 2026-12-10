"""aiospanner.fastapi without a database: the error mapping, the handlers and the dependencies."""

import logging
from typing import Any

import pytest
from google.api_core import exceptions as gexc
from sqlalchemy import exc as sa_exc

import aiospanner

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from fastapi import FastAPI  # noqa: E402

from aiospanner.fastapi import (  # noqa: E402
    Session,
    map_database_error,
    register_error_handlers,
    spanner_dependencies,
)


def with_cause(error: aiospanner.Error, cause: Exception) -> aiospanner.Error:
    error.__cause__ = cause
    return error


def wrapped(error: aiospanner.Error) -> sa_exc.DBAPIError:
    return sa_exc.DBAPIError("SELECT 1", None, error)


class Aborted(aiospanner.OperationalError):
    def __init__(self, delay: float | None) -> None:
        super().__init__("aborted")
        self.retry_delay = delay


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (aiospanner.IntegrityError("x"), 409),
        (aiospanner.DataError("x"), 422),
        (aiospanner.OperationalError("x"), 503),
        # Spanner reports a mistake in a statement and a rejected value the same way: 500.
        (aiospanner.ProgrammingError("x"), 500),
        (with_cause(aiospanner.ProgrammingError("x"), gexc.InvalidArgument("bad")), 500),
        (with_cause(aiospanner.ProgrammingError("x"), gexc.NotFound("Row 9 not found")), 404),
        (with_cause(aiospanner.ProgrammingError("x"), gexc.NotFound("Database not found: d")), 500),
        (with_cause(aiospanner.ProgrammingError("x"), gexc.NotFound("Instance not found: i")), 500),
        (with_cause(aiospanner.ProgrammingError("x"), gexc.PermissionDenied("no")), 500),
        (aiospanner.InterfaceError("x"), 500),
        (RuntimeError("x"), 500),
    ],
)
@pytest.mark.parametrize("wrap", [False, True])
def test_map_database_error_status(error: Exception, status: int, wrap: bool) -> None:
    raised = wrapped(error) if wrap and isinstance(error, aiospanner.Error) else error
    assert map_database_error(raised).status_code == status


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (aiospanner.ProgrammingError("x"), 400),
        (with_cause(aiospanner.ProgrammingError("x"), gexc.InvalidArgument("bad")), 400),
        # What is the service's fault, or a missing row, does not become a 400.
        (with_cause(aiospanner.ProgrammingError("x"), gexc.PermissionDenied("no")), 500),
        (with_cause(aiospanner.ProgrammingError("x"), gexc.NotFound("Row 9 not found")), 404),
    ],
)
def test_programming_errors_can_be_a_400_when_the_statements_are_fixed(
    error: Exception, status: int
) -> None:
    assert map_database_error(error, programming_error_status=400).status_code == status


def test_the_detail_never_carries_the_message_of_spanner() -> None:
    secret = "Table accounts, column ssn: duplicate key"
    for error in (
        aiospanner.IntegrityError(secret),
        aiospanner.DataError(secret),
        aiospanner.OperationalError(secret),
        aiospanner.ProgrammingError(secret),
        with_cause(aiospanner.ProgrammingError(secret), gexc.NotFound(secret)),
        RuntimeError(secret),
    ):
        assert "accounts" not in map_database_error(error).detail


def test_retry_after_follows_the_abort_delay() -> None:
    assert map_database_error(Aborted(2.2)).headers == {"Retry-After": "3"}
    assert map_database_error(Aborted(0.1)).headers == {"Retry-After": "1"}
    assert map_database_error(Aborted(None)).headers == {"Retry-After": "1"}


def test_log_levels_follow_who_can_fix_the_error() -> None:
    assert map_database_error(aiospanner.IntegrityError("x")).log_level is None
    assert map_database_error(aiospanner.DataError("x")).log_level is None
    assert map_database_error(aiospanner.OperationalError("x")).log_level == logging.WARNING
    refused = with_cause(aiospanner.OperationalError("x"), gexc.Unauthenticated("no"))
    assert map_database_error(refused).log_level == logging.ERROR
    assert map_database_error(aiospanner.ProgrammingError("x")).log_level == logging.ERROR
    assert (
        map_database_error(aiospanner.ProgrammingError("x"), programming_error_status=400).log_level
        == logging.WARNING
    )
    assert map_database_error(RuntimeError("x")).log_level == logging.ERROR


def make_app(error: Exception) -> FastAPI:
    app = FastAPI()
    register_error_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise error

    return app


async def call(app: FastAPI, *, raise_app_exceptions: bool = False) -> Any:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=raise_app_exceptions)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/boom")


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (aiospanner.IntegrityError("x"), 409),
        (wrapped(aiospanner.DataError("x")), 422),
        (sa_exc.TimeoutError("pool"), 503),
    ],
)
async def test_registered_handlers_answer_in_json(error: Exception, status: int) -> None:
    response = await call(make_app(error))
    assert response.status_code == status
    assert set(response.json()) == {"detail"}


async def test_pool_timeout_asks_the_client_to_retry() -> None:
    response = await call(make_app(sa_exc.TimeoutError("pool")))
    assert response.headers["retry-after"] == "1"


async def test_a_handler_for_a_narrower_class_wins() -> None:
    app = make_app(aiospanner.IntegrityError("x"))

    async def conflict(request: Any, error: Exception) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse({"detail": "mine"}, status_code=418)

    app.add_exception_handler(aiospanner.IntegrityError, conflict)
    assert (await call(app)).status_code == 418


async def test_unexpected_errors_are_logged_with_the_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="aiospanner.fastapi"):
        response = await call(make_app(aiospanner.ProgrammingError("secret-table")))
    assert response.status_code == 500
    assert [r.exc_info is not None for r in caplog.records] == [True]
    assert "secret-table" not in response.text


async def test_programming_error_status_reaches_the_handler() -> None:
    app = FastAPI()
    register_error_handlers(app, programming_error_status=400)

    @app.get("/boom")
    async def boom() -> None:
        raise aiospanner.ProgrammingError("rejected")

    assert (await call(app)).status_code == 400


async def test_the_pool_timeout_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="aiospanner.fastapi"):
        await call(make_app(sa_exc.TimeoutError("pool")))
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


@pytest.mark.parametrize(
    "error",
    [
        aiospanner.IntegrityError("poison-message"),
        aiospanner.DataError("poison-message"),
        aiospanner.OperationalError("poison-message"),
        aiospanner.ProgrammingError("poison-message"),
        with_cause(aiospanner.ProgrammingError("poison-message"), gexc.NotFound("poison-message")),
        wrapped(aiospanner.IntegrityError("poison-message")),
        sa_exc.TimeoutError("poison-message"),
    ],
)
async def test_no_response_carries_the_message_of_the_error(error: Exception) -> None:
    response = await call(make_app(error))
    assert "poison" not in response.text
    assert "poison" not in str(dict(response.headers))


async def test_a_route_without_open_resources_names_the_fix() -> None:
    app = FastAPI()

    @app.get("/boom")
    async def boom(session: Session) -> None:
        raise AssertionError("unreachable")

    with pytest.raises(RuntimeError, match=r"no Spanner resources.*spanner_lifespan"):
        await call(app, raise_app_exceptions=True)


def test_dependencies_are_built_per_state_name() -> None:
    first, second = spanner_dependencies("first"), spanner_dependencies("second")
    assert first.get_session is not second.get_session
