import uuid

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from aiospanner.sqlalchemy import run_transaction

pytest.importorskip("sqlmodel")

from sqlmodel import Field, SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

pytestmark = pytest.mark.integration


class Hero(SQLModel, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    name: str = Field(index=True)
    power: int | None = None


async def test_sqlmodel_models_work_on_the_dialect(spanner_database_path) -> None:
    engine = create_async_engine(f"spanner+aiospanner:///{spanner_database_path}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

        async with AsyncSession(engine) as session:
            session.add_all([Hero(name="Ada", power=3), Hero(name="Grace")])
            await session.commit()

        async def boost(session: AsyncSession) -> None:
            hero = (await session.exec(select(Hero).where(Hero.name == "Grace"))).one()
            hero.power = 5

        sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        await run_transaction(sessions, boost)

        async with AsyncSession(engine.execution_options(read_only=True)) as session:
            heroes = (await session.exec(select(Hero).order_by(Hero.name))).all()

        assert [(hero.name, hero.power) for hero in heroes] == [("Ada", 3), ("Grace", 5)]
        assert all(isinstance(hero.id, uuid.UUID) for hero in heroes)
    finally:
        await engine.dispose()
