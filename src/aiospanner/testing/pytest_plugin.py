"""pytest plugin with Spanner emulator fixtures.

Enable it in ``conftest.py``::

    pytest_plugins = ["aiospanner.testing.pytest_plugin"]

It needs ``pytest-asyncio`` (install the ``testing`` extra). Tests marked
``integration`` are skipped when ``SPANNER_EMULATOR_HOST`` is unset, and tests
marked ``cloud`` are skipped unless pytest runs with ``--run-cloud``.

Fixtures:
    spanner_database_factory: session-scoped :class:`DatabaseFactory`.
        ``await factory(ddl=(), dialect="googlesql")`` creates a GoogleSQL or
        PostgreSQL database on the emulator and ``await factory.drop(path)``
        drops it at once. Databases not dropped that way are dropped at the
        end of the session.
    spanner_database_path: a fresh, empty emulator database for one test,
        dropped when the test ends.
    spanner_pg_database_path: the same, with the PostgreSQL dialect.

The emulator allows 100 databases per instance. A fixture that creates a
database for every test should call ``factory.drop(path)`` in its teardown,
or a long suite runs out of databases before the session ends.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Sequence

import pytest
import pytest_asyncio

from aiospanner.config import DatabasePath, DialectKind
from aiospanner.testing.emulator import create_database, drop_database, emulator_host

__all__ = ["DatabaseFactory"]


class DatabaseFactory:
    """Creates emulator databases and remembers them until they are dropped.

    The ``spanner_database_factory`` fixture yields one per session.
    """

    def __init__(self) -> None:
        self._created: list[DatabasePath] = []

    async def __call__(
        self, ddl: Sequence[str] = (), dialect: DialectKind = "googlesql"
    ) -> DatabasePath:
        """Create a database on the emulator.

        Args:
            ddl: Schema statements, applied at creation (GoogleSQL) or right
                after it (PostgreSQL).
            dialect: ``"googlesql"`` (default) or ``"postgresql"``.

        Returns:
            The path of the new database.
        """
        path = await create_database(ddl, dialect=dialect)
        self._created.append(path)
        return path

    async def drop(self, path: DatabasePath) -> None:
        """Drop a database this factory created, freeing its emulator slot now.

        A failed drop is not raised, so a teardown cannot hide a test result;
        the database is then dropped again at the end of the session.

        Args:
            path: A path this factory returned.
        """
        with contextlib.suppress(Exception):
            await drop_database(path)
            self._created.remove(path)

    async def drop_all(self) -> None:
        """Drop every database not dropped yet, ignoring failures."""
        while self._created:
            path = self._created.pop()
            with contextlib.suppress(Exception):  # cleanup must not hide test results
                await drop_database(path)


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
    """Create emulator databases on demand and drop the rest when the session ends."""
    if emulator_host() is None:
        pytest.skip("SPANNER_EMULATOR_HOST is not set")
    factory = DatabaseFactory()
    yield factory
    await factory.drop_all()


@pytest_asyncio.fixture(loop_scope="session")
async def spanner_database_path(
    spanner_database_factory: DatabaseFactory,
) -> AsyncIterator[DatabasePath]:
    """A fresh, empty emulator database for one test, dropped when the test ends."""
    path = await spanner_database_factory()
    yield path
    await spanner_database_factory.drop(path)


@pytest_asyncio.fixture(loop_scope="session")
async def spanner_pg_database_path(
    spanner_database_factory: DatabaseFactory,
) -> AsyncIterator[DatabasePath]:
    """A fresh, empty PostgreSQL-dialect emulator database for one test, dropped when it ends."""
    path = await spanner_database_factory(dialect="postgresql")
    yield path
    await spanner_database_factory.drop(path)
