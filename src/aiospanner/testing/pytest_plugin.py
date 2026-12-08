"""pytest plugin with Spanner emulator fixtures.

Enable it in ``conftest.py``::

    pytest_plugins = ["aiospanner.testing.pytest_plugin"]

It needs ``pytest-asyncio`` (install the ``testing`` extra). Tests marked
``integration`` are skipped when ``SPANNER_EMULATOR_HOST`` is unset, and tests
marked ``cloud`` are skipped unless pytest runs with ``--run-cloud``.

Fixtures:
    spanner_database_factory: session-scoped async callable
        ``create(ddl=(), dialect="googlesql") -> DatabasePath`` that creates
        databases on the emulator, GoogleSQL or PostgreSQL, and drops them at
        the end of the session.
    spanner_database_path: a fresh, empty emulator database for one test.
    spanner_pg_database_path: a fresh, empty PostgreSQL-dialect database for
        one test.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

import pytest
import pytest_asyncio

from aiospanner.config import DatabasePath, DialectKind
from aiospanner.testing.emulator import create_database, drop_database, emulator_host

DatabaseFactory = Callable[..., Awaitable[DatabasePath]]


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register ``--run-cloud``."""
    parser.addoption(
        "--run-cloud",
        action="store_true",
        default=False,
        help="run tests marked 'cloud' against a real Spanner instance",
    )


def pytest_configure(config: pytest.Config) -> None:
    """Register the ``integration`` and ``cloud`` markers."""
    config.addinivalue_line("markers", "integration: needs the Spanner emulator")
    config.addinivalue_line("markers", "cloud: needs a real Spanner instance (--run-cloud)")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip emulator tests without an emulator and cloud tests without ``--run-cloud``."""
    no_emulator = pytest.mark.skip(reason="SPANNER_EMULATOR_HOST is not set")
    no_cloud = pytest.mark.skip(reason="needs --run-cloud and a real Spanner instance")
    has_emulator = emulator_host() is not None
    run_cloud = bool(config.getoption("--run-cloud"))
    for item in items:
        if "integration" in item.keywords and not has_emulator:
            item.add_marker(no_emulator)
        if "cloud" in item.keywords and not run_cloud:
            item.add_marker(no_cloud)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def spanner_database_factory() -> AsyncIterator[DatabaseFactory]:
    """Create emulator databases on demand and drop them when the session ends."""
    if emulator_host() is None:
        pytest.skip("SPANNER_EMULATOR_HOST is not set")
    created: list[DatabasePath] = []

    async def create(ddl: Sequence[str] = (), dialect: DialectKind = "googlesql") -> DatabasePath:
        path = await create_database(ddl, dialect=dialect)
        created.append(path)
        return path

    yield create
    for path in created:
        with contextlib.suppress(Exception):  # cleanup must not hide test results
            await drop_database(path)


@pytest_asyncio.fixture(loop_scope="session")
async def spanner_database_path(
    spanner_database_factory: DatabaseFactory,
) -> AsyncIterator[DatabasePath]:
    """A fresh, empty emulator database for one test, dropped when the test ends.

    The emulator allows 100 databases per instance, so a suite that creates one
    per test releases each as it goes.
    """
    path = await spanner_database_factory()
    yield path
    with contextlib.suppress(Exception):  # cleanup must not hide test results
        await drop_database(path)


@pytest_asyncio.fixture(loop_scope="session")
async def spanner_pg_database_path(
    spanner_database_factory: DatabaseFactory,
) -> AsyncIterator[DatabasePath]:
    """A fresh, empty PostgreSQL-dialect emulator database for one test, dropped when it ends."""
    path = await spanner_database_factory(dialect="postgresql")
    yield path
    with contextlib.suppress(Exception):  # cleanup must not hide test results
        await drop_database(path)
