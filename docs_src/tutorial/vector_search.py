import asyncio
import os
import uuid

from sqlalchemy import String, bindparam, delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner import InvalidVectorQueryError
from aiospanner.sqlalchemy import Vector, cosine_distance, dot_product, euclidean_distance


class Base(DeclarativeBase):
    pass


class Song(Base):
    __tablename__ = "songs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(200))
    genre: Mapped[str | None] = mapped_column(String(20))
    mood: Mapped[list[float] | None] = mapped_column(Vector(3))


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with sessions() as session, session.begin():
            await session.execute(delete(Song))
            session.add_all(
                [
                    Song(title="Feeling Good", genre="jazz", mood=[0.9, 0.1, 0.3]),
                    Song(title="Strange Fruit", genre="jazz", mood=[0.1, 0.95, 0.2]),
                    Song(title="Pata Pata", genre="afropop", mood=[0.95, 0.05, 0.8]),
                    Song(title="Summertime", genre="jazz", mood=[0.3, 0.6, 0.7]),
                    Song(title="Sinnerman", genre="jazz", mood=[0.8, 0.5, 0.1]),
                    Song(title="La Vie en rose", genre="chanson", mood=None),
                ]
            )

        upbeat_and_warm = [1.0, 0.0, 0.6]

        # Exact nearest neighbors, closest first.
        distance = cosine_distance(Song.mood, upbeat_and_warm).label("distance")
        nearest = (
            select(Song.title, distance).where(Song.mood.is_not(None)).order_by(distance).limit(3)
        )
        async with sessions() as session:
            print("Cosine distance:")
            for title, value in await session.execute(nearest):
                print(f"  {title}: {value:.3f}")

        # Without the NULL filter, the song without a vector sorts first.
        unfiltered = select(Song.title, distance).order_by(distance).limit(1)
        async with sessions() as session:
            print("Unfiltered first row:", (await session.execute(unfiltered)).one())

        # Euclidean distance: also ascending.
        by_euclidean = (
            select(Song.title)
            .where(Song.mood.is_not(None))
            .order_by(euclidean_distance(Song.mood, upbeat_and_warm))
            .limit(3)
        )
        # Dot product: a larger product means closer, so sort descending.
        by_dot_product = (
            select(Song.title)
            .where(Song.mood.is_not(None))
            .order_by(dot_product(Song.mood, upbeat_and_warm).desc())
            .limit(3)
        )
        async with sessions() as session:
            print("Euclidean:", (await session.scalars(by_euclidean)).all())
            print("Dot product:", (await session.scalars(by_dot_product)).all())

        # Build once, run with different vectors.
        closest = (
            select(Song.title)
            .where(Song.mood.is_not(None))
            .order_by(cosine_distance(Song.mood, bindparam("query")))
            .limit(1)
        )
        async with sessions() as session:
            for query in ([0.0, 1.0, 0.0], [0.9, 0.5, 0.0]):
                title = (await session.scalars(closest, {"query": query})).one()
                print(f"Closest to {query}: {title}")

        try:
            cosine_distance(Song.mood, [1.0, 0.0])
        except InvalidVectorQueryError as error:
            print("Error:", error)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
