import asyncio
import os
import random

from sqlalchemy import Index, delete, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import Vector, approx_cosine_distance, cosine_distance, force_index

DIMENSIONS = 8
K = 10


class Base(DeclarativeBase):
    pass


class Doc(Base):
    __tablename__ = "recall_docs"

    id: Mapped[int] = mapped_column(primary_key=True)
    embedding: Mapped[list[float]] = mapped_column(Vector(DIMENSIONS))


# Not in __table_args__: create_all would build it on the empty table.
docs_by_embedding = Index(
    "recall_docs_by_embedding",
    Doc.embedding,
    spanner_vector=True,
    spanner_distance_type="COSINE",
    spanner_tree_depth=2,
    spanner_num_leaves=20,
)


def random_vector(rng: random.Random) -> list[float]:
    return [rng.uniform(-1.0, 1.0) for _ in range(DIMENSIONS)]


async def recall(conn: AsyncConnection, query: list[float], leaves: int) -> float:
    exact = select(Doc.id).order_by(cosine_distance(Doc.embedding, query)).limit(K)
    approx = force_index(
        select(Doc.id)
        .order_by(approx_cosine_distance(Doc.embedding, query, num_leaves_to_search=leaves))
        .limit(K),
        Doc.__table__,
        docs_by_embedding.name,
    )
    expected = set((await conn.scalars(exact)).all())
    found = set((await conn.scalars(approx)).all())
    return len(expected & found) / len(expected)


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(delete(Doc))

        rng = random.Random(42)
        rows = [{"id": number, "embedding": random_vector(rng)} for number in range(1, 501)]
        async with engine.begin() as conn:
            await conn.execute(insert(Doc), rows)
        async with engine.begin() as conn:
            await conn.run_sync(docs_by_embedding.create, checkfirst=True)

        queries = [random_vector(rng) for _ in range(20)]
        reads = engine.execution_options(read_only=True)
        async with reads.connect() as conn:
            for leaves in (1, 5, 20):
                scores = [await recall(conn, query, leaves) for query in queries]
                print(f"num_leaves_to_search={leaves}: recall {sum(scores) / len(scores):.2f}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
