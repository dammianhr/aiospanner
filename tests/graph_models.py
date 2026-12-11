"""The tables and property graphs of ``test_graph_contract.py``, declared with the schema objects.

Shared by the tests of the schema objects, of reflection and of Alembic: each graph is
one grammar form, and ``tests/fixtures/property_graphs.json`` holds what the emulator
reported for it.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Float,
    MetaData,
    String,
    Table,
    func,
)

from aiospanner.sqlalchemy import (
    AllColumns,
    DefaultLabel,
    EdgeTable,
    GraphLabel,
    NodeReference,
    NodeTable,
    NoProperties,
    Properties,
    PropertyGraph,
)


def declare(metadata: MetaData) -> dict[str, Table]:
    """The tables of ``test_graph_contract.py``."""
    return {
        "Person": Table(
            "Person",
            metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=False),
            Column("name", String(100)),
            Column("age", BigInteger),
            Column("kind", String(20)),
            Column("props", JSON),
        ),
        "Account": Table(
            "Account",
            metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=False),
            Column("nick", String(100)),
            Column("blocked", Boolean),
            Column("create_time", DateTime),
        ),
        "PersonOwnAccount": Table(
            "PersonOwnAccount",
            metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=False),
            Column("account_id", BigInteger, primary_key=True, autoincrement=False),
            Column("since", BigInteger),
        ),
        "Transfer": Table(
            "Transfer",
            metadata,
            Column("id", BigInteger, primary_key=True, autoincrement=False),
            Column("to_id", BigInteger, primary_key=True, autoincrement=False),
            Column("amount", Float),
            Column("note", String(100)),
        ),
    }


def own_edge(owns: Table, person: str = "Person", account: str = "Account", **kw: Any) -> EdgeTable:
    return EdgeTable(
        owns,
        key=["id", "account_id"],
        source=NodeReference(person, ["id"], ["id"]),
        destination=NodeReference(account, ["account_id"], ["id"]),
        **kw,
    )


def define(metadata: MetaData) -> dict[str, PropertyGraph]:
    t = declare(metadata)
    person, account, owns = t["Person"], t["Account"], t["PersonOwnAccount"]
    return {
        "g_min": PropertyGraph(
            "g_min", metadata, [NodeTable(person), NodeTable(account)], [own_edge(owns)]
        ),
        "g_nonodecols": PropertyGraph(
            "g_nonodecols",
            metadata,
            [NodeTable(person), NodeTable(account)],
            [
                EdgeTable(
                    owns,
                    source=NodeReference("Person", ["id"]),
                    destination=NodeReference("Account", ["account_id"]),
                )
            ],
        ),
        "g_alias": PropertyGraph(
            "g_alias",
            metadata,
            [
                NodeTable(
                    person,
                    alias="P",
                    key=["id"],
                    labels=[GraphLabel("Human", Properties("name", "age"))],
                ),
                NodeTable(
                    account, alias="A", labels=[DefaultLabel(AllColumns(except_=["create_time"]))]
                ),
            ],
            [
                own_edge(
                    owns,
                    "P",
                    "A",
                    alias="Owns",
                    labels=[GraphLabel("Owns", Properties("since"))],
                )
            ],
        ),
        "g_noprops": PropertyGraph(
            "g_noprops", metadata, [NodeTable(person, properties=NoProperties())]
        ),
        "g_expr": PropertyGraph(
            "g_expr",
            metadata,
            [
                NodeTable(
                    person,
                    properties=Properties(
                        "id",
                        shout=func.CONCAT(person.c.name, "!"),
                        next_age=person.c.age + 1,
                    ),
                )
            ],
        ),
        "g_dyn": PropertyGraph(
            "g_dyn",
            metadata,
            [NodeTable(person, dynamic_label="kind", dynamic_properties="props")],
        ),
        "g_dup2": PropertyGraph(
            "g_dup2",
            metadata,
            [
                NodeTable(person, alias="A1", labels=[GraphLabel("A")]),
                NodeTable(person, alias="A2", labels=[GraphLabel("B")]),
            ],
        ),
        "Group": PropertyGraph("Group", metadata, [NodeTable(person, alias="Order")]),
        "g_opts": PropertyGraph(
            "g_opts",
            metadata,
            [NodeTable(person)],
            validate_element_key_uniqueness=True,
            allow_view_with_volatile_column=False,
        ),
    }
