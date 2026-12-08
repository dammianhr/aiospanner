"""The first connection checks that the database speaks the URL's dialect."""

from types import SimpleNamespace

import pytest
from sqlalchemy import exc
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from aiospanner import Column, ResultSet

BASE = "spanner+aiospanner:///projects/p/instances/i/databases/d"


class Backend:
    """Answers the dialect query; ``reported`` is the database's real dialect."""

    def __init__(self, reported: str | None, dialect: str) -> None:
        self.reported = reported
        self.config = SimpleNamespace(dialect=dialect)
        self.queries: list[str] = []

    async def execute_query(self, sql, params=None, param_types=None, options=None):
        self.queries.append(sql)
        rows = [] if self.reported is None else [(self.reported,)]
        return ResultSet(columns=[Column("option_value", None)], rows=rows, row_count=len(rows))


async def connect(url: str, backend: Backend) -> None:
    engine = create_async_engine(url, connect_args={"backend": backend}, poolclass=NullPool)
    try:
        async with engine.connect():
            pass  # connecting runs the dialect's first-connection checks
    finally:
        await engine.dispose()


async def test_matching_googlesql_database_connects() -> None:
    backend = Backend("GOOGLE_STANDARD_SQL", "googlesql")
    await connect(BASE, backend)
    assert "information_schema.database_options" in backend.queries[0]


async def test_matching_postgresql_database_connects() -> None:
    await connect(f"{BASE}?dialect=postgresql", Backend("POSTGRESQL", "postgresql"))


async def test_googlesql_url_on_a_postgresql_database_is_refused() -> None:
    with pytest.raises(exc.ArgumentError, match=r"add \?dialect=postgresql"):
        await connect(BASE, Backend("POSTGRESQL", "googlesql"))


async def test_postgresql_url_on_a_googlesql_database_is_refused() -> None:
    with pytest.raises(exc.ArgumentError, match="remove dialect=postgresql"):
        await connect(f"{BASE}?dialect=postgresql", Backend("GOOGLE_STANDARD_SQL", "postgresql"))


@pytest.mark.parametrize("url", [BASE, f"{BASE}?dialect=postgresql"])
async def test_missing_option_row_skips_the_check(url: str) -> None:
    await connect(url, Backend(None, "postgresql" if "postgresql" in url else "googlesql"))
