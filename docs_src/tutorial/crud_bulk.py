import asyncio
import datetime as dt
import os
import uuid

from sqlalchemy import ForeignKey, String, UniqueConstraint, delete, event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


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
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    inserts: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def count_inserts(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT"):
            inserts.append(statement)

    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with sessions() as session, session.begin():
            await session.execute(delete(Singer))  # deletes their albums too

        async with sessions() as session, session.begin():
            nina = Singer(name="Nina Simone", country="US")
            session.add(nina)
            await session.flush()

            inserts.clear()
            session.add_all(
                [Singer(name=name) for name in ("Etta James", "Sarah Vaughan", "Dinah Washington")]
            )
            await session.flush()
            print("3 singers (UUID keys):", len(inserts), "INSERT statement(s)")

            inserts.clear()
            titles = ("Little Girl Blue", "Pastel Blues", "Wild Is the Wind")
            session.add_all([Album(singer_id=nina.id, title=title) for title in titles])
            await session.flush()
            print("3 albums (identity keys):", len(inserts), "INSERT statement(s)")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
