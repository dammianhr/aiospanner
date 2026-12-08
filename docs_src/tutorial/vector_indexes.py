import asyncio
import os
import uuid

from sqlalchemy import Index, String, delete, select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.schema import CreateIndex

from aiospanner.sqlalchemy import Vector, approx_cosine_distance, force_index


class Base(DeclarativeBase):
    pass


class Song(Base):
    __tablename__ = "songs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(200))
    genre: Mapped[str | None] = mapped_column(String(20))
    mood: Mapped[list[float] | None] = mapped_column(Vector(3))


def mood_indexes() -> list[Index]:
    by_mood = Index(
        "songs_by_mood",
        Song.mood,
        spanner_vector=True,
        spanner_distance_type="COSINE",
        spanner_tree_depth=2,
        spanner_num_leaves=10,
        spanner_storing=[Song.title],
    )
    by_mood_and_genre = Index(
        "songs_by_mood_and_genre",
        Song.mood,
        Song.genre,
        spanner_vector=True,
        spanner_distance_type="COSINE",
        spanner_storing=[Song.title],
        spanner_null_filtered_columns=[Song.genre],
    )
    return [by_mood, by_mood_and_genre]


def list_vector_indexes(sync_conn):
    return sync_conn.dialect.get_vector_indexes(sync_conn, "songs")


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        # Load the rows first: Spanner trains the index from the data it holds.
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

        indexes = mood_indexes()
        for index in indexes:
            print(CreateIndex(index).compile(dialect=engine.dialect), end="\n\n")
        async with engine.begin() as conn:
            for index in indexes:
                await conn.run_sync(index.create, checkfirst=True)

        async with engine.connect() as conn:
            for found in await conn.run_sync(list_vector_indexes):
                print("Vector index:", found)

        upbeat_and_warm = [1.0, 0.0, 0.6]
        distance = approx_cosine_distance(
            Song.mood, upbeat_and_warm, num_leaves_to_search=10
        ).label("distance")

        nearest = force_index(
            select(Song.title, distance).where(Song.mood.is_not(None)).order_by(distance).limit(3),
            Song.__table__,
            "songs_by_mood",
        )
        nearest_jazz = force_index(
            select(Song.title)
            .where(Song.mood.is_not(None), Song.genre.is_not(None), Song.genre == "jazz")
            .order_by(distance)
            .limit(2),
            Song.__table__,
            "songs_by_mood_and_genre",
        )
        async with engine.connect() as conn:
            print("Approximate neighbors:")
            for title, value in await conn.execute(nearest):
                print(f"  {title}: {value:.3f}")
            print("Jazz only:", (await conn.scalars(nearest_jazz)).all())

            no_limit = force_index(
                select(Song.title).where(Song.mood.is_not(None)).order_by(distance),
                Song.__table__,
                "songs_by_mood",
            )
            try:
                await conn.execute(no_limit)
            except ProgrammingError as error:
                print("Without LIMIT:", type(error.orig).__name__)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
