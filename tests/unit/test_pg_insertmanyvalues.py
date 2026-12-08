"""Multi-row INSERT on the PostgreSQL dialect, against a recording backend.

The dialect uses the positional ``numeric_dollar`` paramstyle, where SQLAlchemy
repeats the whole list of input sizes for every row of an insertmanyvalues batch
even though parameters outside ``VALUES`` appear once. These tests run real
batches through the dialect without the emulator, so a SQLAlchemy upgrade that
changes the layout fails here first.
"""

from types import SimpleNamespace

import pytest
from google.cloud.spanner_v1 import TypeAnnotationCode, TypeCode
from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    MetaData,
    Numeric,
    String,
    Table,
    insert,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from aiospanner import Column as ResultColumn
from aiospanner import ResultSet
from aiospanner.sqlalchemy import Vector

URL = "spanner+aiospanner:///projects/p/instances/i/databases/d?dialect=postgresql"

metadata = MetaData()
typed = Table(
    "typed",
    metadata,
    Column("id", BigInteger, primary_key=True, autoincrement=False),
    Column("embedding", Vector(3)),
    Column("doc", JSON),
    Column("amount", Numeric),
    Column("note", String(10)),
)
COLUMNS = len(typed.c)


class Transaction:
    has_writes = False
    transaction_id = None

    def __init__(self) -> None:
        self.statements: list[tuple[str, dict, dict]] = []

    async def execute_sql(self, sql, params=None, param_types=None, *, request_tag=None):
        self.statements.append((sql, dict(params or {}), dict(param_types or {})))
        # RETURNING gives each row's key twice (the second is the sentinel).
        rows_in_batch = sql.count("), (") + 1
        # Parameters outside VALUES are numbered ahead of the rows.
        outside = len(params or {}) - rows_in_batch * COLUMNS
        rows = [
            (params[f"p{outside + index * COLUMNS + 1}"],) * 2 for index in range(rows_in_batch)
        ]
        return ResultSet(
            columns=[ResultColumn("a", None), ResultColumn("b", None)],
            rows=rows,
            row_count=len(rows),
        )

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class Backend:
    config = SimpleNamespace(dialect="postgresql")

    def __init__(self) -> None:
        self.txn = Transaction()

    async def execute_query(self, sql, params=None, param_types=None, options=None):
        # The dialect checks the database dialect on its first connection.
        return ResultSet(
            columns=[ResultColumn("option_value", None)],
            rows=[("POSTGRESQL",)],
            row_count=1,
        )

    async def begin(self, options=None, *, retry_of=None) -> Transaction:
        return self.txn


@pytest.fixture
def backend() -> Backend:
    return Backend()


@pytest.fixture
async def engine(backend: Backend):
    engine = create_async_engine(URL, connect_args={"backend": backend}, poolclass=NullPool)
    yield engine
    await engine.dispose()


def row(number: int) -> dict:
    return {
        "id": number,
        "embedding": [1.0, 0.0, 0.0],
        "doc": {"n": number},
        "amount": 0.25,
        "note": "x",
    }


async def test_multi_row_insert_declares_every_positional_parameter(
    engine: AsyncEngine, backend: Backend
) -> None:
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(typed).returning(typed.c.id, sort_by_parameter_order=True),
            [row(1), row(2), row(3)],
        )
        assert result.scalars().all() == [1, 2, 3]

    assert len(backend.txn.statements) == 1  # one batch, not one INSERT per row
    sql, params, declared = backend.txn.statements[0]
    assert "VALUES ($1, $2, $3, $4, $5), ($6, $7, $8, $9, $10)" in sql
    assert set(params) == set(declared) == {f"p{index}" for index in range(1, COLUMNS * 3 + 1)}
    for index in range(3):
        offset = index * COLUMNS
        assert declared[f"p{offset + 1}"].code == TypeCode.INT64
        assert declared[f"p{offset + 2}"].array_element_type.code == TypeCode.FLOAT32
        assert declared[f"p{offset + 3}"].code == TypeCode.JSON
        assert declared[f"p{offset + 3}"].type_annotation == TypeAnnotationCode.PG_JSONB
        assert declared[f"p{offset + 4}"].code == TypeCode.NUMERIC
        assert declared[f"p{offset + 4}"].type_annotation == TypeAnnotationCode.PG_NUMERIC
        assert declared[f"p{offset + 5}"].code == TypeCode.STRING


async def test_batches_split_by_page_size_each_declare_their_parameters(
    engine: AsyncEngine, backend: Backend
) -> None:
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(typed).returning(typed.c.id, sort_by_parameter_order=True),
            [row(number) for number in range(5)],
            execution_options={"insertmanyvalues_page_size": 2},
        )
        assert result.scalars().all() == [0, 1, 2, 3, 4]

    statements = backend.txn.statements
    assert len(statements) == 3
    for _, params, declared in statements:
        assert set(params) == set(declared)
    assert [len(params) // COLUMNS for _, params, _ in statements] == [2, 2, 1]


async def test_single_row_insert_declares_its_parameters(
    engine: AsyncEngine, backend: Backend
) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(typed).returning(typed.c.id), row(7))

    _, params, declared = backend.txn.statements[0]
    assert set(params) == set(declared) == {f"p{index}" for index in range(1, COLUMNS + 1)}
    assert declared["p3"].type_annotation == TypeAnnotationCode.PG_JSONB


async def test_parameter_outside_values_is_declared_once_before_the_rows(
    engine: AsyncEngine, backend: Backend
) -> None:
    # The ON CONFLICT assignment binds a parameter that is not part of VALUES.
    statement = (
        pg_insert(typed)
        .on_conflict_do_update(index_elements=[typed.c.id], set_={"doc": {"upsert": True}})
        .returning(typed.c.id)
    )
    async with engine.begin() as conn:
        result = await conn.execute(statement, [row(1), row(2)])
        assert result.scalars().all() == [1, 2]

    sql, params, declared = backend.txn.statements[0]
    assert set(params) == set(declared) == {f"p{index}" for index in range(1, COLUMNS * 2 + 2)}
    # Positions line up with the values: the JSONB assignment, wherever it
    # sits, keeps its JSONB annotation, and the keys keep INT64.
    for name, value in params.items():
        spanner_type = declared[name]
        if isinstance(value, str) and value.startswith("{"):
            assert spanner_type.type_annotation == TypeAnnotationCode.PG_JSONB, (sql, name)
        elif isinstance(value, int):
            assert spanner_type.code == TypeCode.INT64, (sql, name)
