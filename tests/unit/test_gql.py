"""``gql()``, ``graph_table()`` and ``quote_identifier()`` build the statements Spanner expects.

They compile with the dialect, without a database. The escaping is the part that
can go wrong quietly: SQLAlchemy reads every ``:word`` of a ``text()`` as a bind,
and GQL is full of colons (``(:Person)``, ``{id: 1}``, ``-[:Owns]->``).
"""

import pytest
from sqlalchemy import JSON, BigInteger, bindparam, column, exc, select, text

from aiospanner.dbapi._statements import find_parameters
from aiospanner.sqlalchemy import (
    FLOAT32,
    INT64,
    STRING,
    SpannerDialect,
    Vector,
    gql,
    graph_table,
    quote_identifier,
)

DIALECT = SpannerDialect()


def sql_of(statement) -> str:
    return str(statement.compile(dialect=DIALECT))


def params_of(statement) -> dict:
    return statement.compile(dialect=DIALECT).construct_params()


# find_parameters ---------------------------------------------------------


def names(sql: str) -> list[str]:
    return [name for _, _, name in find_parameters(sql)]


def test_find_parameters_reads_named_parameters_in_code() -> None:
    sql = "MATCH (a {id: @id}) WHERE a.n > @min AND a.m < @max"
    assert names(sql) == ["id", "min", "max"]
    assert [sql[start:end] for start, end, _ in find_parameters(sql)] == ["@id", "@min", "@max"]


def test_find_parameters_reads_quoted_names() -> None:
    sql = "RETURN @`select`, @`a b`"
    assert names(sql) == ["select", "a b"]
    assert [sql[start:end] for start, end, _ in find_parameters(sql)] == ["@`select`", "@`a b`"]


@pytest.mark.parametrize(
    "sql",
    [
        "RETURN '@id'",
        'RETURN "@id", r"@id", """@id"""',
        "RETURN '''@id'''",
        "RETURN 1 -- @id\n",
        "RETURN 1 # @id\n",
        "RETURN 1 /* @id */",
        "RETURN `@id`",
        "@{FORCE_INDEX=idx} SELECT 1",
        "SELECT @@error.message",
        "SELECT @",
        "SELECT @ 1",
        "SELECT @1",
    ],
)
def test_find_parameters_skips_what_is_not_a_parameter(sql: str) -> None:
    assert names(sql) == []


def test_find_parameters_reads_a_parameter_after_a_hint() -> None:
    assert names(
        "@{USE_ADDITIONAL_PARALLELISM=TRUE} GRAPH g MATCH (n {id: @id}) RETURN n.id AS i"
    ) == ["id"]


def test_find_parameters_does_not_read_past_a_system_variable() -> None:
    assert names("SELECT @@a, @b") == ["b"]


# gql: the text that reaches SQLAlchemy -----------------------------------


def test_gql_keeps_labels_and_edge_types_out_of_the_binds() -> None:
    statement = gql(
        "GRAPH FinGraph MATCH (:Person {id: @id})-[:Owns]->(a:Account) RETURN a.id AS id", id=1
    )
    assert sql_of(statement) == (
        "GRAPH FinGraph MATCH (:Person {id: @id})-[:Owns]->(a:Account) RETURN a.id AS id"
    )
    assert params_of(statement) == {"id": 1}


def test_gql_puts_a_space_between_a_colon_and_a_parameter() -> None:
    statement = gql("GRAPH g MATCH (n {id:@id}) RETURN n.id AS id", id=1)
    assert sql_of(statement) == "GRAPH g MATCH (n {id: @id}) RETURN n.id AS id"


def test_gql_escapes_colons_in_literals_and_comments() -> None:
    original = (
        "GRAPH g MATCH (n:N) WHERE n.t = '12:30:00' AND n.u = ' :foo' AND n.r = r'a\\:b' "
        'AND n.s = "x::y" /* :c */ RETURN n.id AS id -- :d\n'
    )
    statement = gql(original)
    assert sql_of(statement) == original
    assert params_of(statement) == {}


def test_gql_does_not_read_parameters_inside_literals_and_comments() -> None:
    statement = gql("GRAPH g MATCH (n) WHERE n.s = '@a' /* @b */ RETURN n.id AS id -- @c\n")
    assert params_of(statement) == {}


def test_gql_converts_a_quoted_parameter_name() -> None:
    statement = gql("GRAPH g MATCH (n {id: @`id`}) RETURN n.id AS id", id=3)
    assert sql_of(statement) == "GRAPH g MATCH (n {id: @id}) RETURN n.id AS id"
    assert params_of(statement) == {"id": 3}


def test_gql_leaves_hints_and_system_variables_alone() -> None:
    original = "@{USE_ADDITIONAL_PARALLELISM=TRUE} GRAPH g MATCH (n:N {id: @id}) RETURN n.id AS id"
    assert sql_of(gql(original, id=1)) == original


def test_gql_reuses_a_parameter_used_twice() -> None:
    statement = gql(
        "GRAPH g MATCH (a {id: @id})-[:E]->(b) WHERE b.id <> @id RETURN b.id AS id", id=1
    )
    assert params_of(statement) == {"id": 1}


def test_gql_accepts_text_with_no_colon_or_parameter() -> None:
    assert (
        sql_of(gql("GRAPH g MATCH (n) RETURN COUNT(*) AS c"))
        == "GRAPH g MATCH (n) RETURN COUNT(*) AS c"
    )


def test_gql_rejects_a_name_text_cannot_bind() -> None:
    with pytest.raises(exc.ArgumentError, match="a b"):
        gql("GRAPH g MATCH (n {id: @`a b`}) RETURN n.id AS id")


def test_gql_rejects_a_value_for_a_parameter_the_text_does_not_have() -> None:
    with pytest.raises(exc.ArgumentError):
        gql("GRAPH g MATCH (n) RETURN n.id AS id", missing=1)


# gql: bind types ----------------------------------------------------------


def test_gql_types_scalar_values_from_the_value() -> None:
    statement = gql(
        "GRAPH g MATCH (n) WHERE n.a = @i AND n.b = @f AND n.c = @s AND n.d = @t AND n.e = @y RETURN n.id AS id",
        i=1,
        f=1.5,
        s="x",
        t=True,
        y=b"\x00",
    )
    types = {key: type(bind.type).__name__ for key, bind in statement._bindparams.items()}
    assert types == {
        "i": "Integer",
        "f": "Double",
        "s": "String",
        "t": "Boolean",
        "y": "LargeBinary",
    }


def test_gql_keeps_a_declared_type_of_a_bindparam() -> None:
    statement = gql("GRAPH g MATCH (n) WHERE n.v = @v RETURN n.id AS id").bindparams(
        bindparam("v", [1.0, 0.0], type_=Vector(2))
    )
    assert isinstance(statement._bindparams["v"].type, Vector)


def test_gql_columns_and_from_statement_work() -> None:
    statement = gql(
        "GRAPH g MATCH (n {id: @id}) RETURN n.id AS id, SAFE_TO_JSON(n) AS node", id=1
    ).columns(id=INT64, node=JSON)
    assert list(statement.selected_columns.keys()) == ["id", "node"]


# graph_table --------------------------------------------------------------


def test_graph_table_compiles_to_a_from_clause() -> None:
    gt = graph_table(
        "FinGraph",
        "MATCH (p:Person {id: @pid})-[:Owns]->(a:Account) RETURN p.id AS person_id, a.id AS account_id",
        column("person_id", INT64),
        column("account_id", INT64),
        name="gt",
    )
    statement = select(gt.c.account_id).where(gt.c.person_id == 1).params(pid=1)

    assert sql_of(statement) == (
        "SELECT gt.account_id \n"
        "FROM GRAPH_TABLE(`FinGraph` MATCH (p:Person {id: @pid})-[:Owns]->(a:Account) "
        "RETURN p.id AS person_id, a.id AS account_id) AS gt \n"
        "WHERE gt.person_id = @person_id_1"
    )
    assert params_of(statement) == {"pid": 1, "person_id_1": 1}


def test_graph_table_quotes_the_graph_and_the_schema() -> None:
    gt = graph_table(
        "Group", "MATCH (n) RETURN n.id AS id", column("id", INT64), schema="my schema"
    )
    assert "GRAPH_TABLE(`my schema`.`Group` MATCH (n) RETURN n.id AS id)" in sql_of(select(gt))


def test_graph_table_cache_keys_differ_by_graph_and_body() -> None:
    def key(graph: str, body: str):
        gt = graph_table(graph, body, column("id", INT64))
        return select(gt)._generate_cache_key()

    assert key("A", "MATCH (n) RETURN n.id AS id") != key("B", "MATCH (n) RETURN n.id AS id")
    assert key("A", "MATCH (n) RETURN n.id AS id") != key("A", "MATCH (m) RETURN m.id AS id")
    assert key("A", "MATCH (n) RETURN n.id AS id") == key("A", "MATCH (n) RETURN n.id AS id")


def test_graph_table_takes_a_gql_body_with_typed_binds() -> None:
    body = gql("MATCH (p:Person) RETURN COSINE_DISTANCE(p.embedding, @v) AS d").bindparams(
        bindparam("v", type_=Vector(2))
    )
    gt = graph_table("g", body, column("d", FLOAT32))
    statement = select(gt.c.d).params(v=[1.0, 0.0])

    assert sql_of(statement) == (
        "SELECT gt.d \nFROM GRAPH_TABLE(`g` MATCH (p:Person) RETURN COSINE_DISTANCE(p.embedding, @v) AS d) AS gt"
    )
    compiled = statement.compile(dialect=DIALECT)
    assert isinstance(compiled.binds["v"].type, Vector)
    assert compiled.construct_params() == {"v": [1.0, 0.0]}


def test_graph_table_needs_a_column() -> None:
    with pytest.raises(exc.ArgumentError, match="column"):
        graph_table("g", "MATCH (n) RETURN n.id AS id")


def test_graph_table_joins_with_a_table() -> None:
    from sqlalchemy import Column, MetaData, Table

    people = Table(
        "Person", MetaData(), Column("id", BigInteger, primary_key=True), Column("name", STRING)
    )
    gt = graph_table(
        "g",
        "MATCH (p:Person)-[:Owns]->(a:Account) RETURN p.id AS person_id, a.id AS account_id",
        column("person_id", INT64),
        column("account_id", INT64),
    )
    statement = select(people.c.name, gt.c.account_id).join(gt, gt.c.person_id == people.c.id)
    assert "FROM Person JOIN GRAPH_TABLE(`g` MATCH (p:Person)-[:Owns]->(a:Account)" in sql_of(
        statement
    )


# quote_identifier ---------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "quoted"),
    [
        ("Person", "`Person`"),
        ("Group", "`Group`"),
        ("a b", "`a b`"),
        ("a`b", "`a\\`b`"),
        ("a\\b", "`a\\\\b`"),
    ],
)
def test_quote_identifier_always_quotes(name: str, quoted: str) -> None:
    assert quote_identifier(name) == quoted


def test_a_quoted_label_survives_gql() -> None:
    label = quote_identifier("Weird:Label")
    statement = gql(f"GRAPH g MATCH (n:{label}) RETURN n.id AS id")
    assert sql_of(statement) == "GRAPH g MATCH (n:`Weird:Label`) RETURN n.id AS id"


def test_text_without_gql_is_what_breaks() -> None:
    # The reason gql() exists: text() reads the label as a parameter.
    assert set(text("GRAPH g MATCH (:Person)-[:Owns]->(a) RETURN a.id AS id").compile().binds) == {
        "Person",
        "Owns",
    }


def test_graph_table_refuses_a_body_that_is_not_text() -> None:
    """``gql(...).columns()`` is a TextualSelect: str() of it would drop its parameters."""
    body = gql("MATCH (p:Person {id: @pid}) RETURN p.id AS id", pid=1).columns(
        column("id", BigInteger)
    )
    with pytest.raises(exc.ArgumentError, match=r"TextualSelect.*not with \.columns"):
        graph_table("G", body, column("id", BigInteger))  # type: ignore[arg-type]


def test_quote_identifier_refuses_an_empty_name() -> None:
    with pytest.raises(ValueError, match="must not be empty"):
        quote_identifier("")


@pytest.mark.parametrize("graph", ["", None])
def test_graph_table_refuses_an_empty_graph_name(graph) -> None:
    with pytest.raises((ValueError, exc.ArgumentError)):
        graph_table(graph, "MATCH (n) RETURN 1 AS x", column("x", BigInteger))
