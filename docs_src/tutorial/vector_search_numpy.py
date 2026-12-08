import asyncio
import os
import uuid

import numpy as np
from sqlalchemy import String, delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import Vector, cosine_distance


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

        moods = np.array([[0.9, 0.1, 0.3], [0.1, 0.95, 0.2]], dtype=np.float32)
        async with sessions() as session, session.begin():
            await session.execute(delete(Song))
            session.add_all(
                [
                    Song(title="Feeling Good", genre="jazz", mood=moods[0]),
                    Song(title="Strange Fruit", genre="jazz", mood=moods[1]),
                ]
            )

        query = np.array([0.0, 1.0, 0.0], dtype=np.float32)
        closest = (
            select(Song.title, Song.mood)
            .where(Song.mood.is_not(None))
            .order_by(cosine_distance(Song.mood, query))
            .limit(1)
        )
        async with sessions() as session:
            title, mood = (await session.execute(closest)).one()
            print(title, type(mood).__name__, [round(value, 2) for value in mood])
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
