import asyncio
import os

from sqlalchemy.engine import make_url

from aiospanner import dbapi
from aiospanner.dbapi import TransactionAbortedError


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
        await cur.execute("INSERT INTO labels (id, name) VALUES (3, 'Verve')")
        await conn.commit()

        while True:
            try:
                await cur.execute(
                    "UPDATE labels SET name = @name WHERE id = @id",
                    {"name": "Verve Records", "id": 3},
                )
                await conn.commit()
                break
            except TransactionAbortedError as error:
                await conn.rollback()
                conn.retry_of = error.transaction_id  # the retry gets a higher lock priority

        conn.autocommit = True
        await cur.execute("SELECT name FROM labels WHERE id = 3")
        print(await cur.fetchall())
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
