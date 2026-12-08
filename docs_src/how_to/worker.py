import asyncio
import dataclasses
import functools
import logging
import os
import uuid

from sqlalchemy import String, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import run_transaction

CONSUMERS = 4


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer: Mapped[str] = mapped_column(String(100))
    total_cents: Mapped[int]


@dataclasses.dataclass(frozen=True)
class Job:
    customer: str
    total_cents: int


async def save_order(session: AsyncSession, job: Job) -> None:
    session.add(Order(customer=job.customer, total_cents=job.total_cents))


async def consume(queue: asyncio.Queue[Job | None], sessions: async_sessionmaker) -> None:
    while (job := await queue.get()) is not None:
        try:
            await run_transaction(sessions, functools.partial(save_order, job=job))
        except Exception:
            logging.exception("could not save %s", job)  # one bad job must not stop the worker


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"], pool_size=CONSUMERS, max_overflow=0)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(delete(Order))

        queue: asyncio.Queue[Job | None] = asyncio.Queue(maxsize=100)
        async with asyncio.TaskGroup() as consumers:
            for _ in range(CONSUMERS):
                consumers.create_task(consume(queue, sessions))
            for number in range(1, 21):
                await queue.put(Job(customer=f"customer-{number % 5}", total_cents=number * 100))
            for _ in range(CONSUMERS):
                await queue.put(None)  # one stop signal per consumer

        async with engine.connect() as conn:
            totals = select(func.count(), func.sum(Order.total_cents))
            print((await conn.execute(totals)).one())
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
