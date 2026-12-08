import uuid
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import String, func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner import DatabasePath
from aiospanner.testing.pytest_plugin import DatabaseFactory

pytestmark = pytest.mark.integration


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    country: Mapped[str | None] = mapped_column(String(2))


@pytest.fixture(params=["native", "threaded"])
async def engine(
    request: pytest.FixtureRequest, spanner_database_path: DatabasePath
) -> AsyncIterator[AsyncEngine]:
    url = f"spanner+aiospanner:///{spanner_database_path}?backend={request.param}"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


async def test_add_singer(engine: AsyncEngine) -> None:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        session.add(Singer(name="Nina Simone", country="US"))

    async with sessions() as session:
        names = (await session.scalars(select(Singer.name))).all()
    assert names == ["Nina Simone"]


async def test_starts_empty(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(Singer)) == 0


async def test_schema_from_ddl(
    spanner_database_factory: DatabaseFactory,
) -> None:
    path = await spanner_database_factory(
        ["CREATE TABLE albums (id INT64 NOT NULL, title STRING(200)) PRIMARY KEY (id)"]
    )
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO albums (id, title) VALUES (1, 'Pastel Blues')"))
            title = await conn.scalar(text("SELECT title FROM albums WHERE id = 1"))
        assert title == "Pastel Blues"
    finally:
        await engine.dispose()
