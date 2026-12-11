import asyncio
import math
import os
import uuid
import zlib

from sqlalchemy import String, Text, delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import Vector, cosine_distance

DIMENSIONS = 64


class Base(DeclarativeBase):
    pass


class Chunk(Base):
    __tablename__ = "help_chunks"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant: Mapped[str] = mapped_column(String(50))
    body: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[float]] = mapped_column(Vector(DIMENSIONS))


def embed(text: str) -> list[float]:
    """Stand in for a model: hash each word into one of DIMENSIONS buckets.

    Replace it with a call to your embedding model. The vectors it returns must have
    exactly DIMENSIONS elements, the length of the Vector column.
    """
    vector = [0.0] * DIMENSIONS
    for word in text.lower().split():
        vector[zlib.crc32(word.encode()) % DIMENSIONS] += 1.0
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


async def retrieve(session: AsyncSession, tenant: str, question: str, k: int) -> list[str]:
    """Return the bodies of the k chunks of one tenant closest to the question."""
    distance = cosine_distance(Chunk.embedding, embed(question))
    nearest = select(Chunk.body).where(Chunk.tenant == tenant).order_by(distance).limit(k)
    return list((await session.scalars(nearest)).all())


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        texts = {
            "acme": [
                "Reset your password from the account settings page",
                "Invoices are emailed on the first day of each month",
                "Rotate API keys from the developer settings page",
            ],
            "globex": [
                "Password resets are handled by your administrator",
                "Our office is closed on public holidays",
            ],
        }
        # Embed first, then open the transaction: with a real model this is a network call.
        chunks = [
            Chunk(tenant=tenant, body=body, embedding=embed(body))
            for tenant, bodies in texts.items()
            for body in bodies
        ]
        async with sessions() as session, session.begin():
            await session.execute(delete(Chunk))
            session.add_all(chunks)

        question = "how do I reset my password"
        async with sessions() as session:
            for tenant in ("acme", "globex"):
                context = await retrieve(session, tenant, question, k=1)
                print(f"{tenant}: {context[0]}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
