import asyncio
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import Vector, cosine_distance
from aiospanner.testing import create_database, drop_database


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str]
    style: Mapped[list[float]] = mapped_column(Vector(3))


async def main() -> None:
    path = await create_database()  # a throwaway database on the emulator
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with sessions() as session, session.begin():
            session.add_all(
                [
                    Singer(name="Ada", style=[0.9, 0.1, 0.0]),
                    Singer(name="Grace", style=[0.1, 0.9, 0.0]),
                    Singer(name="Joan", style=[0.8, 0.2, 0.1]),
                ]
            )

        query = [1.0, 0.0, 0.0]
        distance = cosine_distance(Singer.style, query).label("distance")
        nearest = select(Singer.name, distance).order_by(distance).limit(2)
        async with sessions() as session:
            for name, value in await session.execute(nearest):
                print(f"{name}: {value:.3f}")
    finally:
        await engine.dispose()
        await drop_database(path)


if __name__ == "__main__":
    asyncio.run(main())
