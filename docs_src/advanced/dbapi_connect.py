import asyncio
import os

from sqlalchemy.engine import make_url

from aiospanner import dbapi


async def main() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    conn = await dbapi.connect(path=url.database, backend=url.query.get("backend", "native"))
    try:
        cur = conn.cursor()
        await cur.execute(
            "CREATE TABLE IF NOT EXISTS labels (id INT64 NOT NULL, name STRING(100))"
            " PRIMARY KEY (id)"
        )
        await conn.commit()  # applies the DDL

        await cur.execute("DELETE FROM labels WHERE TRUE")
        labels = [
            {"id": 1, "name": "Blue Note"},
            {"id": 2, "name": "Impulse!"},
            {"id": 3, "name": "Verve"},
        ]
        await cur.executemany("INSERT INTO labels (id, name) VALUES (@id, @name)", labels)
        print(cur.rowcount)
        await conn.commit()

        conn.autocommit = True  # from here on, each query is a single read without locks
        await cur.execute("SELECT id, name FROM labels WHERE id >= @min ORDER BY id", {"min": 2})
        print([column[0] for column in cur.description])
        print(await cur.fetchall())
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
