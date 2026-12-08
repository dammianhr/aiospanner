import asyncio
import contextlib
import os

from google.cloud.spanner_v1 import param_types
from sqlalchemy.engine import make_url

from aiospanner import Database


async def main() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    # The Database takes the resource name and the backend kind from the engine URL.
    async with Database.from_path(url.database, backend=url.query.get("backend", "native")) as db:
        await db.update_ddl(
            [
                "CREATE TABLE IF NOT EXISTS albums ("
                " id INT64 NOT NULL, title STRING(200) NOT NULL, year INT64 NOT NULL,"
                " embedding ARRAY<FLOAT32>(vector_length=>3)"
                ") PRIMARY KEY (id)"
            ]
        )
        await db.delete_all("albums")
        columns = ["id", "title", "year", "embedding"]
        albums = [
            (1, "Kind of Blue", 1959, [0.9, 0.1, 0.0]),
            (2, "A Love Supreme", 1965, [0.8, 0.2, 0.1]),
            (3, "Blue Train", 1958, [0.1, 0.9, 0.2]),
        ]
        await db.insert("albums", columns, albums)

        rows = await db.execute(
            "SELECT id, title FROM albums WHERE year < @year ORDER BY id", {"year": 1960}
        )
        print(rows.keys)
        print(rows.mappings())
        print(rows.scalars())
        print((await db.execute("SELECT COUNT(*) FROM albums")).scalar())

        titles = db.stream("SELECT title FROM albums ORDER BY title")
        async with contextlib.aclosing(titles):
            async for (title,) in titles:
                print(title)
                break  # leaving the block closes the stream

        nearest = await db.execute(
            "SELECT title FROM albums ORDER BY COSINE_DISTANCE(embedding, @query) LIMIT 1",
            {"query": [0.85, 0.15, 0.05]},
            param_types={"query": param_types.Array(param_types.FLOAT32)},
        )
        print(nearest.scalar())

        async with db.snapshot() as snapshot:
            count = (await snapshot.execute_sql("SELECT COUNT(*) FROM albums")).scalar()
            years = (await snapshot.execute_sql("SELECT MIN(year) FROM albums")).scalar()
        print(count, years)


if __name__ == "__main__":
    asyncio.run(main())
