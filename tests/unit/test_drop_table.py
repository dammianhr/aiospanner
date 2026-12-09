"""Dropping a table drops its indexes first: Spanner refuses ``DROP TABLE`` otherwise."""

from __future__ import annotations

import pytest
from sqlalchemy import (
    BigInteger,
    Column,
    Index,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_mock_engine,
)

URLS = {
    "googlesql": "spanner+aiospanner:///projects/p/instances/i/databases/d",
    "postgresql": "spanner+aiospanner:///projects/p/instances/i/databases/d?dialect=postgresql",
}


def drop_statements(metadata: MetaData, url: str) -> list[str]:
    statements: list[str] = []

    def dump(sql, *args, **kwargs) -> None:
        statements.append(str(sql.compile(dialect=engine.dialect)).strip())

    engine = create_mock_engine(url, dump)
    metadata.drop_all(engine, checkfirst=False)
    return statements


def indexed_tables() -> MetaData:
    metadata = MetaData()
    Table(
        "things",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("code", String(10), unique=True),
        Column("label", String(10)),
        Index("ix_things_label", "label"),
    )
    Table("plain", metadata, Column("id", BigInteger, primary_key=True, autoincrement=False))
    return metadata


@pytest.mark.parametrize("dialect", ["googlesql", "postgresql"])
def test_indexes_and_unique_constraints_are_dropped_before_their_table(dialect: str) -> None:
    statements = drop_statements(indexed_tables(), URLS[dialect])
    assert "DROP TABLE things" in statements
    table_at = statements.index("DROP TABLE things")
    assert statements[:table_at].count("DROP INDEX IF EXISTS ix_things_label") == 1
    assert statements[:table_at].count("DROP INDEX IF EXISTS uq_things_code") == 1
    assert statements.count("DROP INDEX IF EXISTS uq_things_code") == 1


@pytest.mark.parametrize("dialect", ["googlesql", "postgresql"])
def test_a_table_without_indexes_drops_with_one_statement(dialect: str) -> None:
    metadata = MetaData()
    Table("plain", metadata, Column("id", BigInteger, primary_key=True, autoincrement=False))
    assert drop_statements(metadata, URLS[dialect]) == ["DROP TABLE plain"]


def test_other_dialects_keep_a_plain_drop_table() -> None:
    assert drop_statements(indexed_tables(), "sqlite://") == [
        "DROP TABLE plain",
        "DROP TABLE things",
    ]


def test_an_unnamed_unique_constraint_follows_the_naming_convention() -> None:
    metadata = MetaData(naming_convention={"uq": "uq_%(table_name)s_%(column_0_name)s"})
    Table(
        "t",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("a", String(10)),
        UniqueConstraint("a"),
    )
    assert drop_statements(metadata, URLS["googlesql"]) == [
        "DROP INDEX IF EXISTS uq_t_a",
        "DROP TABLE t",
    ]
