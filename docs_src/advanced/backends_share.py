import asyncio
import os

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner import Database


async def main() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    # The Database takes the resource name and the backend kind from the engine URL.
    db = Database.from_path(url.database, backend=url.query.get("backend", "native"))
    await db.open()
    engine = create_async_engine(url, connect_args={"backend": db.backend})
    try:
        await db.update_ddl(
            [
                "CREATE TABLE IF NOT EXISTS venues ("
                " id INT64 NOT NULL, name STRING(100) NOT NULL"
                ") PRIMARY KEY (id)"
            ]
        )
        await db.delete_all("venues")

        # Load rows with the data API...
        await db.insert("venues", ["id", "name"], [(1, "Royal Albert Hall"), (2, "Carnegie Hall")])

        # ...and query them with SQLAlchemy, over the same client.
        async with engine.connect() as conn:
            names = await conn.scalars(text("SELECT name FROM venues ORDER BY name"))
            print(names.all())
    finally:
        await engine.dispose()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
