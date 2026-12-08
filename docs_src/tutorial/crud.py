import asyncio
import datetime as dt
import os
import uuid

from sqlalchemy import ForeignKey, String, UniqueConstraint, delete, insert, select, update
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
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with sessions() as session, session.begin():
            await session.execute(delete(Singer))  # deletes their albums too

        # Create
        async with sessions() as session, session.begin():
            nina = Singer(name="Nina Simone")
            session.add(nina)
            session.add_all(
                [
                    Singer(name="Ella Fitzgerald", country="US"),
                    Singer(name="Miriam Makeba", country="ZA"),
                    Singer(name="Edith Piaf", country="FR"),
                ]
            )
            await session.flush()
            session.add(Album(singer_id=nina.id, title="Little Girl Blue"))

        # Read
        async with sessions() as session:
            query = select(Singer).where(Singer.country == "US").order_by(Singer.name)
            for singer in await session.scalars(query):
                print("US singer:", singer.name)

            album = (await session.scalars(select(Album))).one()
            print(f"Album {album.title!r} has an id:", album.id is not None)

        # Update
        async with sessions() as session, session.begin():
            piaf = (await session.scalars(select(Singer).where(Singer.name == "Edith Piaf"))).one()
            piaf.name = "Édith Piaf"

        async with sessions() as session, session.begin():
            renamed = await session.execute(
                update(Singer)
                .where(Singer.name == "Miriam Makeba")
                .values(name="Zenzile Miriam Makeba")
                .returning(Singer.name, Singer.country)
            )
            print("Renamed:", renamed.one())

        # Delete
        async with sessions() as session, session.begin():
            ella = (await session.scalars(select(Singer).where(Singer.name.like("Ella%")))).one()
            await session.delete(ella)

        # Insert or update in one statement
        async with engine.begin() as conn:
            await conn.execute(
                insert(Singer)
                .prefix_with("OR UPDATE")
                .values(
                    [
                        {"id": nina.id, "name": "Nina Simone", "country": "US"},
                        {"id": uuid.uuid4(), "name": "Billie Holiday", "country": "US"},
                    ]
                )
            )

        async with sessions() as session:
            rows = await session.execute(select(Singer.name, Singer.country).order_by(Singer.name))
            print("All singers:", rows.all())
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
