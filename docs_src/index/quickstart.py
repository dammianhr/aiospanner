import asyncio
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.testing import create_database, drop_database


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str]


async def main() -> None:
    path = await create_database()  # a throwaway database on the emulator
    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with sessions() as session, session.begin():
            session.add(Singer(name="Ada"))

        async with sessions() as session:
            print((await session.scalars(select(Singer.name))).all())
    finally:
        await engine.dispose()
        await drop_database(path)


if __name__ == "__main__":
    asyncio.run(main())
