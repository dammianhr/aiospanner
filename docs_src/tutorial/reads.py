import asyncio
import datetime as dt
import os
import uuid

from sqlalchemy import String, delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import TIMESTAMP


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    country: Mapped[str | None] = mapped_column(String(2))


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    reads = engine.execution_options(read_only=True)
    read_sessions = async_sessionmaker(reads, expire_on_commit=False)
    single_reads = engine.execution_options(isolation_level="AUTOCOMMIT")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with sessions() as session, session.begin():
            await session.execute(delete(Singer))
            session.add_all(
                [
                    Singer(name="Nina Simone", country="US"),
                    Singer(name="Ella Fitzgerald", country="US"),
                    Singer(name="Miriam Makeba", country="ZA"),
                ]
            )

        # A read-only transaction: no locks, one snapshot for every query.
        async with read_sessions() as session:
            count = await session.scalar(select(func.count()).select_from(Singer))
            names = (await session.scalars(select(Singer.name).order_by(Singer.name))).all()
            print(f"{count} singers:", names)

        # Remember the current time on the Spanner clock, then write after it.
        async with single_reads.connect() as conn:
            before = await conn.scalar(select(func.current_timestamp(type_=TIMESTAMP())))
        async with sessions() as session, session.begin():
            session.add(Singer(name="Billie Holiday", country="US"))

        # A stale read sees the database as it was at that time.
        past = engine.execution_options(read_only=True, staleness={"read_timestamp": before})
        async with past.connect() as conn:
            print("Singers before Billie:", await conn.scalar(select(func.count(Singer.id))))

        # A single read that accepts data up to 10 seconds old.
        recent = single_reads.execution_options(
            staleness={"max_staleness": dt.timedelta(seconds=10)}
        )
        async with recent.connect() as conn:
            print("Singers now:", await conn.scalar(select(func.count(Singer.id))))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
