import asyncio
import datetime as dt
import os
import uuid

from sqlalchemy import ForeignKey, String, UniqueConstraint, inspect
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.schema import CreateTable


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    country: Mapped[str | None] = mapped_column(String(2))


class Album(Base):
    __tablename__ = "albums"
    __table_args__ = (UniqueConstraint("singer_id", "title"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    singer_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("singers.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(200))
    released: Mapped[dt.date | None]


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        for table in Base.metadata.sorted_tables:
            print(CreateTable(table).compile(dialect=engine.dialect))

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with engine.connect() as conn:
            indexes = await conn.run_sync(
                lambda sync_conn: inspect(sync_conn).get_indexes("albums")
            )
        for index in indexes:
            print(index["name"], index["column_names"], "unique:", index["unique"])
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
