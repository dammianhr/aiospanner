import asyncio
import os

from sqlalchemy import String, delete, update
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import run_transaction


class Base(DeclarativeBase):
    pass


class Concert(Base):
    __tablename__ = "concerts"

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    tickets_left: Mapped[int]


CONCERT = "Nina Simone at Montreux"


async def buy_ticket(session: AsyncSession) -> int:
    concert = await session.get(Concert, CONCERT)
    if concert is None or concert.tickets_left == 0:
        raise LookupError("sold out")
    concert.tickets_left -= 1
    return concert.tickets_left


async def add_tickets(conn: AsyncConnection) -> None:
    await conn.execute(
        update(Concert)
        .where(Concert.name == CONCERT)
        .values(tickets_left=Concert.tickets_left + 10)
    )


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with sessions() as session, session.begin():
            await session.execute(delete(Concert))
            session.add(Concert(name=CONCERT, tickets_left=100))

        buyers = [run_transaction(sessions, buy_ticket) for _ in range(20)]
        await asyncio.gather(*buyers)

        await run_transaction(engine, add_tickets)

        async with sessions() as session:
            concert = await session.get(Concert, CONCERT)
            assert concert is not None
            print("Tickets left:", concert.tickets_left)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
