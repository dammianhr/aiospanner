import asyncio
import os

from sqlalchemy import BigInteger, ForeignKey, column, func, inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import (
    INT64,
    STRING,
    AllColumns,
    CreatePropertyGraph,
    EdgeTable,
    GraphLabel,
    NodeReference,
    NodeTable,
    Properties,
    PropertyGraph,
    SpannerDialect,
    graph_table,
)


class Base(DeclarativeBase):
    pass


class Person(Base):
    __tablename__ = "Person"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    name: Mapped[str]
    email: Mapped[str | None]


class Account(Base):
    __tablename__ = "Account"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    nick: Mapped[str]


class PersonOwnAccount(Base):
    __tablename__ = "PersonOwnAccount"

    id: Mapped[int] = mapped_column(ForeignKey("Person.id"), primary_key=True, autoincrement=False)
    account_id: Mapped[int] = mapped_column(
        ForeignKey("Account.id"), primary_key=True, autoincrement=False
    )
    since: Mapped[int | None]


# The graph is registered in Base.metadata: create_all() creates it after its tables
# and drop_all() drops it before them.
fin_graph = PropertyGraph(
    "FinGraph",
    Base.metadata,
    node_tables=[
        NodeTable(
            Person.__table__,
            labels=[
                GraphLabel(
                    "Person",
                    Properties(
                        "id", "name", display=func.concat(Person.name, " <", Person.email, ">")
                    ),
                )
            ],
        ),
        NodeTable(Account.__table__, labels=[GraphLabel("Account", AllColumns())]),
    ],
    edge_tables=[
        EdgeTable(
            PersonOwnAccount.__table__,
            key=["id", "account_id"],
            source=NodeReference("Person", edge_columns=["id"], node_columns=["id"]),
            destination=NodeReference("Account", edge_columns=["account_id"]),
            labels=[GraphLabel("Owns", Properties("since"))],
        )
    ],
)


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        print(CreatePropertyGraph(fin_graph).compile(dialect=SpannerDialect()))

        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO Person (id, name, email) VALUES (1, 'Ana', 'ana@example.com')")
            )
            await conn.execute(text("INSERT INTO Account (id, nick) VALUES (10, 'main')"))
            await conn.execute(
                text("INSERT INTO PersonOwnAccount (id, account_id, since) VALUES (1, 10, 2020)")
            )

        owners = graph_table(
            fin_graph,
            "MATCH (p:Person)-[o:Owns]->(a:Account) "
            "RETURN p.display AS person, a.nick AS account, o.since AS since",
            column("person", STRING),
            column("account", STRING),
            column("since", INT64),
        )
        async with engine.connect() as conn:
            print("Owners:", [tuple(row) for row in await conn.execute(select(owners))])

        async with engine.connect() as conn:
            names = await conn.run_sync(lambda sync: inspect(sync).get_table_names())
            graphs = await conn.exec_driver_sql(
                "SELECT PROPERTY_GRAPH_NAME FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS"
            )
            print("Tables:", sorted(names))
            print("Graphs:", [name for (name,) in graphs])

        # Spanner reports each graph as one JSON document; the dialect parses it.
        async with engine.connect() as conn:
            reflected = await conn.run_sync(
                lambda sync: sync.dialect.get_property_graph(sync, "FinGraph")
            )
        edge = reflected["edge_tables"][0]
        print("Labels:", [label["name"] for label in reflected["labels"]])
        print("Edge:", edge["source"]["node"], "->", edge["destination"]["node"])
        copy = PropertyGraph.from_reflected(reflected, name="FinGraphCopy")
        print(CreatePropertyGraph(copy).compile(dialect=SpannerDialect()))

        # drop_all() drops the graph before its tables, in one batch.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        async with engine.connect() as conn:
            graphs = await conn.exec_driver_sql(
                "SELECT PROPERTY_GRAPH_NAME FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS"
            )
            print("Graphs after drop_all:", [name for (name,) in graphs])
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
