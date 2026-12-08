"""The DB-API on a PostgreSQL-dialect database: statement lexing and parameters."""

import pytest

from aiospanner import Column, DatabaseConfig, ProgrammingError, ResultSet
from aiospanner.dbapi import StatementKind, classify, split_statements
from aiospanner.dbapi.connection import AsyncConnection

PATH = "projects/p/instances/i/databases/d"
INSERT = "INSERT INTO t (id, name) VALUES ($1, $2)"
INSERT_RETURNING = "INSERT INTO t (id, name) VALUES ($1, $2) RETURNING id"


class Transaction:
    has_writes = False
    transaction_id = None

    def __init__(self) -> None:
        self.calls: list[tuple[str, object, object]] = []

    async def execute_update(self, sql, params=None, param_types=None, *, request_tag=None) -> int:
        self.calls.append(("update", params, param_types))
        return 1

    async def execute_sql(self, sql, params=None, param_types=None, *, request_tag=None):
        self.calls.append(("sql", params, param_types))
        return ResultSet(columns=[Column("id", None)], rows=[(params["p1"],)], row_count=1)

    async def batch_update(self, statements) -> list[int]:
        self.calls.append(("batch", [s.params for s in statements], None))
        return [1] * len(statements)

    async def commit(self) -> None:
        pass

    async def rollback(self) -> None:
        pass


class Backend:
    def __init__(self, dialect: str) -> None:
        self.config = DatabaseConfig.from_path(PATH, emulator_host=None, dialect=dialect)
        self.txn = Transaction()
        self.ddl: list[list[str]] = []

    async def begin(self, options=None, *, retry_of=None) -> Transaction:
        return self.txn

    async def update_ddl(self, statements) -> None:
        self.ddl.append(list(statements))

    async def execute_query(self, sql, params=None, param_types=None, options=None) -> ResultSet:
        self.txn.calls.append(("query", params, param_types))
        return ResultSet(columns=[Column("n", None)], rows=[(1,)])


@pytest.fixture
def pg() -> tuple[Backend, AsyncConnection]:
    backend = Backend("postgresql")
    return backend, AsyncConnection(backend)


class TestClassify:
    @pytest.mark.parametrize(
        ("statement", "kind"),
        [
            ("SELECT 1", StatementKind.QUERY),
            ("  -- note\n SELECT 1", StatementKind.QUERY),
            ("/*@ OPTIMIZER_VERSION = 8 */ SELECT 1", StatementKind.QUERY),
            ("/* a /* nested */ comment */ INSERT INTO t VALUES ($1)", StatementKind.DML),
            ("(SELECT 1) UNION (SELECT 2)", StatementKind.QUERY),
            ("WITH x AS (SELECT 1) SELECT * FROM x", StatementKind.QUERY),
            ("INSERT INTO t VALUES ($1) RETURNING id", StatementKind.DML_RETURNING),
            ("update t set a = $1 where true returning a", StatementKind.DML_RETURNING),
            ("DELETE FROM t WHERE true", StatementKind.DML),
            # RETURNING inside a literal, an identifier or a comment is not a clause.
            ("UPDATE t SET s='returning' WHERE id=1", StatementKind.DML),
            ("UPDATE t SET s = E'a\\' returning' WHERE id = 1", StatementKind.DML),
            ("UPDATE t SET s = $q$ returning $q$ WHERE id = 1", StatementKind.DML),
            ('UPDATE "returning" SET a = 1', StatementKind.DML),
            ("UPDATE t SET a = 1 /* /* returning */ x */ WHERE true", StatementKind.DML),
            ("UPDATE t SET a = 1 -- returning a\nWHERE true", StatementKind.DML),
            ("UPDATE t SET s = 'x' WHERE true RETURNING s", StatementKind.DML_RETURNING),
            ("CREATE TABLE t (id bigint PRIMARY KEY)", StatementKind.DDL),
            ("/* c */ ALTER TABLE t ADD COLUMN c bigint", StatementKind.DDL),
            ("DROP INDEX i", StatementKind.DDL),
            # RENAME is GoogleSQL DDL; in PostgreSQL it is not a statement keyword.
            ("RENAME TABLE a TO b", StatementKind.QUERY),
            # '#' is an operator character, not a comment: this is not DDL.
            ("# CREATE\nSELECT 1", StatementKind.QUERY),
        ],
    )
    def test_postgresql(self, statement: str, kind: StatementKind) -> None:
        assert classify(statement, "postgresql") is kind

    def test_then_return_is_googlesql_only(self) -> None:
        assert classify("INSERT INTO t VALUES (1) THEN RETURN id") is StatementKind.DML_RETURNING
        assert classify("INSERT INTO t VALUES (1) THEN RETURN id", "postgresql") is (
            StatementKind.DML
        )

    def test_returning_is_postgresql_only(self) -> None:
        assert classify("INSERT INTO t VALUES (1) RETURNING id") is StatementKind.DML


class TestSplitStatements:
    def test_splits_on_semicolons(self) -> None:
        assert split_statements(
            "CREATE TABLE a (id bigint PRIMARY KEY); DROP TABLE b;", "postgresql"
        ) == [
            "CREATE TABLE a (id bigint PRIMARY KEY)",
            "DROP TABLE b",
        ]

    def test_quoted_semicolons_stay(self) -> None:
        script = """SELECT 'a;b', "c;d" ; SELECT 2"""
        assert split_statements(script, "postgresql") == ["""SELECT 'a;b', "c;d\"""", "SELECT 2"]

    def test_backslash_is_literal_in_standard_strings(self) -> None:
        # GoogleSQL would read \' as an escaped quote and swallow the semicolon.
        assert split_statements(r"SELECT 'C:\'; SELECT 2", "postgresql") == [
            r"SELECT 'C:\'",
            "SELECT 2",
        ]

    def test_backslash_escapes_in_e_strings(self) -> None:
        assert split_statements(r"SELECT E'it\'s; here'; SELECT 2", "postgresql") == [
            r"SELECT E'it\'s; here'",
            "SELECT 2",
        ]

    def test_doubled_quotes_do_not_end_the_string(self) -> None:
        assert split_statements("SELECT 'it''s; ok'; SELECT 2", "postgresql") == [
            "SELECT 'it''s; ok'",
            "SELECT 2",
        ]
        assert split_statements("SELECT ''''; SELECT 2", "postgresql") == [
            "SELECT ''''",
            "SELECT 2",
        ]

    def test_dollar_quoted_bodies_stay_whole(self) -> None:
        script = "SELECT $$a;b$$; SELECT $tag$c;$$d$tag$; SELECT 3"
        assert split_statements(script, "postgresql") == [
            "SELECT $$a;b$$",
            "SELECT $tag$c;$$d$tag$",
            "SELECT 3",
        ]

    def test_positional_parameters_are_not_dollar_quotes(self) -> None:
        assert split_statements("SELECT $1; SELECT $2", "postgresql") == ["SELECT $1", "SELECT $2"]

    def test_block_comments_nest(self) -> None:
        script = "SELECT 1 /* a ; /* b ; */ c ; */; SELECT 2"
        assert split_statements(script, "postgresql") == [
            "SELECT 1 /* a ; /* b ; */ c ; */",
            "SELECT 2",
        ]

    def test_hash_and_backtick_mean_nothing(self) -> None:
        assert split_statements("SELECT 1 # x; SELECT `2", "postgresql") == [
            "SELECT 1 # x",
            "SELECT `2",
        ]

    def test_googlesql_is_unchanged(self) -> None:
        assert split_statements(r"SELECT 'it\'s;'; SELECT 2") == [r"SELECT 'it\'s;'", "SELECT 2"]


class TestParameters:
    async def test_a_sequence_becomes_p1_p2(self, pg) -> None:
        backend, conn = pg
        await conn.cursor().execute(INSERT, (1, "a"))
        assert backend.txn.calls == [("update", {"p1": 1, "p2": "a"}, {})]

    async def test_a_mapping_keeps_its_names(self, pg) -> None:
        backend, conn = pg
        await conn.cursor().execute(INSERT, {"p1": 1, "p2": "a"})
        assert backend.txn.calls[0][1] == {"p1": 1, "p2": "a"}

    async def test_input_sizes_are_kept_by_name(self, pg) -> None:
        backend, conn = pg
        cursor = conn.cursor()
        await cursor.setinputsizes({"p1": "T1", "p2": None})
        await cursor.execute(INSERT, (1, "a"))
        assert backend.txn.calls[0][2] == {"p1": "T1"}

    async def test_returning_gives_its_rows(self, pg) -> None:
        _, conn = pg
        cursor = conn.cursor()
        await cursor.execute(INSERT_RETURNING, (7, "a"))
        assert await cursor.fetchall() == [(7,)]

    async def test_executemany_numbers_each_row(self, pg) -> None:
        backend, conn = pg
        cursor = conn.cursor()
        await cursor.executemany(INSERT, [(1, "a"), (2, "b")])
        assert backend.txn.calls == [("batch", [{"p1": 1, "p2": "a"}, {"p1": 2, "p2": "b"}], None)]
        assert cursor.rowcount == 2

    async def test_executemany_returning_runs_statement_by_statement(self, pg) -> None:
        _, conn = pg
        cursor = conn.cursor()
        await cursor.executemany(INSERT_RETURNING, [(1, "a"), (2, "b")])
        assert await cursor.fetchall() == [(1,), (2,)]

    async def test_a_string_is_not_a_parameter_sequence(self, pg) -> None:
        _, conn = pg
        with pytest.raises(ProgrammingError, match="sequence"):
            await conn.cursor().execute("SELECT $1", "abc")

    async def test_googlesql_still_rejects_sequences(self) -> None:
        conn = AsyncConnection(Backend("googlesql"))
        with pytest.raises(ProgrammingError, match="named parameters"):
            await conn.cursor().execute("SELECT @id", [1])


class TestDdl:
    async def test_autocommit_ddl_is_split_with_the_postgresql_lexer(self, pg) -> None:
        backend, conn = pg
        conn.autocommit = True
        await conn.cursor().execute(
            r"CREATE TABLE a (id bigint PRIMARY KEY, s varchar DEFAULT 'x\'); DROP TABLE b"
        )
        assert backend.ddl == [
            [r"CREATE TABLE a (id bigint PRIMARY KEY, s varchar DEFAULT 'x\')", "DROP TABLE b"]
        ]

    async def test_buffered_ddl_is_applied_at_commit(self, pg) -> None:
        backend, conn = pg
        await conn.cursor().execute("CREATE INDEX i ON t (a) WHERE a IS NOT NULL")
        assert backend.ddl == []
        await conn.commit()
        assert backend.ddl == [["CREATE INDEX i ON t (a) WHERE a IS NOT NULL"]]

    def test_the_connection_reports_its_dialect(self, pg) -> None:
        _, conn = pg
        assert conn.dialect == "postgresql"
