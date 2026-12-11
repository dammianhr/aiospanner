"""The Alembic implementation for the ``spanner`` dialect.

One class serves GoogleSQL and PostgreSQL-dialect databases, which share the
dialect name (ADR-0003); the methods branch on the dialect class where the two
differ. What Spanner cannot do raises :class:`alembic.util.CommandError` before
any DDL is sent.
"""

from __future__ import annotations

import decimal
import re
import weakref
from typing import Any, Literal, cast

from alembic.ddl import base
from alembic.ddl.impl import ComparisonResult, DefaultImpl
from alembic.util import CommandError
from sqlalchemy import (
    Column,
    Computed,
    Identity,
    Index,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    event,
    inspect,
    schema,
    text,
)
from sqlalchemy import types as sqltypes
from sqlalchemy.exc import NoSuchTableError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import DefaultClause, PrimaryKeyConstraint
from sqlalchemy.sql.compiler import DDLCompiler

from aiospanner.alembic.autogenerate import is_vector_index
from aiospanner.alembic.graphs import uses_of
from aiospanner.sqlalchemy.postgresql import SpannerPGDialect

__all__ = ["SpannerImpl"]

_NO_COMMENTS = "Spanner has no comments on tables or columns"
_LITERAL = re.compile(r"'(?:[^']|'')*'")
_PG_TYPE = (
    r"(?:bigint|integer|smallint|text|boolean|real|double precision|bytea|date|uuid|jsonb|"
    r"timestamp(?: with(?:out)? time zone)?|timestamptz|"
    r"numeric(?:\(\d+(?:,\s*\d+)?\))?|"
    r"(?:character varying|varchar)(?:\(\d+\))?)(?:\[\])?"
)
_CAST = re.compile(r"::\s*" + _PG_TYPE + r"(?![\w])", re.IGNORECASE)
_QUOTED_NUMBER = re.compile(r"^'(-?\d+(?:\.\d+)?)'$")


def _strip_casts(value: str) -> str:
    """Remove PostgreSQL casts outside string literals, which are kept as they are."""
    parts: list[str] = []
    position = 0
    for literal in _LITERAL.finditer(value):
        parts.append(_CAST.sub("", value[position : literal.start()]))
        parts.append(literal.group())
        position = literal.end()
    parts.append(_CAST.sub("", value[position:]))
    return "".join(parts)


def _unwrap(value: str) -> str:
    """Remove parentheses that enclose the whole expression, and only those."""
    while value.startswith("(") and value.endswith(")"):
        depth = 0
        for index, char in enumerate(value):
            depth += (char == "(") - (char == ")")
            if depth == 0 and index < len(value) - 1:
                return value  # the first parenthesis closes before the end: ``(1) + (2)``
        value = value[1:-1].strip()
    return value


def _as_number(default: str) -> decimal.Decimal | None:
    """The number a reflected or rendered default stands for, or ``None`` if it is not one.

    PostgreSQL prints ``-1.5`` as ``(- (1.5)::double precision)``, ``1e3`` as
    ``'1000'::numeric`` and ``1e22`` with a cast of a cast: casts, parentheses and quotes are
    how it writes the value, so they are removed before the text is read as a number.
    """
    text = re.sub(r"[()'\s]", "", _strip_casts(default))
    try:
        number = decimal.Decimal(text)
    except decimal.InvalidOperation:
        return None
    return number if number.is_finite() else None


def _normalize_default(default: str | None, *, postgresql: bool) -> str | None:
    """Reduce a rendered column default to what both sides agree on.

    PostgreSQL reports ``0`` as ``'0'::bigint``: the cast and the quotes around a number
    are how it prints the value, not a difference in the schema. GoogleSQL reports the
    default as written, so only whitespace and enclosing parentheses are removed there.
    """
    if default is None:
        return None
    value = _unwrap(str(default).strip())
    if not postgresql:
        return value
    value = _unwrap(_strip_casts(value).strip())
    quoted = _QUOTED_NUMBER.match(value)
    return quoted.group(1) if quoted else value


class SpannerAlterColumn(base.AlterColumn):
    """``ALTER COLUMN`` that restates the type and the nullability, as GoogleSQL requires.

    GoogleSQL has no ``SET NOT NULL`` and no ``TYPE`` clause: one statement gives the
    column its whole definition, so a type change that left ``NOT NULL`` out would drop it.
    """

    def __init__(
        self, table_name: str, column_name: str, type_: Any, nullable: bool, **kw: Any
    ) -> None:
        super().__init__(table_name, column_name, **kw)
        self.type_ = type_
        self.nullable = nullable


@compiles(SpannerAlterColumn, "spanner")
def _visit_alter_column(element: SpannerAlterColumn, compiler: DDLCompiler, **kw: Any) -> str:
    table = base.alter_table(compiler, element.table_name, element.schema)
    column = base.format_column_name(compiler, element.column_name)
    not_null = "" if element.nullable else " NOT NULL"
    return f"{table} ALTER COLUMN {column} {base.format_type(compiler, element.type_)}{not_null}"


def _format_default(compiler: DDLCompiler, element: base.ColumnDefault) -> str:
    """Render the default with the type of its column, which a plain string is read as.

    Alembic's own formatter gives the default an ``Integer`` stand-in column, so it could
    not tell a numeric column from a string one.
    """
    type_ = element.existing_type if element.existing_type is not None else sqltypes.NullType()
    default = compiler.get_column_default_string(Column("x", type_, server_default=element.default))
    if default is None:  # pragma: no cover - a ColumnDefault only renders for a default
        raise CommandError("the default of a column rendered as nothing")
    return default


@compiles(base.ColumnDefault, "spanner")
def _visit_column_default(element: base.ColumnDefault, compiler: DDLCompiler, **kw: Any) -> str:
    """``SET DEFAULT (expression)``: GoogleSQL needs the parentheses; PostgreSQL accepts them."""
    action = (
        f"SET DEFAULT ({_format_default(compiler, element)})"
        if element.default is not None
        else "DROP DEFAULT"
    )
    table = base.alter_table(compiler, element.table_name, element.schema)
    column = base.format_column_name(compiler, element.column_name)
    return f"{table} ALTER COLUMN {column} {action}"


_IMPLS_KEY = "aiospanner.alembic.impls"


def _forget_graphs_after_ddl(
    conn: Any,
    cursor: Any,
    statement: str,
    parameters: Any,
    context: Any,
    executemany: bool,
) -> None:
    """Make every impl of the connection read the graphs again after a statement names one.

    Args:
        conn: The connection that runs the statement.
        cursor: The DB-API cursor.
        statement: The SQL text.
        parameters: The parameters of the statement.
        context: The execution context.
        executemany: Whether the statement runs for several parameter sets.
    """
    if "PROPERTY GRAPH" in statement.upper():
        for impl in tuple(conn.info.get(_IMPLS_KEY, ())):
            impl._graphs_found = None


class SpannerImpl(DefaultImpl):
    """Alembic's DDL implementation for Spanner, GoogleSQL and PostgreSQL alike.

    Spanner applies DDL outside transactions, so ``transactional_ddl`` is false: Alembic
    commits after each migration, and the DB-API applies the DDL of a migration as one
    schema update when the version row is written. DML that comes before DDL in one
    migration raises ``ProgrammingError``; put the DDL in
    ``with op.get_context().autocommit_block():`` or in its own migration.
    """

    __dialect__ = "spanner"
    transactional_ddl = False
    _graphs_found: list[Any] | None = None

    def __init__(self, *args: Any, **kw: Any) -> None:
        super().__init__(*args, **kw)
        if self.connection is not None and not self.as_sql:
            impls = self.connection.info.get(_IMPLS_KEY)
            if impls is None:
                # One listener per connection, however many contexts are built on it.
                impls = self.connection.info[_IMPLS_KEY] = weakref.WeakSet()
                event.listen(self.connection, "before_cursor_execute", _forget_graphs_after_ddl)
            impls.add(self)

    @property
    def _is_postgresql(self) -> bool:
        return isinstance(self.dialect, SpannerPGDialect)

    def version_table_impl(
        self,
        *,
        version_table: str,
        version_table_schema: str | None,
        version_table_pk: bool,
        **kw: Any,
    ) -> Table:
        """Build a version table whose ``version_num`` is not a key column.

        Spanner cannot update a primary key column, and Alembic updates ``version_num``
        in place when it moves a branch to its next revision. The primary key is a
        generated ``row_id`` instead, and a unique index keeps ``version_num`` unique.
        ``version_table_pk`` is ignored: every Spanner table needs a primary key.
        Alembic never reads the generated key back, so the insert does not ask for it
        with ``THEN RETURN``: a plain DML statement is one the DB-API can run again when
        Cloud Spanner aborts the commit of the first migration.

        Args:
            version_table: The name of the version table.
            version_table_schema: Its schema, or ``None``.
            version_table_pk: Ignored.
            **kw: Other options Alembic passes.

        Returns:
            The ``Table`` Alembic reads and writes the revision in.
        """
        generate_uuid = "spanner.generate_uuid()" if self._is_postgresql else "GENERATE_UUID()"
        return Table(
            version_table,
            MetaData(),
            Column("row_id", String(36), primary_key=True, server_default=text(generate_uuid)),
            Column("version_num", String(32), nullable=False),
            UniqueConstraint("version_num", name=f"{version_table}_version_num_key"),
            schema=version_table_schema,
            implicit_returning=False,
        )

    def alter_column(
        self,
        table_name: str,
        column_name: str,
        *,
        nullable: bool | None = None,
        server_default: Any = False,
        name: str | None = None,
        type_: Any = None,
        schema: str | None = None,
        autoincrement: bool | None = None,
        comment: Any = False,
        existing_comment: str | None = None,
        existing_type: Any = None,
        existing_server_default: Any = None,
        existing_nullable: bool | None = None,
        existing_autoincrement: bool | None = None,
        **kw: Any,
    ) -> None:
        """Alter a column in the syntax of the database's dialect.

        Changing the type of a column, or on GoogleSQL its nullability, makes Spanner drop
        the column's default: pass ``existing_server_default`` and it is set again.

        Args:
            table_name: The table.
            column_name: The column.
            nullable: The new nullability, or ``None`` to leave it.
            server_default: The new default, ``None`` to drop it, ``False`` to leave it.
            name: Unsupported: a new column name.
            type_: The new type, or ``None`` to leave it.
            schema: The schema of the table.
            autoincrement: Ignored.
            comment: Unsupported: a new comment.
            existing_comment: Ignored.
            existing_type: The current type. GoogleSQL needs it to change nullability, and a
                plain string ``server_default`` needs it (or ``type_``) to be read as a number
                or a boolean: without a type it stays a string literal.
            existing_server_default: The current default, set again after a change of type.
            existing_nullable: The current nullability, restated by a change of type.
            existing_autoincrement: Ignored.
            **kw: Other options Alembic passes.

        Raises:
            alembic.util.CommandError: To rename a column, set a comment or touch a computed or
                identity definition, which Spanner cannot do. Also when a change of type lacks
                ``existing_nullable``, and on GoogleSQL when a change of nullability lacks
                ``existing_type``: the statement restates them. And when a property graph
                uses the column and its type changes.
        """
        if type_ is not None:
            self._refuse_if_a_graph_uses(table_name, column_name, "change the type of")
        if name is not None:
            raise CommandError(
                f"Spanner cannot rename column {table_name}.{column_name}: add a column, copy "
                "the data with an UPDATE in an autocommit block, then drop the old column"
            )
        if comment is not False:
            raise CommandError(_NO_COMMENTS)
        if isinstance(server_default, Computed | Identity) or isinstance(
            existing_server_default, Computed | Identity
        ):
            raise CommandError(
                "Spanner cannot add or remove a computed or identity column definition "
                "on an existing column"
            )
        if (
            self._is_postgresql
            and type_ is not None
            and nullable is None
            and existing_nullable is None
        ):
            raise CommandError(
                f"changing the type of {table_name}.{column_name} makes Spanner drop NOT NULL: "
                "pass existing_nullable, and it is set again"
            )
        common: dict[str, Any] = {
            "schema": schema,
            "existing_type": existing_type,
            "existing_server_default": existing_server_default,
            "existing_nullable": existing_nullable,
            "existing_comment": existing_comment,
        }
        # A plain string default is read as a value of the type the column ends with.
        default_common = {**common, "existing_type": type_ if type_ is not None else existing_type}
        if self._is_postgresql:
            # The default goes last: Spanner drops it when the type changes.
            super().alter_column(
                table_name,
                column_name,
                nullable=nullable,
                server_default=False,
                type_=type_,
                **common,
            )
            final_nullable = nullable if nullable is not None else existing_nullable
            if type_ is not None and final_nullable is False:
                # Spanner drops NOT NULL when a column changes type: restate it.
                self._exec(base.ColumnNullable(table_name, column_name, False, **common))
            if server_default is not False:
                self._exec(
                    base.ColumnDefault(table_name, column_name, server_default, **default_common)
                )
            elif type_ is not None:
                self._restore_default(
                    table_name, column_name, existing_server_default, default_common
                )
            return
        if type_ is not None or nullable is not None:
            self._exec(self._googlesql_alter(table_name, column_name, nullable, type_, common))
            if server_default is False:
                self._restore_default(
                    table_name, column_name, existing_server_default, default_common
                )
        if server_default is not False:
            self._exec(
                base.ColumnDefault(table_name, column_name, server_default, **default_common)
            )

    def _property_graphs(self) -> list[Any]:
        """The property graphs of the database, read once until a graph is created or dropped.

        Any query sends the DDL buffered so far as its own schema update, so reading the graphs
        for every guarded operation would turn one migration into one batch per operation.
        The graphs change only through DDL that names them. The connection of the migration
        reports every statement it runs, whether it goes through an operation or through
        ``op.get_bind()``, so one that names a property graph clears what was read.
        """
        if self._graphs_found is None:
            self._graphs_found = cast(Any, self.dialect).get_property_graphs(self.connection)
        return self._graphs_found

    def _refuse_if_a_graph_uses(
        self, table_name: str, column_name: str | None, action: str
    ) -> None:
        """Raise before any DDL when a property graph uses the table or column.

        Spanner rejects the statement, and the emulator aborts. The graphs are read from the
        database, so offline mode (``--sql``) cannot check, and a PostgreSQL-dialect database
        has none.
        """
        if self.as_sql or self._is_postgresql:
            return
        names = uses_of(self._property_graphs(), table_name, column_name)
        if names:
            what = table_name if column_name is None else f"{table_name}.{column_name}"
            listed = ", ".join(repr(name) for name in names)
            drops = "; ".join(f"op.drop_property_graph({name!r})" for name in names)
            raise CommandError(
                f"cannot {action} {what}: the property graph {listed} uses it. Drop the graph "
                f"first ({drops}) and create it again afterwards; autogenerate does both"
            )

    def drop_column(
        self, table_name: str, column: Any, *, schema: str | None = None, **kw: Any
    ) -> None:
        """Drop a column, unless a property graph uses it.

        Args:
            table_name: The table.
            column: The column to drop.
            schema: The schema of the table.
            **kw: Options Alembic passes.

        Raises:
            alembic.util.CommandError: If a property graph uses the column.
        """
        self._refuse_if_a_graph_uses(table_name, column.name, "drop")
        super().drop_column(table_name, column, schema=schema, **kw)

    def _restore_default(
        self, table_name: str, column_name: str, default: Any, common: dict[str, Any]
    ) -> None:
        """Set the default again after a statement that redefines the column drops it."""
        if isinstance(default, DefaultClause):  # autogenerate passes the reflected clause
            default = default.arg
        if default is not None and default is not False:  # Alembic's "not given" is False
            self._exec(base.ColumnDefault(table_name, column_name, default, **common))

    @staticmethod
    def _googlesql_alter(
        table_name: str,
        column_name: str,
        nullable: bool | None,
        type_: Any,
        common: dict[str, Any],
    ) -> SpannerAlterColumn:
        final_type = type_ if type_ is not None else common["existing_type"]
        if final_type is None:
            raise CommandError(
                f"changing the nullability of {table_name}.{column_name} on GoogleSQL "
                "restates its type: pass existing_type"
            )
        final_nullable = nullable if nullable is not None else common["existing_nullable"]
        if final_nullable is None:
            raise CommandError(
                f"changing the type of {table_name}.{column_name} on GoogleSQL restates its "
                "nullability, and leaving it out would drop NOT NULL: pass existing_nullable"
            )
        return SpannerAlterColumn(
            table_name, column_name, sqltypes.to_instance(final_type), final_nullable, **common
        )

    def render_type(self, type_obj: Any, autogen_context: Any) -> str | Literal[False]:
        """Render this package's column types by their short name and import them.

        Args:
            type_obj: The column type.
            autogen_context: Alembic's autogenerate context, which collects the imports.

        Returns:
            The rendered type, or ``False`` to let Alembic render it.
        """
        cls = type(type_obj)
        if not cls.__module__.startswith("aiospanner.sqlalchemy"):
            return False
        autogen_context.imports.add(f"from aiospanner.sqlalchemy import {cls.__name__}")
        return repr(type_obj)

    def compare_server_default(
        self,
        inspector_column: Any,
        metadata_column: Any,
        rendered_metadata_default: Any,
        rendered_inspector_default: Any,
    ) -> bool:
        """Whether the defaults differ, after removing the casts PostgreSQL prints.

        Alembic hands over a plain string default as the text itself, so ``"abc"`` would
        never equal the reflected ``'abc'``. A string default is compared as the DDL
        renders it: a number or a boolean for such a column, a quoted string otherwise.
        Numbers compare by value, so ``-1.5`` and ``1e3`` match what PostgreSQL reflects.

        Args:
            inspector_column: The reflected column.
            metadata_column: The column of the metadata.
            rendered_metadata_default: The default of the metadata, rendered.
            rendered_inspector_default: The reflected default.

        Returns:
            ``True`` when the defaults differ.
        """
        pg = self._is_postgresql
        clause = metadata_column.server_default
        if isinstance(clause, DefaultClause) and isinstance(clause.arg, str):
            compiler = self.dialect.ddl_compiler(self.dialect, None)  # type: ignore[arg-type]
            rendered_metadata_default = compiler.get_column_default_string(metadata_column)
            affinity = metadata_column.type._type_affinity
            if affinity is not None and issubclass(
                affinity,
                (sqltypes.Integer, sqltypes.Float, sqltypes.Numeric),
            ):
                # Numbers compare by value: PostgreSQL reflects them in several shapes.
                wanted = _as_number(str(rendered_metadata_default))
                found = _as_number(str(rendered_inspector_default))
                if wanted is not None and found is not None:
                    return wanted != found
        return _normalize_default(rendered_inspector_default, postgresql=pg) != _normalize_default(
            rendered_metadata_default, postgresql=pg
        )

    def correct_for_autogen_constraints(
        self,
        conn_uniques: Any,
        conn_indexes: Any,
        metadata_unique_constraints: Any,
        metadata_indexes: Any,
    ) -> None:
        """Match what the database reports to what the metadata declares.

        A unique constraint is a ``UNIQUE NULL_FILTERED`` index in Spanner. GoogleSQL
        reports it as a constraint and as an index that duplicates it, and Alembic drops
        the duplicate. PostgreSQL databases cannot tell that an index is null-filtered, so
        they report it as a plain unique index: when the metadata declares a unique
        constraint over the same columns, the index is that constraint.

        Args:
            conn_uniques: The reflected unique constraints; changed in place.
            conn_indexes: The reflected indexes; changed in place.
            metadata_unique_constraints: The unique constraints of the metadata.
            metadata_indexes: The indexes of the metadata; vector indexes are removed.
        """
        super().correct_for_autogen_constraints(
            conn_uniques, conn_indexes, metadata_unique_constraints, metadata_indexes
        )
        # The database does not report vector indexes among its indexes: a comparator handles them.
        for index in [index for index in metadata_indexes if is_vector_index(index)]:
            metadata_indexes.remove(index)
        if not self._is_postgresql:
            return
        declared = {frozenset(c.name for c in uc.columns) for uc in metadata_unique_constraints}
        declared_as_index = {
            frozenset(c.name for c in ix.columns)
            for ix in metadata_indexes
            if ix.unique and all(hasattr(c, "name") for c in ix.expressions)
        }
        for index in list(conn_indexes):
            columns = frozenset(c.name for c in index.columns)
            if index.unique and columns in declared and columns not in declared_as_index:
                conn_indexes.remove(index)
                conn_uniques.add(UniqueConstraint(*index.columns, name=index.name))

    def compare_indexes(self, metadata_index: Any, reflected_index: Any) -> ComparisonResult:
        """Compare the columns, uniqueness and the Spanner options of two indexes.

        ``spanner_storing`` and ``spanner_interleave_in`` are compared on both dialects.
        ``spanner_null_filtered`` only on GoogleSQL: a PostgreSQL database does not report it.

        Args:
            metadata_index: The index of the metadata.
            reflected_index: The reflected index.

        Returns:
            Whether they are the same index, with the reasons when they are not.
        """
        result: ComparisonResult = super().compare_indexes(metadata_index, reflected_index)
        if result.is_different:
            return result
        reasons = [
            f"{name} {theirs!r} to {ours!r}"
            for name, ours, theirs in (
                ("storing", _storing(metadata_index), _storing(reflected_index)),
                ("interleave_in", _interleave(metadata_index), _interleave(reflected_index)),
                *(
                    []
                    if self._is_postgresql
                    else [
                        (
                            "null_filtered",
                            _null_filtered(metadata_index),
                            _null_filtered(reflected_index),
                        )
                    ]
                ),
            )
            if ours != theirs
        ]
        return ComparisonResult.Different(reasons) if reasons else result

    def drop_table(self, table: Table, **kw: Any) -> None:
        """Drop a table after the indexes it still has: Spanner refuses to drop it with them.

        A unique constraint is one of those indexes, and the downgrade that autogenerate
        writes for a table drops only the indexes it lists. The indexes are read from the
        database, so offline mode (``--sql``) drops none: drop them in the migration. A table
        that does not exist is left to ``DROP TABLE IF EXISTS``.

        Args:
            table: The table to drop.
            **kw: Options of the drop, such as ``if_exists``.

        Raises:
            alembic.util.CommandError: If a property graph uses the table.
        """
        self._refuse_if_a_graph_uses(table.name, None, "drop the table")
        if not self.as_sql:
            try:
                inspector = inspect(self.connection)
                names = [i["name"] for i in inspector.get_indexes(table.name, table.schema)]
                vector = cast(Any, self.dialect).get_vector_indexes(self.connection, table.name)
                names += [entry["name"] for entry in vector]
            except NoSuchTableError:
                names = []  # drop_table(if_exists=True) of a table that is already gone
            for name in names:
                if name:
                    index = Index(name, _table=table)
                    self._exec(schema.DropIndex(index, if_exists=True))
        super().drop_table(table, **kw)

    def add_constraint(self, const: Any, **kw: Any) -> None:
        """Add a constraint; a primary key cannot be added to an existing table.

        Args:
            const: The constraint.
            **kw: Options Alembic passes.

        Raises:
            alembic.util.CommandError: For a primary key.
        """
        if isinstance(const, PrimaryKeyConstraint):
            raise CommandError("Spanner cannot add a primary key to an existing table")
        super().add_constraint(const, **kw)

    def drop_constraint(self, const: Any, **kw: Any) -> None:
        """Drop a constraint; a primary key cannot be dropped from an existing table.

        Args:
            const: The constraint.
            **kw: Options Alembic passes.

        Raises:
            alembic.util.CommandError: For a primary key.
        """
        if isinstance(const, PrimaryKeyConstraint):
            raise CommandError("Spanner cannot drop the primary key of an existing table")
        super().drop_constraint(const, **kw)

    def create_table_comment(self, table: Any) -> None:
        """Raise: Spanner has no comments.

        Args:
            table: Ignored.

        Raises:
            alembic.util.CommandError: Always.
        """
        raise CommandError(_NO_COMMENTS)

    def drop_table_comment(self, table: Any) -> None:
        """Raise: Spanner has no comments.

        Args:
            table: Ignored.

        Raises:
            alembic.util.CommandError: Always.
        """
        raise CommandError(_NO_COMMENTS)

    def create_column_comment(self, column: Any) -> None:
        """Raise: Spanner has no comments.

        Args:
            column: Ignored.

        Raises:
            alembic.util.CommandError: Always.
        """
        raise CommandError(_NO_COMMENTS)


def _storing(index: Any) -> frozenset[str]:
    columns = index.dialect_options["spanner"]["storing"] or ()
    return frozenset(str(getattr(column, "name", column)) for column in columns)


def _interleave(index: Any) -> str | None:
    parent = index.dialect_options["spanner"]["interleave_in"]
    return None if parent is None else str(getattr(parent, "name", parent))


def _null_filtered(index: Any) -> bool:
    return bool(index.dialect_options["spanner"]["null_filtered"])
