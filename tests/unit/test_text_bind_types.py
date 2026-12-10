"""The typed binds of a ``text()`` statement reach Spanner with their declared type.

SQLAlchemy does not call ``setinputsizes`` for a plain-text statement, even when a
``bindparam()`` has a type, so the cursor used to infer the type from the Python
value: a serialized ``JSON`` became a ``STRING`` and a ``FLOAT32`` vector an
``ARRAY<FLOAT64>``. The dialect now declares the types that are known and still
infers the ones that are not. These tests run real statements through the
dialect against a recording backend, without the emulator, and fail when a
SQLAlchemy upgrade changes the private method the fix wraps.
"""

from types import SimpleNamespace

import pytest
from google.cloud.spanner_v1 import TypeCode
from sqlalchemy import JSON, BigInteger, String, bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from aiospanner import Column as ResultColumn
from aiospanner import ResultSet
from aiospanner.sqlalchemy import ARRAY, FLOAT32, Vector

URL = "spanner+aiospanner:///projects/p/instances/i/databases/d"
PG_URL = f"{URL}?dialect=postgresql"


class Transaction:
    """Records each statement with its parameters and declared types."""

    has_writes = False
    transaction_id = None

    def __init__(self) -> None:
        self.statements: list[tuple[str, dict, dict]] = []

    def record(self, sql, params, param_types) -> None:
        self.statements.append((sql, dict(params or {}), dict(param_types or {})))

    async def execute_sql(self, sql, params=None, param_types=None, *, request_tag=None):
        self.record(sql, params, param_types)
        return ResultSet(columns=[ResultColumn("c", None)], rows=[(1,)], row_count=1)

    async def execute_update(self, sql, params=None, param_types=None, *, request_tag=None):
        self.record(sql, params, param_types)
        return 1

    async def batch_update(self, statements) -> list[int]:
        for statement in statements:
            self.record(statement.sql, statement.params, statement.param_types)
        return [1] * len(statements)

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class Backend:
    def __init__(self, database_dialect: str) -> None:
        self.database_dialect = database_dialect
        # The DB-API connection reads the dialect from the backend's config.
        self.config = SimpleNamespace(
            dialect="postgresql" if database_dialect == "POSTGRESQL" else "googlesql"
        )
        self.txn = Transaction()

    async def execute_query(self, sql, params=None, param_types=None, options=None):
        return ResultSet(
            columns=[ResultColumn("option_value", None)],
            rows=[(self.database_dialect,)],
            row_count=1,
        )

    async def begin(self, options=None, *, retry_of=None) -> Transaction:
        return self.txn

    async def run_in_transaction(self, fn, options=None, *, timeout=None):
        return await fn(self.txn)


@pytest.fixture
def backend() -> Backend:
    return Backend("GOOGLE_STANDARD_SQL")


@pytest.fixture
async def engine(backend: Backend):
    engine = create_async_engine(URL, connect_args={"backend": backend}, poolclass=NullPool)
    yield engine
    await engine.dispose()


def declared(backend: Backend) -> dict:
    """The types the last statement declared to the backend.

    A parameter that is not here carries no declared type; the backend infers
    its type from the value, as it always did.
    """
    return backend.txn.statements[-1][2]


async def test_a_typed_json_bind_is_declared_json(engine: AsyncEngine, backend: Backend) -> None:
    statement = text("SELECT :doc AS doc").bindparams(bindparam("doc", type_=JSON))
    async with engine.begin() as conn:
        await conn.execute(statement, {"doc": {"a": 1}})

    assert declared(backend)["doc"].code == TypeCode.JSON


async def test_a_float32_vector_bind_is_declared_float32(
    engine: AsyncEngine, backend: Backend
) -> None:
    statement = text("SELECT :v AS v").bindparams(bindparam("v", type_=Vector(2)))
    async with engine.begin() as conn:
        await conn.execute(statement, {"v": [1.0, 0.0]})

    vector = declared(backend)["v"]
    assert vector.code == TypeCode.ARRAY
    assert vector.array_element_type.code == TypeCode.FLOAT32


async def test_scalar_types_are_declared(engine: AsyncEngine, backend: Backend) -> None:
    statement = text("SELECT :n, :s, :a").bindparams(
        bindparam("n", type_=BigInteger),
        bindparam("s", type_=String(10)),
        bindparam("a", type_=ARRAY(FLOAT32)),
    )
    async with engine.begin() as conn:
        await conn.execute(statement, {"n": 1, "s": "x", "a": [1.0]})

    types = declared(backend)
    assert types["n"].code == TypeCode.INT64
    assert types["s"].code == TypeCode.STRING
    assert types["a"].array_element_type.code == TypeCode.FLOAT32


async def test_untyped_binds_declare_nothing_and_stay_inferred(
    engine: AsyncEngine, backend: Backend
) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("SELECT :n, :f, :s, :xs"), {"n": 1, "f": 1.5, "s": "x", "xs": [1.0, 2.0]}
        )

    assert declared(backend) == {}  # the backend infers INT64, FLOAT64, STRING and ARRAY
    assert backend.txn.statements[-1][1] == {"n": 1, "f": 1.5, "s": "x", "xs": [1.0, 2.0]}


async def test_a_bind_typed_by_its_value_keeps_the_type_the_value_gives(
    engine: AsyncEngine, backend: Backend
) -> None:
    # bindparam("n", 1) is an Integer: declared as INT64, which inference also gives.
    async with engine.begin() as conn:
        await conn.execute(text("SELECT :n").bindparams(n=1))

    assert declared(backend)["n"].code == TypeCode.INT64


async def test_typed_and_untyped_binds_mix_in_one_statement(
    engine: AsyncEngine, backend: Backend
) -> None:
    statement = text("SELECT :doc, :n").bindparams(bindparam("doc", type_=JSON))
    async with engine.begin() as conn:
        await conn.execute(statement, {"doc": {"a": 1}, "n": 7})

    types = declared(backend)
    assert set(types) == {"doc"}  # n stays untyped, so the backend infers it
    assert types["doc"].code == TypeCode.JSON


async def test_a_typed_bind_of_an_insert_in_executemany_is_declared(
    engine: AsyncEngine, backend: Backend
) -> None:
    statement = text("INSERT INTO docs (id, doc) VALUES (:id, :doc)").bindparams(
        bindparam("doc", type_=JSON)
    )
    async with engine.begin() as conn:
        await conn.execute(statement, [{"id": 1, "doc": {"a": 1}}, {"id": 2, "doc": {"a": 2}}])

    assert len(backend.txn.statements) == 2
    for _, _, types in backend.txn.statements:
        assert set(types) == {"doc"}
        assert types["doc"].code == TypeCode.JSON


async def test_exec_driver_sql_declares_nothing(engine: AsyncEngine, backend: Backend) -> None:
    async with engine.begin() as conn:
        await conn.exec_driver_sql("SELECT @n, @xs", {"n": 1, "xs": [1.0]})

    assert declared(backend) == {}


async def test_a_statement_without_binds_declares_nothing(
    engine: AsyncEngine, backend: Backend
) -> None:
    async with engine.begin() as conn:
        await conn.execute(text("SELECT 1"))

    assert backend.txn.statements == [("SELECT 1", {}, {})]


async def test_postgresql_text_binds_are_declared_under_their_numbered_names() -> None:
    backend = Backend("POSTGRESQL")
    engine = create_async_engine(PG_URL, connect_args={"backend": backend}, poolclass=NullPool)
    try:
        statement = text("SELECT :v, :n").bindparams(bindparam("v", type_=Vector(2)))
        async with engine.begin() as conn:
            await conn.execute(statement, {"v": [1.0, 0.0], "n": 3})
    finally:
        await engine.dispose()

    sql, params, types = backend.txn.statements[-1]
    assert sql == "SELECT $1, $2"
    assert set(params) == {"p1", "p2"}
    assert set(types) == {"p1"}  # p2 is untyped
    assert types["p1"].array_element_type.code == TypeCode.FLOAT32
