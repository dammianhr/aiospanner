import asyncio
import os

from sqlalchemy import String, delete, insert, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import is_aborted


class Base(DeclarativeBase):
    pass


class Concert(Base):
    __tablename__ = "concerts"

    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    tickets_left: Mapped[int]


CONCERT = "Nina Simone at Montreux"


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with engine.begin() as conn:
            await conn.execute(delete(Concert))
            await conn.execute(insert(Concert).values(name=CONCERT, tickets_left=100))

        retry_of = None
        while True:
            try:
                async with engine.connect() as conn:
                    await conn.execution_options(retry_of=retry_of)
                    async with conn.begin():
                        await conn.execute(
                            update(Concert)
                            .where(Concert.name == CONCERT)
                            .values(tickets_left=Concert.tickets_left - 1)
                        )
                break
            except Exception as error:
                aborted = is_aborted(error)
                if aborted is None:
                    raise
                retry_of = aborted.transaction_id

        async with engine.connect() as conn:
            left = await conn.scalar(select(Concert.tickets_left).where(Concert.name == CONCERT))
            print("Tickets left:", left)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
