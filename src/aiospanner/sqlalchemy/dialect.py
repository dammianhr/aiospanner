"""The ``spanner+aiospanner`` SQLAlchemy dialect.

URL format::

    spanner+aiospanner:///projects/<project>/instances/<instance>/databases/<database>

Query string options: ``backend`` (``native`` or ``threaded``), ``emulator_host``,
``database_role``, ``max_workers`` and ``dialect`` (``googlesql``, the default, or
``postgresql`` for a database created with the PostgreSQL interface; see
:mod:`aiospanner.sqlalchemy.postgresql`); any other key is an error. The remaining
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
- ``replay_commit``: run the DML of the first transaction after DDL again, once,
  when Cloud Spanner aborts its commit (default ``True``).
  :func:`aiospanner.sqlalchemy.run_transaction` turns it off: it counts the attempts.

Statement execution options: ``request_tag``, and ``single_use_read`` to run a
query in its own strong read-only transaction even inside a read-write
transaction (reflection uses it, because Spanner does not allow
``INFORMATION_SCHEMA`` queries in read-write transactions).
"""

from __future__ import annotations

import importlib
import importlib.util
import warnings
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import event, exc, pool, util
from sqlalchemy.connectors.asyncio import (
    AsyncAdapt_dbapi_connection,
    AsyncAdapt_dbapi_cursor,
    AsyncAdapt_dbapi_module,
    AsyncAdapt_terminate,
)
from sqlalchemy.engine import characteristics, default, interfaces
from sqlalchemy.engine.url import URL
from sqlalchemy.schema import (
    DropConstraint,
    DropIndex,
    ForeignKeyConstraint,
    Index,
    Table,
    UniqueConstraint,
)
from sqlalchemy.sql import schema
from sqlalchemy.util.concurrency import await_

from aiospanner import dbapi as aiospanner_dbapi
from aiospanner.config import DatabaseConfig, DatabasePath, DialectKind
from aiospanner.dbapi import StatementKind
from aiospanner.sqlalchemy import types as spanner_types
from aiospanner.sqlalchemy.compiler import (
    SpannerDDLCompiler,
    SpannerIdentifierPreparer,
    SpannerSQLCompiler,
    SpannerTypeCompiler,
)
from aiospanner.sqlalchemy.reflection import SpannerReflectionMixin

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection
    from sqlalchemy.engine.interfaces import (
        DBAPICursor,
        ExecutionContext,
        _DBAPIMultiExecuteParams,
        _GenericSetInputSizesType,
    )
    from sqlalchemy.sql.compiler import _InsertManyValuesBatch

__all__ = ["SpannerDialect"]

_URL_OPTIONS = frozenset({"backend", "emulator_host", "database_role", "max_workers", "dialect"})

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
    replay_commit = _attr("replay_commit")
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

    def __init__(self, paramstyle: str = "named") -> None:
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
        self.paramstyle = paramstyle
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

    def apply_statement_state(self, cursor: Any) -> None:
        """Set the statement kind, request tag and read mode on the cursor.

        The cursor clears these attributes when a statement runs, and SQLAlchemy
        runs a multi-row ``INSERT`` as several statements (insertmanyvalues), so
        the dialect applies them again before each one.
        """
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

    def _prepare_set_input_sizes(self) -> list[tuple[str, Any, Any]] | None:
        """Declare the types of the typed binds of a ``text()`` statement too.

        Workaround for SQLAlchemy 2.1 (private API; the dependency is pinned
        below 2.2): the base method returns nothing for a plain-text statement,
        even when a ``bindparam()`` of it has a type, so the cursor inferred
        every type from the Python value. That sends a serialized ``JSON`` as
        ``STRING`` and a ``FLOAT32`` vector as ``ARRAY<FLOAT64>``, which
        ``JSON_TYPE`` and ``COSINE_DISTANCE`` reject. A compiled ``text()`` has
        its binds in ``compiled.binds`` like any other statement, and a bind
        with no type (``NullType``) has no DB-API type, so the cursor still
        infers it. ``exec_driver_sql`` has no compiled statement and keeps
        inferring everything.

        Returns:
            The parameter names, DB-API types and SQLAlchemy types, or ``None``.
        """
        compiled = self.compiled
        if not self.is_text or compiled is None or not getattr(compiled, "isplaintext", False):
            return super()._prepare_set_input_sizes()
        self.is_text = False  # the only thing that makes the base method return None
        try:
            return super()._prepare_set_input_sizes()
        finally:
            self.is_text = True

    def fire_sequence(self, seq: Any, type_: Any) -> Any:
        return self._execute_scalar(
            "SELECT GET_NEXT_SEQUENCE_VALUE(SEQUENCE "
            f"{self.identifier_preparer.format_sequence(seq)})",
            type_,
        )


def _batch_parameter_key(name: str, declared: Mapping[str, Any], batch_size: int) -> str:
    """Return the statement parameter that a parameter of a multi-row batch comes from.

    SQLAlchemy renames the parameters of each VALUES row to ``<key>__<row>``;
    parameters outside VALUES keep their name. A row name wins over a declared
    parameter of the same spelling, as in SQLAlchemy: with columns ``a`` and
    ``a__1``, the parameter ``a__1`` of a two-row batch is row 1 of ``a``, and
    ``a__1__0`` is row 0 of ``a__1``.

    Args:
        name: A parameter name of the batch.
        declared: The declared statement parameters.
        batch_size: The number of rows in the batch.

    Returns:
        The statement parameter name, which may not be declared.
    """
    prefix, _, row = name.rpartition("__")
    if prefix in declared and row.isdecimal() and int(row) < batch_size:
        return prefix
    return name


def is_row_at_a_time(batch: _InsertManyValuesBatch) -> bool:
    """Whether SQLAlchemy sends this batch as the statement with one row's parameters.

    Such a batch executes one of the original parameter sets as it is, so its
    names are the statement's own; a multi-row batch gets a new mapping.
    """
    return len(batch.batch) == 1 and batch.replaced_parameters is batch.batch[0]


def _check_row_name_collisions(
    context: ExecutionContext, parameters: _DBAPIMultiExecuteParams, batch_size: int
) -> None:
    """Refuse a multi-row INSERT in which a row parameter would replace another one.

    SQLAlchemy names row ``i`` of a VALUES parameter ``<key>__<i>``, and also
    makes escaped bound parameter names unique by appending ``__<n>``. When a
    parameter outside VALUES (for example in ``RETURNING``) ends up named like
    a row parameter, SQLAlchemy 2.1 silently overwrites its value with the
    row's, and the statement returns wrong results. This finds that case from
    the compiled VALUES keys and the statement's parameter names.

    Args:
        context: The execution context of the INSERT.
        parameters: The parameter sets, keyed by the names in the SQL.
        batch_size: The number of rows in the batch about to run.

    Raises:
        sqlalchemy.exc.CompileError: On a collision.
    """
    first = parameters[0] if parameters else None
    if not isinstance(first, Mapping):
        return
    compiled: Any = context.compiled
    imv = getattr(compiled, "_insertmanyvalues", None)
    if imv is None:
        return
    escaped: Mapping[str, str] = compiled.escaped_bind_names or {}
    values_keys = {
        escaped.get(key, key) for *_, bind_keys in imv.insert_crud_params for key in bind_keys
    }
    for name in first:
        if name in values_keys:
            continue
        prefix, _, row = name.rpartition("__")
        if prefix in values_keys and row.isdecimal() and int(row) < batch_size:
            original = next((key for key, value in escaped.items() if value == name), name)
            raise exc.CompileError(
                f"the bound parameter {original!r} is sent as @{name}, the name of row "
                f"{row} of the VALUES parameter @{prefix} in a multi-row INSERT, so its "
                "value would be replaced. Rename the bound parameter using letters, "
                f"digits and underscores, not in the form {prefix}__<number>, or insert "
                "the rows one at a time"
            )


def _register_alembic_impl() -> None:
    """Import ``aiospanner.alembic`` when Alembic is installed; never fail an engine for it.

    Registration is best effort: an Alembic that cannot be imported, or that is older than
    the extra's range, only costs the migrations, so it is a warning and not an error.
    """
    try:
        if importlib.util.find_spec("alembic") is None:
            return
        importlib.import_module("aiospanner.alembic")
    except Exception as error:  # noqa: BLE001 - see the docstring
        warnings.warn(
            f"aiospanner.alembic could not be imported, so Alembic cannot migrate this "
            f"database: {error!r}. Install aiospanner[alembic].",
            stacklevel=3,
        )


class SpannerDialect(SpannerReflectionMixin, default.DefaultDialect):
    """SQLAlchemy 2.1 asyncio dialect for Cloud Spanner (GoogleSQL)."""

    name = "spanner"
    driver = "aiospanner"
    database_dialect: DialectKind = "googlesql"
    """The SQL dialect of the databases this class serves."""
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
    # Spanner allows 10,000 parameters per query, but a request is capped at
    # 10 MiB. Fewer parameters per statement keep a multi-row INSERT of vectors
    # under that cap: 475 rows of a 1,536-dimension FLOAT64 embedding take
    # about 8 MB, and the 1,000 rows of a full page would take 17 MB.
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
            "replay_commit": _ConnectionAttribute("replay_commit", True),
            "autocommit_dml_mode": _ConnectionAttribute("autocommit_dml_mode", "transactional"),
        }
    )

    @classmethod
    def import_dbapi(cls) -> AsyncAdaptSpannerDbapi:
        """Return the adapted async DB-API module."""
        return AsyncAdaptSpannerDbapi()

    @classmethod
    def get_dialect_cls(cls, url: URL) -> type[default.DefaultDialect]:
        """Serve ``?dialect=postgresql`` URLs with the PostgreSQL variant.

        When Alembic is installed this also registers ``aiospanner.alembic.SpannerImpl``.
        Alembic finds an implementation by dialect name and has no entry point for it, so
        resolving the URL is what makes ``alembic upgrade`` work, offline (``--sql``) too.
        """
        _register_alembic_impl()
        if url.query.get("dialect") == "postgresql":
            # Imported here: the PostgreSQL module imports this one.
            from aiospanner.sqlalchemy.postgresql import SpannerPGDialect

            return SpannerPGDialect
        return cls

    @classmethod
    def get_pool_class(cls, url: URL) -> type[pool.Pool]:
        """Use the asyncio-aware queue pool."""
        return pool.AsyncAdaptedQueuePool

    def create_connect_args(self, url: URL) -> tuple[list[Any], dict[str, Any]]:
        """Turn the URL into :func:`aiospanner.dbapi.connect` arguments.

        Raises:
            sqlalchemy.exc.ArgumentError: If the database path is missing or
                invalid, the query has an unknown option, ``backend`` is unknown or
                ``max_workers`` is not a positive integer, or ``dialect`` asks for
                the other SQL dialect than this engine serves.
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
        if query.get("dialect", self.database_dialect) != self.database_dialect:
            raise exc.ArgumentError(
                f"the URL asks for dialect={query['dialect']!r}, but this engine serves "
                f"{self.database_dialect!r} databases"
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
                dialect=self.database_dialect,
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

    def do_execute(self, cursor: Any, statement: str, parameters: Any, context: Any = None) -> None:
        """Run a statement, applying the tag and kind of its execution context first."""
        if isinstance(context, SpannerExecutionContext):
            context.apply_statement_state(cursor)
        super().do_execute(cursor, statement, parameters, context)

    def do_executemany(
        self, cursor: Any, statement: str, parameters: Any, context: Any = None
    ) -> None:
        """Run a statement once per parameter set, applying the tag and kind first."""
        if isinstance(context, SpannerExecutionContext):
            context.apply_statement_state(cursor)
        super().do_executemany(cursor, statement, parameters, context)

    def do_set_input_sizes(self, cursor: Any, list_of_tuples: Any, context: Any) -> None:
        """Pass the Spanner type of every parameter to the cursor."""
        cursor.setinputsizes({key: dbtype for key, dbtype, _ in list_of_tuples})

    def _deliver_insertmanyvalues_batches(
        self,
        connection: Connection,
        cursor: DBAPICursor,
        statement: str,
        parameters: _DBAPIMultiExecuteParams,
        generic_setinputsizes: _GenericSetInputSizesType | None,
        context: ExecutionContext,
    ) -> Iterator[_InsertManyValuesBatch]:
        """Key the input sizes of each insertmanyvalues batch by its real parameter names.

        Workaround for SQLAlchemy 2.1 (private API; the dependency is pinned
        below 2.2): for named paramstyles, ``SQLCompiler`` renames the bound
        parameters of row ``i`` of a batch to ``<key>__<i>`` but names their
        input sizes ``<key>_<i>``. The names never match, so every value of a
        multi-row ``INSERT`` would reach Spanner with an inferred type instead of
        its declared one (``ARRAY<FLOAT64>`` for a ``FLOAT32`` vector, ``STRING``
        for ``JSON``). This rebuilds the input sizes from the parameter names
        the batch actually executes with.

        Batches that SQLAlchemy sends one row at a time keep the statement's
        parameter names and its input sizes, and pass through unchanged. The
        base generator fetches the ``RETURNING`` rows of a batch after the
        batch is yielded, so batches are passed on one at a time.

        Raises:
            sqlalchemy.exc.CompileError: If a parameter outside VALUES has the
                name SQLAlchemy gives to a row of a VALUES parameter (see
                :func:`_check_row_name_collisions`).
        """
        by_key = {key: (dbtype, sqltype) for key, dbtype, sqltype in generic_setinputsizes or ()}
        batches = super()._deliver_insertmanyvalues_batches(
            connection, cursor, statement, parameters, generic_setinputsizes, context
        )
        for batch in batches:
            names = batch.replaced_parameters
            if not isinstance(names, Mapping) or is_row_at_a_time(batch):
                yield batch
                continue
            _check_row_name_collisions(context, parameters, batch.current_batch_size)
            if not by_key:
                yield batch
                continue
            sizes: _GenericSetInputSizesType = []
            for name in names:
                key = _batch_parameter_key(name, by_key, batch.current_batch_size)
                if key in by_key:
                    dbtype, sqltype = by_key[key]
                    sizes.append((name, dbtype, sqltype))
            yield batch._replace(processed_setinputsizes=sizes)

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

    def initialize(self, connection: Connection) -> None:
        """Check, on the first connection, that the database speaks this dialect.

        A GoogleSQL engine on a PostgreSQL database (or the reverse) would
        otherwise fail on its first statement with a syntax error that hides
        the cause.

        Raises:
            sqlalchemy.exc.ArgumentError: If the database reports another dialect.
        """
        super().initialize(connection)
        actual = self._database_dialect_of(connection)
        if actual is not None and actual != self.database_dialect:
            raise exc.ArgumentError(
                f"the database is a {actual} database, but the URL selects "
                f"{self.database_dialect!r}"
                + (
                    "; add ?dialect=postgresql to the URL"
                    if actual == "postgresql"
                    else "; remove dialect=postgresql from the URL"
                )
            )

    @staticmethod
    def _database_dialect_of(connection: Connection) -> DialectKind | None:
        """Return the dialect the database reports, or ``None`` if it does not say.

        ``information_schema.database_options`` exists in both dialects and
        needs no admin permission. Failing to read it (a restricted role, an
        emulator that omits the row) skips the check instead of blocking the
        connection.
        """
        try:
            value = (
                connection.execution_options(single_use_read=True)
                .exec_driver_sql(
                    "SELECT option_value FROM information_schema.database_options "
                    "WHERE option_name = 'database_dialect'"
                )
                .scalar()
            )
        except exc.DBAPIError:
            return None
        if value == "POSTGRESQL":
            return "postgresql"
        if value == "GOOGLE_STANDARD_SQL":
            return "googlesql"
        return None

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


@event.listens_for(Table, "before_drop")
def _drop_indexes_before_the_table(table: Table, connection: Any, **kw: Any) -> None:
    """Drop the secondary indexes of a table before its ``DROP TABLE``.

    Spanner refuses to drop a table that still has indexes, and SQLAlchemy only
    emits ``DROP TABLE``. Unique constraints are indexes in Spanner, so they go
    too. ``IF EXISTS`` keeps this safe for an index that was never created. The
    statements run in the same schema batch as the ``DROP TABLE``, in order.

    Args:
        table: The table about to be dropped.
        connection: The connection that runs the drop.
        **kw: Other event arguments, unused.
    """
    if not isinstance(getattr(connection, "dialect", None), SpannerDialect):
        return
    for index in sorted(table.indexes, key=lambda i: str(i.name or "")):
        connection.execute(DropIndex(index, if_exists=True))
    uniques = [c for c in table.constraints if isinstance(c, UniqueConstraint)]
    for constraint in sorted(uniques, key=lambda c: str(c.name or "")):
        connection.execute(DropConstraint(constraint, if_exists=True))
