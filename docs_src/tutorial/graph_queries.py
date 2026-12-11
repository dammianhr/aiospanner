import asyncio
import os

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    ForeignKey,
    MetaData,
    String,
    Table,
    column,
    insert,
    select,
)
from sqlalchemy.ext.asyncio import create_async_engine

from aiospanner.sqlalchemy import INT64, STRING, gql, graph_table, quote_identifier

metadata = MetaData()
person = Table(
    "Person",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("name", String(100)),
)
account = Table(
    "Account",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("nick", String(100)),
)
owns = Table(
    "PersonOwnAccount",
    metadata,
    Column("id", BigInteger, ForeignKey("Person.id"), primary_key=True, autoincrement=False),
    Column(
        "account_id", BigInteger, ForeignKey("Account.id"), primary_key=True, autoincrement=False
    ),
)

# The graph is created with DDL text. It lives and dies with its database: never
# drop a table or a column that a graph uses.
FIN_GRAPH = """
CREATE PROPERTY GRAPH FinGraph
  NODE TABLES (Person, Account)
  EDGE TABLES (
    PersonOwnAccount
      KEY (id, account_id)
      SOURCE KEY (id) REFERENCES Person (id)
      DESTINATION KEY (account_id) REFERENCES Account (id)
      LABEL Owns NO PROPERTIES
  )
"""


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await conn.exec_driver_sql(FIN_GRAPH)
            await conn.execute(insert(person), [{"id": 1, "name": "Ana"}, {"id": 2, "name": "Bo"}])
            await conn.execute(
                insert(account),
                [
                    {"id": 10, "nick": "ana-main"},
                    {"id": 11, "nick": "ana-savings"},
                    {"id": 20, "nick": "bo-main"},
                ],
            )
            await conn.execute(
                insert(owns),
                [
                    {"id": 1, "account_id": 10},
                    {"id": 1, "account_id": 11},
                    {"id": 2, "account_id": 20},
                ],
            )

        # A GQL query. Labels and the parameter are written as Spanner expects them.
        owned = gql(
            "GRAPH FinGraph "
            "MATCH (:Person {id: @id})-[:Owns]->(a:Account) "
            "RETURN a.id AS id, a.nick AS nick",
            id=1,
        )
        async with engine.connect() as conn:
            print("Accounts of person 1:")
            for account_id, nick in sorted((await conn.execute(owned)).all()):
                print(f"  {account_id}: {nick}")

        # Nodes and edges are returned as JSON: SAFE_TO_JSON gives a dict.
        node = gql(
            "GRAPH FinGraph MATCH (p:Person {id: @id}) RETURN SAFE_TO_JSON(p) AS node", id=2
        ).columns(node=JSON)
        async with engine.connect() as conn:
            found = (await conn.execute(node)).scalar_one()
        print("Node:", found["labels"], found["properties"]["name"])

        # A label chosen at run time cannot be a parameter: quote it.
        label = quote_identifier("Account")
        count = gql(f"GRAPH FinGraph MATCH (n:{label}) RETURN COUNT(*) AS n")
        async with engine.connect() as conn:
            print("Accounts:", (await conn.execute(count)).scalar_one())

        # GRAPH_TABLE puts a graph query in a FROM clause, next to tables.
        pairs = graph_table(
            "FinGraph",
            "MATCH (p:Person)-[:Owns]->(a:Account) RETURN p.id AS person_id, a.id AS account_id",
            column("person_id", INT64),
            column("account_id", INT64),
            name="pairs",
        )
        statement = (
            select(person.c.name, account.c.nick)
            .join(pairs, pairs.c.person_id == person.c.id)
            .join(account, account.c.id == pairs.c.account_id)
            .where(person.c.name == "Bo")
        )
        async with engine.connect() as conn:
            print("Joined with tables:", (await conn.execute(statement)).all())

        # Filter and sort on its columns in a CTE: see "Limits of GRAPH_TABLE".
        names = graph_table(
            "FinGraph",
            "MATCH (p:Person)-[:Owns]->(a:Account) RETURN p.name AS owner, a.nick AS nick",
            column("owner", STRING),
            column("nick", STRING),
        )
        rows = select(names.c.owner, names.c.nick).cte("rows")
        statement = select(rows).where(rows.c.nick.like("%main")).order_by(rows.c.owner)
        async with engine.connect() as conn:
            print("Main accounts:", [tuple(row) for row in await conn.execute(statement)])
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
