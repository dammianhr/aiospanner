import asyncio
import os

from sqlalchemy.engine import make_url

from aiospanner import Database, dbapi

SCHEMA = [
    "CREATE TABLE IF NOT EXISTS Person (id INT64 NOT NULL, name STRING(100)) PRIMARY KEY (id)",
    "CREATE TABLE IF NOT EXISTS Account (id INT64 NOT NULL, nick STRING(100)) PRIMARY KEY (id)",
    """CREATE TABLE IF NOT EXISTS PersonOwnAccount (
        id INT64 NOT NULL,
        account_id INT64 NOT NULL,
    ) PRIMARY KEY (id, account_id)""",
    """CREATE PROPERTY GRAPH IF NOT EXISTS FinGraph
      NODE TABLES (Person, Account)
      EDGE TABLES (
        PersonOwnAccount
          KEY (id, account_id)
          SOURCE KEY (id) REFERENCES Person (id)
          DESTINATION KEY (account_id) REFERENCES Account (id)
          LABEL Owns NO PROPERTIES
      )""",
]

# Spanner reads @name as a parameter, so GQL needs no escaping outside SQLAlchemy.
OWNED = (
    "GRAPH FinGraph MATCH (:Person {id: @id})-[:Owns]->(a:Account) "
    "RETURN a.id AS id, a.nick AS nick ORDER BY id"
)


async def main() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    backend = url.query.get("backend", "native")

    async with Database.from_path(url.database, backend=backend) as db:
        await db.update_ddl(SCHEMA)
        await db.insert("Person", ["id", "name"], [(1, "Ana"), (2, "Bo")])
        await db.insert("Account", ["id", "nick"], [(10, "ana-main"), (11, "ana-savings")])
        await db.insert("PersonOwnAccount", ["id", "account_id"], [(1, 10), (1, 11)])

        # The data API: a single-use read, the rows as tuples.
        result = await db.execute(OWNED, {"id": 1})
        print("Data API:", result.keys, sorted(result.rows))

    # The DB-API: a cursor, the same text and a dict of parameters.
    conn = await dbapi.connect(path=url.database, backend=backend)
    try:
        conn.autocommit = True
        cur = conn.cursor()
        await cur.execute(OWNED, {"id": 1})
        print("DB-API:", [column[0] for column in cur.description], sorted(await cur.fetchall()))
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(main())
