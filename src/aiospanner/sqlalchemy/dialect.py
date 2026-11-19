"""The ``spanner+aiospanner`` SQLAlchemy dialect.

URL format::

    spanner+aiospanner:///projects/<project>/instances/<instance>/databases/<database>

Query string options: ``backend`` (``native`` or ``threaded``), ``emulator_host``,
``database_role`` and ``max_workers``; any other key is an error. The remaining
:class:`aiospanner.DatabaseConfig` fields go in ``connect_args``, for example
``connect_args={"credentials": credentials}``. Pass
``connect_args={"backend": backend}`` to share the backend of an
:class:`aiospanner.Database` instead of configuring a new one.

Connection execution options, reset when the connection returns to the pool:

- ``isolation_level``: ``"SERIALIZABLE"`` (default), ``"REPEATABLE READ"`` or
  ``"AUTOCOMMIT"``.
- ``read_only``: run the transaction as a read-only snapshot.
- ``staleness``: a :class:`aiospanner.ReadOptions` or a dict of its staleness
  fields, for read-only transactions and autocommit reads.
- ``request_priority``: ``"low"``, ``"medium"`` or ``"high"``.
- ``transaction_tag``: tag for the read-write transactions of the connection.
- ``retry_of``: the ``transaction_id`` of an aborted transaction that the next
  read-write transaction of the connection retries.
  :func:`aiospanner.sqlalchemy.run_transaction` sets it for you.

Statement execution options: ``request_tag``, and ``single_use_read`` to run a
query in its own strong read-only transaction even inside a read-write
transaction (reflection uses it, because Spanner does not allow
``INFORMATION_SCHEMA`` queries in read-write transactions).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import exc, pool, util
from sqlalchemy.connectors.asyncio import (
    AsyncAdapt_dbapi_connection,
    AsyncAdapt_dbapi_cursor,
    AsyncAdapt_dbapi_module,
    AsyncAdapt_terminate,
)
from sqlalchemy.engine import characteristics, default, interfaces
from sqlalchemy.engine.url import URL
from sqlalchemy.schema import ForeignKeyConstraint, Index, Table
from sqlalchemy.sql import schema
from sqlalchemy.util.concurrency import await_

from aiospanner import dbapi as aiospanner_dbapi
from aiospanner.config import DatabaseConfig, DatabasePath
from aiospanner.dbapi import StatementKind
from aiospanner.sqlalchemy import types as spanner_types
from aiospanner.sqlalchemy.compiler import (
    SpannerDDLCompiler,
    SpannerIdentifierPreparer,
    SpannerSQLCompiler,
    SpannerTypeCompiler,
)
from aiospanner.sqlalchemy.reflection import SpannerReflectionMixin

__all__ = ["SpannerDialect"]

_URL_OPTIONS = frozenset({"backend", "emulator_host", "database_role", "max_workers"})

_ISOLATION_LEVELS = {
    "SERIALIZABLE": "serializable",
    "REPEATABLE READ": "repeatable_read",
}


class AsyncAdaptSpannerCursor(AsyncAdapt_dbapi_cursor):
    """SQLAlchemy cursor adapter that forwards Spanner statement attributes."""

    __slots__ = ()

    @property
    def request_tag(self) -> str | None:
        return self._cursor.request_tag  # type: ignore[attr-defined,no-any-return]

    @request_tag.setter
    def request_tag(self, value: str | None) -> None:
        self._cursor.request_tag = value  # type: ignore[attr-defined]

    @property
    def single_use_read(self) -> bool:
        return self._cursor.single_use_read  # type: ignore[attr-defined,no-any-return]

    @single_use_read.setter
    def single_use_read(self, value: bool) -> None:
        self._cursor.single_use_read = value  # type: ignore[attr-defined]

    @property
    def statement_kind(self) -> StatementKind | None:
        return self._cursor.statement_kind  # type: ignore[attr-defined,no-any-return]

    @statement_kind.setter
    def statement_kind(self, value: StatementKind | None) -> None:
        self._cursor.statement_kind = value  # type: ignore[attr-defined]


class AsyncAdaptSpannerConnection(AsyncAdapt_terminate, AsyncAdapt_dbapi_connection):
    """SQLAlchemy connection adapter for :class:`aiospanner.dbapi.AsyncConnection`."""

    __slots__ = ()
    _cursor_cls = AsyncAdaptSpannerCursor
    _ss_cursor_cls = AsyncAdaptSpannerCursor

    def _attr(name: str) -> Any:
        def getter(self: AsyncAdaptSpannerConnection) -> Any:
            return getattr(self._connection, name)

        def setter(self: AsyncAdaptSpannerConnection, value: Any) -> None:
            setattr(self._connection, name, value)

        return property(getter, setter)

    autocommit = _attr("autocommit")
    read_only = _attr("read_only")
    staleness = _attr("staleness")
    request_priority = _attr("request_priority")
    transaction_tag = _attr("transaction_tag")
    retry_of = _attr("retry_of")
    isolation_level = _attr("isolation_level")
    autocommit_dml_mode = _attr("autocommit_dml_mode")
    del _attr

    @property
    def in_transaction(self) -> bool:
        return bool(self._connection.in_transaction)

    def flush_ddl(self) -> None:
        await_(self._connection.flush_ddl())

    async def _terminate_graceful_close(self) -> None:
        await self._connection.close()

    def _terminate_force_close(self) -> None:
        self._connection.terminate()


class AsyncAdaptSpannerDbapi(AsyncAdapt_dbapi_module):
    """SQLAlchemy view of :mod:`aiospanner.dbapi` as a synchronous DB-API module."""

    def __init__(self) -> None:
        super().__init__(aiospanner_dbapi, dbapi_module=aiospanner_dbapi)
        for name in (
            "Error",
            "Warning",
            "InterfaceError",
            "DatabaseError",
            "DataError",
            "OperationalError",
            "IntegrityError",
            "InternalError",
            "ProgrammingError",
            "NotSupportedError",
            "STRING",
            "BINARY",
            "NUMBER",
            "DATETIME",
            "ROWID",
        ):
            setattr(self, name, getattr(aiospanner_dbapi, name))
        self.paramstyle = "named"
        self.apilevel = "2.0"
        self.threadsafety = 1
        self.Binary = bytes

    def connect(self, *args: Any, **kwargs: Any) -> AsyncAdaptSpannerConnection:
        """Open a DB-API connection from inside SQLAlchemy's greenlet."""
        return await_(
            AsyncAdaptSpannerConnection.create(
                self,
                aiospanner_dbapi.connect(*args, **kwargs),  # type: ignore[arg-type]
            )
        )


class _ConnectionAttribute(characteristics.ConnectionCharacteristic):
    """A connection setting applied for the life of a SQLAlchemy connection."""

    transactional = True

    def __init__(self, attribute: str, default_value: Any) -> None:
        self.attribute = attribute
        self.default_value = default_value

    def reset_characteristic(self, dialect: Any, dbapi_conn: Any) -> None:
        setattr(dbapi_conn, self.attribute, self.default_value)

    def set_characteristic(self, dialect: Any, dbapi_conn: Any, value: Any) -> None:
        setattr(dbapi_conn, self.attribute, value)

    def get_characteristic(self, dialect: Any, dbapi_conn: Any) -> Any:
        return getattr(dbapi_conn, self.attribute)


class SpannerExecutionContext(default.DefaultExecutionContext):
    """Passes the statement kind and request tag to the DB-API cursor."""

    def pre_exec(self) -> None:
        cursor: Any = self.cursor
        tag = self.execution_options.get("request_tag")
        if tag:
            cursor.request_tag = tag
        if self.execution_options.get("single_use_read"):
            cursor.single_use_read = True
        if self.isddl:
            cursor.statement_kind = StatementKind.DDL
        elif self.isinsert or self.isupdate or self.isdelete:
            returning = self.compiled is not None and bool(
                getattr(self.compiled, "effective_returning", None)
            )
            cursor.statement_kind = StatementKind.DML_RETURNING if returning else StatementKind.DML
        elif self.compiled is not None and not self.is_text:
            cursor.statement_kind = StatementKind.QUERY

    def fire_sequence(self, seq: Any, type_: Any) -> Any:
        return self._execute_scalar(
            "SELECT GET_NEXT_SEQUENCE_VALUE(SEQUENCE "
            f"{self.identifier_preparer.format_sequence(seq)})",
            type_,
        )


class SpannerDialect(SpannerReflectionMixin, default.DefaultDialect):
    """SQLAlchemy 2.1 asyncio dialect for Cloud Spanner (GoogleSQL)."""

    name = "spanner"
    driver = "aiospanner"
    is_async = True
    supports_statement_cache = True

    paramstyle = "named"
    default_paramstyle = "named"
    bind_typing = interfaces.BindTyping.SETINPUTSIZES

    statement_compiler = SpannerSQLCompiler
    ddl_compiler = SpannerDDLCompiler
    type_compiler_cls = SpannerTypeCompiler
    preparer = SpannerIdentifierPreparer
    execution_ctx_cls = SpannerExecutionContext
    colspecs = spanner_types.colspecs

    max_identifier_length = 128
    default_schema_name = ""
    supports_schemas = False
    requires_name_normalize = False

    supports_alter = True
    supports_comments = False
    inline_comments = False
    supports_default_values = False
    supports_default_metavalue = False
    supports_empty_insert = False
    supports_multivalues_insert = True
    use_insertmanyvalues = True
    insertmanyvalues_max_parameters = 950
    supports_native_boolean = True
    supports_native_decimal = True
    supports_native_enum = False
    supports_native_uuid = True
    supports_native_json_serialization = False
    supports_native_json_deserialization = True
    supports_sequences = True
    sequences_optional = False
    supports_identity_columns = True
    supports_server_side_cursors = False
    supports_sane_rowcount = True
    supports_sane_multi_rowcount = True
    supports_simple_order_by_label = True
    insert_returning = True
    update_returning = True
    delete_returning = True
    insert_executemany_returning = True
    insert_executemany_returning_sort_by_parameter_order = True
    postfetch_lastrowid = False
    div_is_floordiv = False
    tuple_in_values = False

    construct_arguments = [  # noqa: RUF012 - SQLAlchemy reads it as a class attribute
        (
            Table,
            {
                "interleave_in": None,
                "interleave_on_delete_cascade": False,
                "row_deletion_policy": None,
            },
        ),
        (
            Index,
            {
                "storing": None,
                "null_filtered": False,
                "interleave_in": None,
                "vector": False,
                "distance_type": None,
                "tree_depth": None,
                "num_leaves": None,
                "num_branches": None,
                "disable_search": None,
                "null_filtered_columns": None,
            },
        ),
        (schema.Column, {"allow_commit_timestamp": False}),
        (ForeignKeyConstraint, {"not_enforced": False}),
    ]

    connection_characteristics = util.immutabledict(
        {
            **default.DefaultDialect.connection_characteristics,
            "read_only": _ConnectionAttribute("read_only", False),
            "staleness": _ConnectionAttribute("staleness", None),
            "request_priority": _ConnectionAttribute("request_priority", None),
            "transaction_tag": _ConnectionAttribute("transaction_tag", None),
            "retry_of": _ConnectionAttribute("retry_of", None),
            "autocommit_dml_mode": _ConnectionAttribute("autocommit_dml_mode", "transactional"),
        }
    )

    @classmethod
    def import_dbapi(cls) -> AsyncAdaptSpannerDbapi:
        """Return the adapted async DB-API module."""
        return AsyncAdaptSpannerDbapi()

    @classmethod
    def get_pool_class(cls, url: URL) -> type[pool.Pool]:
        """Use the asyncio-aware queue pool."""
        return pool.AsyncAdaptedQueuePool

    def create_connect_args(self, url: URL) -> tuple[list[Any], dict[str, Any]]:
        """Turn the URL into :func:`aiospanner.dbapi.connect` arguments.

        Raises:
            sqlalchemy.exc.ArgumentError: If the database path is missing or invalid.
        """
        if not url.database:
            raise exc.ArgumentError(
                "the URL needs a database path: "
                "spanner+aiospanner:///projects/<p>/instances/<i>/databases/<d>"
            )
        query: Mapping[str, Any] = url.query
        unknown = sorted(set(query) - _URL_OPTIONS)
        if unknown:
            raise exc.ArgumentError(
                f"unknown URL options {unknown}; expected any of {sorted(_URL_OPTIONS)}. "
                "Pass other DatabaseConfig fields, such as credentials, in connect_args"
            )
        options: dict[str, Any] = {
            name: query[name] for name in ("emulator_host", "database_role") if name in query
        }
        try:
            if "max_workers" in query:
                options["max_workers"] = int(query["max_workers"])
            config = DatabaseConfig.from_path(
                DatabasePath.parse(url.database),
                backend=query.get("backend", "native"),
                **options,
            )
        except ValueError as error:
            raise exc.ArgumentError(str(error)) from error
        return [], {"config": config}

    def connect(self, *cargs: Any, **cparams: Any) -> Any:
        """Connect, preferring a shared ``backend`` from ``connect_args``."""
        if "backend" in cparams and not isinstance(cparams["backend"], str):
            cparams.pop("config", None)
        return self.loaded_dbapi.connect(*cargs, **cparams)

    def get_driver_connection(self, connection: Any) -> Any:
        """Return the :class:`aiospanner.dbapi.AsyncConnection` behind an adapted connection."""
        return connection._connection

    def do_set_input_sizes(self, cursor: Any, list_of_tuples: Any, context: Any) -> None:
        """Pass the Spanner type of every parameter to the cursor."""
        cursor.setinputsizes({key: dbtype for key, dbtype, _ in list_of_tuples})

    def get_isolation_level_values(self, dbapi_conn: Any) -> list[str]:
        """``SERIALIZABLE``, ``REPEATABLE READ`` and ``AUTOCOMMIT``."""
        return ["SERIALIZABLE", "REPEATABLE READ", "AUTOCOMMIT"]

    def set_isolation_level(self, dbapi_connection: Any, level: str) -> None:
        """Switch between autocommit and transactional isolation levels."""
        if level == "AUTOCOMMIT":
            dbapi_connection.autocommit = True
            return
        dbapi_connection.autocommit = False
        dbapi_connection.isolation_level = _ISOLATION_LEVELS[level]

    def get_isolation_level(self, dbapi_connection: Any) -> str:
        """Return the current isolation level."""
        if dbapi_connection.autocommit:
            return "AUTOCOMMIT"
        if dbapi_connection.isolation_level == "repeatable_read":
            return "REPEATABLE READ"
        return "SERIALIZABLE"

    def get_default_isolation_level(self, dbapi_conn: Any) -> str:
        """Spanner's default is ``SERIALIZABLE``."""
        return "SERIALIZABLE"

    def _get_server_version_info(self, connection: Any) -> tuple[int, ...]:
        return ()

    def _get_default_schema_name(self, connection: Any) -> str:
        return ""

    def do_ping(self, dbapi_connection: Any) -> bool:
        """Run ``SELECT 1`` in autocommit mode so the ping never opens a transaction."""
        previous = dbapi_connection.autocommit
        busy = dbapi_connection.in_transaction
        if not busy:
            dbapi_connection.autocommit = True
        try:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("SELECT 1")
                cursor.fetchall()
            finally:
                cursor.close()
        finally:
            if not busy:
                dbapi_connection.autocommit = previous
        return True

    def is_disconnect(self, e: Exception, connection: Any, cursor: Any) -> bool:
        """Spanner calls are stateless gRPC requests; errors never invalidate a connection."""
        return False
