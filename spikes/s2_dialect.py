"""Spike 2: minimal async SQLAlchemy dialect over the native AsyncClient.

Validates: is_async dialect wiring, ``@name`` binds, typed parameters through
``BindTyping.SETINPUTSIZES``, ORM round trip, THEN RETURN, and reflection over
INFORMATION_SCHEMA from ``run_sync``. Throwaway code.
"""

from __future__ import annotations

import asyncio
import collections
import os
import re
import uuid
from typing import Any

os.environ.setdefault("SPANNER_EMULATOR_HOST", "localhost:19010")

from google.api_core import exceptions as gexc  # noqa: E402
from google.cloud.spanner_v1 import AsyncClient, param_types  # noqa: E402
from google.cloud.spanner_v1._async.database_sessions_manager import TransactionType  # noqa: E402
from sqlalchemy import (  # noqa: E402
    BigInteger, Boolean, Column, Integer, MetaData, String, Table, Uuid, inspect, insert, select, text, types,
)
from sqlalchemy.connectors.asyncio import (  # noqa: E402
    AsyncAdapt_dbapi_connection, AsyncAdapt_dbapi_cursor, AsyncAdapt_dbapi_module,
)
from sqlalchemy.dialects import registry  # noqa: E402
from sqlalchemy.engine import default, interfaces  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column  # noqa: E402
from sqlalchemy.pool import AsyncAdaptedQueuePool  # noqa: E402
from sqlalchemy.sql import compiler  # noqa: E402

SEEN_TYPES: list[dict[str, Any]] = []


# ---------------------------------------------------------------- async DB-API
class Error(Exception): ...
class InterfaceError(Error): ...
class DatabaseError(Error): ...
class OperationalError(DatabaseError): ...
class IntegrityError(DatabaseError): ...
class ProgrammingError(DatabaseError): ...
class NotSupportedError(DatabaseError): ...
class InternalError(DatabaseError): ...
class DataError(DatabaseError): ...
class Warning(Exception): ...  # noqa: A001


_DDL_RE = re.compile(r"^\s*(CREATE|ALTER|DROP|GRANT|REVOKE|RENAME|ANALYZE)\b", re.I)
_DML_RE = re.compile(r"^\s*(INSERT|UPDATE|DELETE)\b", re.I)


class Cursor:
    def __init__(self, conn: Connection) -> None:
        self._conn = conn
        self._types: dict[str, Any] = {}
        self.description = None
        self.rowcount = -1
        self._rows: collections.deque = collections.deque()
        self.arraysize = 1
        self.lastrowid = None

    async def __aenter__(self):
        return self

    async def setinputsizes(self, sizes: dict[str, Any]) -> None:
        self._types = {k: v for k, v in sizes.items() if v is not None}

    async def execute(self, operation: str, parameters: dict[str, Any] | None = None) -> None:
        params = dict(parameters or {})
        types_ = self._types
        self._types = {}
        SEEN_TYPES.append({"sql": operation[:60], "types": {k: str(v.code) for k, v in types_.items()}})
        self.description, self.rowcount, self._rows = None, -1, collections.deque()
        if _DDL_RE.match(operation):
            await self._conn._ddl([operation])
            return
        is_dml = bool(_DML_RE.match(operation))
        returning = is_dml and re.search(r"\bTHEN\s+RETURN\b", operation, re.I)
        txn = await self._conn._txn()
        if txn is None:  # autocommit read
            async with self._conn._db.snapshot() as snap:
                rs = await snap.execute_sql(operation, params=params or None, param_types=types_ or None)
                rows = [tuple(r) async for r in rs]
                self._set_rows(rs, rows)
            return
        if is_dml and not returning:
            self.rowcount = await txn.execute_update(operation, params=params or None, param_types=types_ or None)
            return
        rs = await txn.execute_sql(operation, params=params or None, param_types=types_ or None)
        rows = [tuple(r) async for r in rs]
        self._set_rows(rs, rows)
        if returning:
            self.rowcount = len(rows)

    def _set_rows(self, rs, rows) -> None:
        self.description = [(f.name, f.type_.code, None, None, None, None, None) for f in rs.fields]
        self._rows = collections.deque(rows)
        self.rowcount = len(rows)

    async def executemany(self, operation: str, seq_of_parameters) -> None:
        for p in seq_of_parameters:
            await self.execute(operation, p)

    async def fetchone(self):
        return self._rows.popleft() if self._rows else None

    async def fetchmany(self, size=None):
        size = size or self.arraysize
        return [self._rows.popleft() for _ in range(min(size, len(self._rows)))]

    async def fetchall(self):
        rows = list(self._rows)
        self._rows.clear()
        return rows

    async def close(self) -> None:
        self._rows.clear()

    async def nextset(self):
        return None


class Connection:
    def __init__(self, db) -> None:
        self._db = db
        self.autocommit = False
        self._session = None
        self._tx = None
        self._pending_ddl: list[str] = []

    def cursor(self) -> Cursor:
        return Cursor(self)

    async def _txn(self):
        if self.autocommit:
            return None
        if self._tx is None:
            self._session = await self._db.sessions_manager.get_session(TransactionType.READ_WRITE)
            self._tx = self._session.transaction()
        return self._tx

    async def _ddl(self, stmts: list[str]) -> None:
        op = await self._db.update_ddl(stmts)
        await op.result()

    async def commit(self) -> None:
        if self._tx is not None:
            try:
                await self._tx.commit()
            except gexc.Aborted as exc:
                raise OperationalError(str(exc)) from exc
            finally:
                await self._release()

    async def rollback(self) -> None:
        if self._tx is not None:
            try:
                if not (self._tx.committed or self._tx.rolled_back):
                    await self._tx.rollback()
            finally:
                await self._release()

    async def _release(self) -> None:
        if self._session is not None:
            await self._db.sessions_manager.put_session(self._session)
        self._session, self._tx = None, None

    async def close(self) -> None:
        await self.rollback()


_DATABASES: dict[str, Any] = {}


async def connect(project: str, instance: str, database: str) -> Connection:
    key = f"{project}/{instance}/{database}"
    if key not in _DATABASES:
        client = AsyncClient(project=project)
        _DATABASES[key] = await client.instance(instance).database(database)
    return Connection(_DATABASES[key])


class _DbapiModule:
    paramstyle = "named"
    apilevel = "2.0"
    threadsafety = 1
    Error, InterfaceError, DatabaseError, OperationalError = Error, InterfaceError, DatabaseError, OperationalError
    IntegrityError, ProgrammingError, NotSupportedError = IntegrityError, ProgrammingError, NotSupportedError
    InternalError, DataError, Warning = InternalError, DataError, Warning
    connect = staticmethod(connect)


# ---------------------------------------------------------------- SQLAlchemy adapter
class AdaptCursor(AsyncAdapt_dbapi_cursor):
    __slots__ = ()


class AdaptConnection(AsyncAdapt_dbapi_connection):
    __slots__ = ()
    _cursor_cls = AdaptCursor

    @property
    def autocommit(self):
        return self._connection.autocommit

    @autocommit.setter
    def autocommit(self, value):
        self._connection.autocommit = value


class AdaptModule(AsyncAdapt_dbapi_module):
    def __init__(self, driver):
        super().__init__(driver)
        for name in ("Error", "InterfaceError", "DatabaseError", "OperationalError", "IntegrityError",
                     "ProgrammingError", "NotSupportedError", "InternalError", "DataError", "Warning"):
            setattr(self, name, getattr(driver, name))
        self.paramstyle = "named"

    def connect(self, *args, **kw):
        from sqlalchemy.util.concurrency import await_
        return await_(AdaptConnection.create(self, self.driver.connect(*args, **kw)))


# ---------------------------------------------------------------- types
class _Int(types.BigInteger):
    def get_dbapi_type(self, dbapi):
        return param_types.INT64


class _Str(types.String):
    def get_dbapi_type(self, dbapi):
        return param_types.STRING


class _Bool(types.Boolean):
    def get_dbapi_type(self, dbapi):
        return param_types.BOOL


class _Uuid(types.Uuid):
    def get_dbapi_type(self, dbapi):
        return param_types.UUID


class TypeCompiler(compiler.GenericTypeCompiler):
    def visit_INTEGER(self, type_, **kw):
        return "INT64"

    visit_BIGINT = visit_SMALLINT = visit_INTEGER

    def visit_VARCHAR(self, type_, **kw):
        return f"STRING({type_.length or 'MAX'})"

    visit_unicode = visit_string = visit_VARCHAR

    def visit_BOOLEAN(self, type_, **kw):
        return "BOOL"

    def visit_uuid(self, type_, **kw):
        return "UUID"


class SQLCompiler(compiler.SQLCompiler):
    # SQLAlchemy assigns these in __init__; the data descriptors keep "@name".
    bindtemplate = property(lambda self: "@%(name)s", lambda self, v: None)
    compilation_bindtemplate = property(lambda self: "@%(name)s", lambda self, v: None)

    def returning_clause(self, stmt, returning_cols, *, populate_result_map, **kw):
        cols = [self._label_returning_column(stmt, c, populate_result_map, **kw) for c in returning_cols]
        return "THEN RETURN " + ", ".join(cols)


class DDLCompiler(compiler.DDLCompiler):
    def visit_create_table(self, create, **kw):
        table = create.element
        cols = ",\n\t".join(self.process(c, **kw) for c in create.columns)
        pk = ", ".join(self.preparer.quote(c.name) for c in table.primary_key.columns)
        return f"\nCREATE TABLE {self.preparer.format_table(table)} (\n\t{cols}\n) PRIMARY KEY ({pk})"

    def visit_primary_key_constraint(self, constraint, **kw):
        return None


class Preparer(compiler.IdentifierPreparer):
    def __init__(self, dialect):
        super().__init__(dialect, initial_quote="`")


class ExecutionContext(default.DefaultExecutionContext):
    pass


class SpannerDialect(default.DefaultDialect):
    name = "spanner"
    driver = "aiospanner"
    is_async = True
    supports_statement_cache = True
    paramstyle = "named"
    bind_typing = interfaces.BindTyping.SETINPUTSIZES
    supports_native_boolean = True
    supports_native_uuid = True
    insert_returning = update_returning = delete_returning = True
    postfetch_lastrowid = False
    statement_compiler = SQLCompiler
    ddl_compiler = DDLCompiler
    type_compiler_cls = TypeCompiler
    preparer = Preparer
    execution_ctx_cls = ExecutionContext
    default_schema_name = ""
    colspecs = {types.Integer: _Int, types.BigInteger: _Int, types.String: _Str,
                types.Boolean: _Bool, types.Uuid: _Uuid}

    @classmethod
    def import_dbapi(cls):
        return AdaptModule(_DbapiModule)

    @classmethod
    def get_pool_class(cls, url):
        return AsyncAdaptedQueuePool

    def create_connect_args(self, url):
        m = re.match(r"projects/([^/]+)/instances/([^/]+)/databases/([^/?]+)", url.database or "")
        project, instance, database = m.groups()
        return [], {"project": project, "instance": instance, "database": database}

    def do_set_input_sizes(self, cursor, list_of_tuples, context):
        cursor.setinputsizes({key: dbtype for key, dbtype, _ in list_of_tuples})

    def _get_server_version_info(self, connection):
        return (0, 0)

    def _get_default_schema_name(self, connection):
        return ""

    def do_rollback(self, dbapi_connection):
        dbapi_connection.rollback()

    def get_isolation_level(self, dbapi_connection):
        return "SERIALIZABLE"

    def has_table(self, connection, table_name, schema=None, **kw):
        q = text("SELECT 1 FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = '' AND TABLE_NAME = :t")
        return connection.execute(q, {"t": table_name}).first() is not None

    def get_columns(self, connection, table_name, schema=None, **kw):
        q = text("SELECT COLUMN_NAME, SPANNER_TYPE, IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
                 "WHERE TABLE_SCHEMA = '' AND TABLE_NAME = :t ORDER BY ORDINAL_POSITION")
        rows = connection.execute(q, {"t": table_name}).all()
        return [{"name": r[0], "type": types.NullType(), "nullable": r[2] == "YES", "default": None,
                 "spanner_type": r[1]} for r in rows]

    def get_pk_constraint(self, connection, table_name, schema=None, **kw):
        q = text("SELECT tc.CONSTRAINT_NAME, kcu.COLUMN_NAME FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS tc "
                 "JOIN INFORMATION_SCHEMA.KEY_COLUMN_USAGE kcu USING (CONSTRAINT_CATALOG, CONSTRAINT_SCHEMA, CONSTRAINT_NAME) "
                 "WHERE tc.TABLE_NAME = :t AND tc.CONSTRAINT_TYPE = 'PRIMARY KEY' ORDER BY kcu.ORDINAL_POSITION")
        rows = connection.execute(q, {"t": table_name}).all()
        return {"name": rows[0][0] if rows else None, "constrained_columns": [r[1] for r in rows]}


registry.register("spanner.aiospanner", __name__, "SpannerDialect")


# ---------------------------------------------------------------- the checks
class Base(DeclarativeBase):
    pass


class Author(Base):
    __tablename__ = "authors"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=False)
    uid: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    name: Mapped[str | None] = mapped_column(String(100))
    active: Mapped[bool | None] = mapped_column(Boolean)


async def main() -> None:
    project, instance, dbname = "spike-project", "spike-instance", f"db{uuid.uuid4().hex[:8]}"
    client = AsyncClient(project=project)
    db = await client.instance(instance).database(dbname)
    await (await db.create()).result()

    engine = create_async_engine(f"spanner+aiospanner:///projects/{project}/instances/{instance}/databases/{dbname}")

    async def step(name, coro):
        try:
            print(f"[OK]   {name}: {repr(await coro)[:300]}")
        except Exception as exc:  # noqa: BLE001
            print(f"[FAIL] {name}: {type(exc).__name__}: {str(exc).splitlines()[0][:300]}")

    async def ddl():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        return "created"

    await step("create_all through run_sync (DDL path)", ddl())

    async def core_insert():
        async with engine.begin() as conn:
            res = await conn.execute(insert(Author).values(id=1, uid=uuid.uuid4(), name="ana", active=True)
                                     .returning(Author.id, Author.uid))
            return res.all()

    await step("Core INSERT ... RETURNING with typed params", core_insert())

    async def orm_roundtrip():
        async with AsyncSession(engine) as session:
            session.add_all([Author(id=2, name="bo", active=None), Author(id=3, name=None, uid=None)])
            await session.commit()
            rows = (await session.scalars(select(Author).where(Author.id >= 2).order_by(Author.id))).all()
            return [(a.id, a.name, a.active) for a in rows]

    await step("ORM add_all/commit/select with NULL typed params", orm_roundtrip())

    async def reflect():
        async with engine.connect() as conn:
            def _do(sync_conn):
                insp = inspect(sync_conn)
                return {"has": insp.has_table("authors"), "cols": [c["name"] for c in insp.get_columns("authors")],
                        "pk": insp.get_pk_constraint("authors")}
            return await conn.run_sync(_do)

    await step("reflection over INFORMATION_SCHEMA via run_sync", reflect())

    async def reflect_table():
        md = MetaData()
        async with engine.connect() as conn:
            await conn.run_sync(lambda c: Table("authors", md, autoload_with=c))
        return list(md.tables["authors"].c.keys())

    await step("Table(autoload_with=...)", reflect_table())

    await engine.dispose()
    await db.drop()
    print("\nTYPES SEEN BY THE CURSOR")
    for t in SEEN_TYPES:
        print(" ", t)


if __name__ == "__main__":
    asyncio.run(main())
