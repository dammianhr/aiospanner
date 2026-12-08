import asyncio
import os
import uuid

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import Field, SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from aiospanner.sqlalchemy import run_transaction


class Track(SQLModel, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    title: str = Field(max_length=100)
    artist: str = Field(max_length=100)
    plays: int | None = None


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
            await conn.execute(delete(Track))

        async with AsyncSession(engine) as session:
            session.add_all([Track(title="Blue Hour", artist="Mara Quintero", plays=28)])
            await session.commit()

        sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

        async def play(session: AsyncSession) -> int:
            track = (await session.exec(select(Track).where(Track.title == "Blue Hour"))).one()
            track.plays = (track.plays or 0) + 1
            return track.plays

        print(await run_transaction(sessions, play))

        async with AsyncSession(engine) as session:
            tracks = (await session.exec(select(Track).order_by(Track.title))).all()
            print([(track.title, track.plays) for track in tracks])
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
