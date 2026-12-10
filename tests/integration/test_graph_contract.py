"""What Spanner Graph does on the emulator, pinned with raw SQL.

These tests use no aiospanner graph API (there is none yet): they send DDL and
GQL through ``Database`` and record what the emulator accepts, rejects and
returns. ADR-0006 explains each finding. When an emulator upgrade changes one of
them, the test fails and the ADR and the graph features that rely on it need a
second look.

Never add a test that drops, renames or drops a column of a table a graph
uses. Cloud Spanner rejects those statements, but emulator 1.5.60 aborts the
whole process on them (``queryable_property_graph.cc`` CHECK failure), which
also takes down every other test and session that shares the emulator.
"""

import copy
import json
import pathlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from google.cloud.spanner_v1 import TypeCode

from aiospanner import Database, NotSupportedError, ProgrammingError

pytestmark = pytest.mark.integration

FIXTURE = pathlib.Path(__file__).parent.parent / "fixtures" / "property_graphs.json"

TABLES = [
    "CREATE TABLE Person (id INT64 NOT NULL, name STRING(100), age INT64, kind STRING(20),"
    " props JSON) PRIMARY KEY (id)",
    "CREATE TABLE Account (id INT64 NOT NULL, nick STRING(100), blocked BOOL,"
    " create_time TIMESTAMP) PRIMARY KEY (id)",
    "CREATE TABLE PersonOwnAccount (id INT64 NOT NULL, account_id INT64 NOT NULL,"
    " since INT64) PRIMARY KEY (id, account_id)",
    "CREATE TABLE Transfer (id INT64 NOT NULL, to_id INT64 NOT NULL, amount FLOAT64,"
    " note STRING(100)) PRIMARY KEY (id, to_id)",
    "CREATE TABLE Grow (id INT64 NOT NULL, a STRING(20)) PRIMARY KEY (id)",
]

# One graph per grammar form, so a failure names the form.
GRAPHS = {
    "g_min": (
        "CREATE PROPERTY GRAPH g_min NODE TABLES (Person, Account) EDGE TABLES ("
        "PersonOwnAccount KEY (id, account_id) SOURCE KEY (id) REFERENCES Person (id)"
        " DESTINATION KEY (account_id) REFERENCES Account (id))"
    ),
    "g_nonodecols": (
        "CREATE PROPERTY GRAPH g_nonodecols NODE TABLES (Person, Account) EDGE TABLES ("
        "PersonOwnAccount SOURCE KEY (id) REFERENCES Person"
        " DESTINATION KEY (account_id) REFERENCES Account)"
    ),
    "g_alias": (
        "CREATE PROPERTY GRAPH g_alias NODE TABLES ("
        "Person AS P KEY (id) LABEL Human PROPERTIES (name, age),"
        " Account AS A DEFAULT LABEL PROPERTIES ALL COLUMNS EXCEPT (create_time))"
        " EDGE TABLES (PersonOwnAccount AS Owns KEY (id, account_id)"
        " SOURCE KEY (id) REFERENCES P (id) DESTINATION KEY (account_id) REFERENCES A (id)"
        " LABEL Owns PROPERTIES (since))"
    ),
    "g_multi": (
        "CREATE PROPERTY GRAPH g_multi NODE TABLES ("
        "Person LABEL Human PROPERTIES (name) LABEL Entity PROPERTIES (id, name), Account)"
    ),
    "g_noprops": "CREATE PROPERTY GRAPH g_noprops NODE TABLES (Person NO PROPERTIES)",
    "g_expr": (
        "CREATE PROPERTY GRAPH g_expr NODE TABLES ("
        "Person PROPERTIES (CONCAT(name, '!') AS shout, age + 1 AS next_age, id))"
    ),
    "g_semi": (
        "CREATE PROPERTY GRAPH g_semi NODE TABLES ("
        "Person PROPERTIES (CONCAT(name, 'a;b') AS tag, id))"
    ),
    "g_dyn": (
        "CREATE PROPERTY GRAPH g_dyn NODE TABLES ("
        "Person DYNAMIC LABEL (kind) DYNAMIC PROPERTIES (props))"
    ),
    "g_opts": (
        "CREATE PROPERTY GRAPH g_opts NODE TABLES (Person)"
        " OPTIONS (validate_element_key_uniqueness = true)"
    ),
    "g_dup2": (
        "CREATE PROPERTY GRAPH g_dup2 NODE TABLES (Person AS A1 LABEL A, Person AS A2 LABEL B)"
    ),
    "Group": "CREATE PROPERTY GRAPH `Group` NODE TABLES (Person AS `Order`)",
    "FinGraph": (
        "CREATE PROPERTY GRAPH FinGraph NODE TABLES (Person, Account) EDGE TABLES ("
        "PersonOwnAccount KEY (id, account_id) SOURCE KEY (id) REFERENCES Person (id)"
        " DESTINATION KEY (account_id) REFERENCES Account (id) LABEL Owns,"
        "Transfer KEY (id, to_id) SOURCE KEY (id) REFERENCES Account (id)"
        " DESTINATION KEY (to_id) REFERENCES Account (id) LABEL Transfers PROPERTIES (amount))"
    ),
    "g_grow": "CREATE PROPERTY GRAPH g_grow NODE TABLES (Grow)",
}
METADATA = (
    "SELECT PROPERTY_GRAPH_METADATA_JSON FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS"
    " WHERE PROPERTY_GRAPH_NAME = @name"
)


def normalized(metadata: dict[str, Any]) -> dict[str, Any]:
    """Sort what Spanner returns in no stable order, so two reads compare equal.

    The order of ``nodeTables``, ``labels``, ``propertyDeclarations``,
    ``propertyDefinitions`` and of the property names of a label changes
    between runs. ``keyColumns`` and the column lists of a reference keep the
    order of the DDL, and stay as they are.
    """
    result = copy.deepcopy(metadata)
    for kind in ("nodeTables", "edgeTables"):
        for table in result.get(kind, []):
            table["labelNames"].sort()
            table.get("propertyDefinitions", []).sort(key=lambda p: p["propertyDeclarationName"])
        result.get(kind, []).sort(key=lambda t: (t["name"], t["labelNames"]))
    for label in result.get("labels", []):
        label.get("propertyDeclarationNames", []).sort()
    result.get("labels", []).sort(key=lambda label: label["name"])
    result.get("propertyDeclarations", []).sort(key=lambda p: p["name"])
    return result


async def graph_metadata(db: Database, name: str) -> dict[str, Any]:
    result = await db.execute(METADATA, {"name": name})
    assert len(result) == 1, f"graph {name!r} not found"
    return result.rows[0][0]


@pytest_asyncio.fixture(scope="module", loop_scope="session", params=["native", "threaded"])
async def db(request: pytest.FixtureRequest, spanner_database_factory) -> AsyncIterator[Database]:
    """A database per backend with the tables, every graph above and some rows."""
    path = await spanner_database_factory(TABLES)
    database = Database.from_path(path, backend=request.param)
    await database.open()
    await database.update_ddl(list(GRAPHS.values()))  # tables exist, graphs in one batch
    await database.insert("Person", ["id", "name", "age"], [[1, "Ana", 30], [2, "Bo", 40]])
    await database.insert(
        "Account",
        ["id", "nick", "blocked"],
        [[10, "main", False], [20, "save", True], [30, "joint", False]],
    )
    await database.insert(
        "PersonOwnAccount",
        ["id", "account_id", "since"],
        [[1, 10, 2020], [1, 20, 2021], [2, 30, 2022]],
    )
    await database.insert(
        "Transfer", ["id", "to_id", "amount"], [[10, 20, 5.5], [20, 30, 7.25], [10, 30, 1.0]]
    )
    yield database
    await database.close()
    await spanner_database_factory.drop(path)


# --- DDL ---------------------------------------------------------------


async def test_ddl_batches_mix_tables_and_graphs(spanner_database_factory) -> None:
    path = await spanner_database_factory()
    database = Database.from_path(path)
    await database.open()
    try:
        await database.update_ddl(
            [
                "CREATE TABLE T (id INT64 NOT NULL) PRIMARY KEY (id)",
                "CREATE PROPERTY GRAPH tg NODE TABLES (T)",
            ]
        )
        # The graph goes first: Spanner refuses (and the emulator aborts on) a
        # DROP TABLE while a graph uses the table.
        await database.update_ddl(["DROP PROPERTY GRAPH tg", "DROP TABLE T"])
        result = await database.execute("SELECT COUNT(*) FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS")
        assert result.rows == [(0,)]
    finally:
        await database.close()
        await spanner_database_factory.drop(path)


async def test_every_grammar_form_is_accepted_and_listed(db: Database) -> None:
    result = await db.execute(
        "SELECT PROPERTY_GRAPH_SCHEMA, PROPERTY_GRAPH_NAME FROM INFORMATION_SCHEMA.PROPERTY_GRAPHS"
    )
    assert set(GRAPHS) <= {name for _, name in result.rows}  # the view test adds another
    assert {schema for schema, _ in result.rows} == {""}  # the default schema is ''


async def test_graphs_stay_out_of_information_schema_tables(db: Database) -> None:
    result = await db.execute(
        "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES"
        " WHERE TABLE_SCHEMA = '' AND TABLE_TYPE = 'BASE TABLE'"
    )
    assert {name for (name,) in result.rows} == {
        "Person", "Account", "PersonOwnAccount", "Transfer", "Grow"
    }  # fmt: skip


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        (
            "CREATE OR REPLACE PROPERTY GRAPH IF NOT EXISTS bad NODE TABLES (Person)",
            "cannot be used with other existence modifiers",
        ),
        (
            "CREATE PROPERTY GRAPH bad NODE TABLES (Person LABEL A, Person LABEL B)",
            "defined more than once",
        ),
        ("CREATE PROPERTY GRAPH Person NODE TABLES (Account)", "Duplicate name in schema"),
        ("CREATE PROPERTY GRAPH g_min NODE TABLES (Person)", "Duplicate name in schema"),
        ("DROP PROPERTY GRAPH missing", "not found"),
        # A dynamic label needs a table of its kind to itself (the documentation says so too).
        (
            "CREATE PROPERTY GRAPH bad_dyn_node NODE TABLES (Person DYNAMIC LABEL (kind), Account)",
            "more than one node table when using dynamic labels",
        ),
        (
            "CREATE PROPERTY GRAPH bad_dyn_edge NODE TABLES (Account) EDGE TABLES ("
            "Transfer KEY (id, to_id) SOURCE KEY (id) REFERENCES Account (id)"
            " DESTINATION KEY (to_id) REFERENCES Account (id) DYNAMIC LABEL (note),"
            " PersonOwnAccount SOURCE KEY (id) REFERENCES Account (id)"
            " DESTINATION KEY (account_id) REFERENCES Account (id))",
            "more than one edge table when using dynamic labels",
        ),
    ],
)
async def test_invalid_ddl_is_a_programming_error(
    db: Database, statement: str, message: str
) -> None:
    with pytest.raises(ProgrammingError, match=message):
        await db.update_ddl([statement])


async def test_dynamic_properties_can_sit_next_to_other_node_tables(db: Database) -> None:
    """Only dynamic labels need a table to themselves: the documentation is silent on properties."""
    await db.update_ddl(
        [
            "CREATE PROPERTY GRAPH g_dynprops_mixed NODE TABLES (Person DYNAMIC PROPERTIES (props), Account)"
        ]
    )
    await db.update_ddl(["DROP PROPERTY GRAPH g_dynprops_mixed"])


async def test_if_exists_and_if_not_exists_are_idempotent(db: Database) -> None:
    await db.update_ddl(["DROP PROPERTY GRAPH IF EXISTS missing"])
    await db.update_ddl(["CREATE PROPERTY GRAPH IF NOT EXISTS g_min NODE TABLES (Person)"])
    assert len((await db.execute(METADATA, {"name": "g_min"})).rows[0][0]["edgeTables"]) == 1


async def test_label_and_property_options_are_rejected_by_the_emulator(db: Database) -> None:
    # The reference documents OPTIONS (description, synonyms) on labels and
    # properties; emulator 1.5.60 does not parse them.
    with pytest.raises(ProgrammingError, match="OPTIONS clause is not supported for labels"):
        await db.update_ddl(
            [
                "CREATE PROPERTY GRAPH lopts NODE TABLES"
                " (Person DEFAULT LABEL OPTIONS (description = 'people'))"
            ]
        )


async def test_graph_in_a_named_schema_is_not_implemented_by_the_emulator(db: Database) -> None:
    await db.update_ddl(["CREATE SCHEMA s"])
    with pytest.raises(NotSupportedError, match="GetPropertyGraph is not implemented"):
        await db.update_ddl(["CREATE PROPERTY GRAPH s.in_schema NODE TABLES (Person)"])


async def test_a_view_needs_an_explicit_key(db: Database) -> None:
    await db.update_ddl(
        [
            "CREATE VIEW PersonView SQL SECURITY INVOKER AS"
            " SELECT p.id AS id, p.name AS name FROM Person AS p"
        ]
    )
    with pytest.raises(
        ProgrammingError, match="graph element table keys must be explicitly defined"
    ):
        await db.update_ddl(["CREATE PROPERTY GRAPH gv NODE TABLES (PersonView)"])
    await db.update_ddl(["CREATE PROPERTY GRAPH gv NODE TABLES (PersonView KEY (id))"])
    result = await db.execute("GRAPH gv MATCH (v:PersonView) RETURN v.name AS n")
    assert sorted(result.rows) == [("Ana",), ("Bo",)]


async def test_graph_ddl_is_rejected_on_postgresql(spanner_pg_database_path) -> None:
    database = Database.from_path(spanner_pg_database_path)
    await database.open()
    try:
        await database.update_ddl(["CREATE TABLE person (id bigint primary key)"])
        with pytest.raises(ProgrammingError, match="syntax error at or near"):
            await database.update_ddl(["CREATE PROPERTY GRAPH g NODE TABLES (person)"])
        with pytest.raises(ProgrammingError, match="property_graphs"):
            await database.execute("SELECT * FROM information_schema.property_graphs")
    finally:
        await database.close()


# --- INFORMATION_SCHEMA.PROPERTY_GRAPHS ----------------------------------


@pytest.mark.parametrize("name", sorted(json.loads(FIXTURE.read_text())))
async def test_metadata_json_matches_the_recorded_fixture(db: Database, name: str) -> None:
    recorded = json.loads(FIXTURE.read_text())[name]
    live = await graph_metadata(db, name)
    assert isinstance(live, dict)  # decoded on both backends
    assert normalized(live) == normalized(recorded)


async def test_metadata_json_surprises(db: Database) -> None:
    """The three facts a reflection-based comparison has to live with."""
    alias = await graph_metadata(db, "g_alias")
    # 1. ``AS alias`` is not an element name: ``name`` is the table. The alias
    # survives only inside the edges' node references and as a default label.
    assert {t["name"] for t in alias["nodeTables"]} == {"Person", "Account"}
    assert alias["edgeTables"][0]["sourceNodeTable"]["nodeTableName"] == "P"
    assert alias["edgeTables"][0]["destinationNodeTable"]["nodeTableName"] == "A"
    assert sorted(label for t in alias["nodeTables"] for label in t["labelNames"]) == ["A", "Human"]

    twice = await graph_metadata(db, "g_dup2")  # two elements, one table
    assert [t["name"] for t in twice["nodeTables"]] == ["Person", "Person"]
    assert sorted(t["labelNames"][0] for t in twice["nodeTables"]) == ["A", "B"]

    # 2. ``ALL COLUMNS`` is expanded when the graph is defined.
    account = next(t for t in alias["nodeTables"] if t["name"] == "Account")
    assert sorted(p["propertyDeclarationName"] for p in account["propertyDefinitions"]) == [
        "blocked", "id", "nick",
    ]  # fmt: skip

    # 3. ``NO PROPERTIES`` has no property keys at all.
    bare = await graph_metadata(db, "g_noprops")
    assert "propertyDefinitions" not in bare["nodeTables"][0]
    assert "propertyDeclarations" not in bare
    assert bare["labels"] == [{"name": "Person"}]  # and so does its label

    # Expressions come back as written, minus the alias.
    expr = await graph_metadata(db, "g_expr")
    definitions = {
        p["propertyDeclarationName"]: p["valueExpressionSql"]
        for p in expr["nodeTables"][0]["propertyDefinitions"]
    }
    assert definitions == {"shout": "CONCAT(name, '!')", "next_age": "age + 1", "id": "id"}

    dynamic = await graph_metadata(db, "g_dyn")
    assert dynamic["nodeTables"][0]["dynamicLabelExpr"] == "kind"
    assert dynamic["nodeTables"][0]["dynamicPropertyExpr"] == "props"


async def test_all_columns_does_not_follow_add_column(db: Database) -> None:
    await db.update_ddl(["ALTER TABLE Grow ADD COLUMN b STRING(20)"])

    def exposed(metadata: dict[str, Any]) -> list[str]:
        definitions = metadata["nodeTables"][0]["propertyDefinitions"]
        return sorted(p["propertyDeclarationName"] for p in definitions)

    assert exposed(await graph_metadata(db, "g_grow")) == ["a", "id"]
    with pytest.raises(ProgrammingError, match="Property b is not exposed"):
        await db.execute("GRAPH g_grow MATCH (g:Grow) RETURN g.b")

    await db.update_ddl(["CREATE OR REPLACE PROPERTY GRAPH g_grow NODE TABLES (Grow)"])
    assert exposed(await graph_metadata(db, "g_grow")) == ["a", "b", "id"]
    assert (await db.execute("GRAPH g_grow MATCH (g:Grow) RETURN g.b")).rows == []


async def test_dropping_a_column_no_graph_exposes_is_allowed(db: Database) -> None:
    # Transfer.note is not among the PROPERTIES of FinGraph's Transfers edge.
    await db.update_ddl(["ALTER TABLE Transfer DROP COLUMN note"])
    count = await db.execute("GRAPH FinGraph MATCH ()-[t:Transfers]->() RETURN COUNT(*) AS n")
    assert count.rows == [(3,)]


async def test_changing_the_type_of_a_column_is_rejected(db: Database) -> None:
    with pytest.raises(ProgrammingError, match="Cannot change type of column"):
        await db.update_ddl(["ALTER TABLE Person ALTER COLUMN age STRING(10)"])


# --- GQL ---------------------------------------------------------------


async def test_gql_runs_through_execute_with_native_parameters(db: Database) -> None:
    result = await db.execute(
        "GRAPH FinGraph MATCH (:Person {id: @id})-[:Owns]->(a:Account) RETURN a.id AS id",
        {"id": 1},
    )
    assert sorted(result.rows) == [(10,), (20,)]
    assert [column.type.code for column in result.columns] == [TypeCode.INT64]


async def test_a_statement_hint_may_precede_graph(db: Database) -> None:
    result = await db.execute(
        "@{USE_ADDITIONAL_PARALLELISM=false} GRAPH FinGraph MATCH (p:Person) RETURN p.id AS id"
    )
    assert sorted(result.rows) == [(1,), (2,)]


async def test_the_emulator_ignores_order_by_inside_gql(db: Database) -> None:
    # Emulator 1.5.60 returns the rows of a GQL ``ORDER BY ... [ASC|DESC]`` in an
    # arbitrary order. An ``ORDER BY`` of the enclosing SQL query is honored, so
    # sort there (``GRAPH_TABLE``) or in Python, and never assert an order that
    # only a GQL ``ORDER BY`` produces.
    outer = await db.execute(
        "SELECT id FROM GRAPH_TABLE(FinGraph MATCH (a:Account) RETURN a.id AS id) ORDER BY id DESC"
    )
    assert outer.rows == [(30,), (20,), (10,)]
    inner = await db.execute("GRAPH FinGraph MATCH (a:Account) RETURN a.id AS id ORDER BY id DESC")
    assert sorted(inner.rows) == [(10,), (20,), (30,)]


async def test_quantified_paths_and_any_shortest(db: Database) -> None:
    result = await db.execute(
        "GRAPH FinGraph MATCH ANY SHORTEST (a:Account {id: 10})-[:Transfers]->{1,3}"
        "(b:Account {id: 30}) RETURN b.id AS id"
    )
    assert result.rows == [(30,)]


async def test_elements_and_paths_come_back_as_json(db: Database) -> None:
    node = (
        await db.execute("GRAPH FinGraph MATCH (p:Person {id: 1}) RETURN SAFE_TO_JSON(p) AS n")
    ).rows[0][0]
    assert set(node) == {"identifier", "kind", "labels", "properties"}
    assert node["kind"] == "node"
    assert node["labels"] == ["Person"]
    assert node["properties"] == {"id": 1, "name": "Ana", "age": 30, "kind": None, "props": None}

    edge = (
        await db.execute(
            "GRAPH FinGraph MATCH (:Account {id: 10})-[t:Transfers]->(:Account {id: 20})"
            " RETURN SAFE_TO_JSON(t) AS e"
        )
    ).rows[0][0]
    assert set(edge) == {
        "identifier", "kind", "labels", "properties",
        "source_node_identifier", "destination_node_identifier",
    }  # fmt: skip
    assert edge["kind"] == "edge"
    assert edge["properties"] == {"amount": 5.5}  # only the declared PROPERTIES

    row = (
        await db.execute(
            "GRAPH FinGraph MATCH p = (a:Account {id: 10})-[:Transfers]->(b:Account {id: 20})"
            " RETURN SAFE_TO_JSON(p) AS p, PATH_LENGTH(p) AS n, LABELS(a) AS labels, ELEMENT_ID(a) AS eid"
        )
    ).rows[0]
    path, length, labels, element_id = row
    assert [element["kind"] for element in path] == ["node", "edge", "node"]
    assert (length, labels, element_id == path[0]["identifier"]) == (1, ["Account"], True)


async def test_graph_elements_cannot_be_returned(db: Database) -> None:
    with pytest.raises(ProgrammingError, match="Returning graph-typed column is not supported"):
        await db.execute("GRAPH FinGraph MATCH (p:Person) RETURN p")


async def test_gql_runs_in_read_write_transactions(db: Database) -> None:
    async def count(tx):
        result = await tx.execute_sql(
            "GRAPH FinGraph MATCH (p:Person) RETURN COUNT(*) AS n", None, None
        )
        return list(result.rows)

    assert await db.run_in_transaction(count) == [(2,)]


# --- GRAPH_TABLE ---------------------------------------------------------


async def test_graph_table_joins_with_tables_and_takes_parameters(db: Database) -> None:
    result = await db.execute(
        "SELECT p.name, gt.acct FROM Person AS p JOIN GRAPH_TABLE(FinGraph MATCH"
        " (x:Person {id: @pid})-[:Owns]->(a:Account) RETURN x.id AS pid, a.nick AS acct) AS gt"
        " ON gt.pid = p.id ORDER BY gt.acct",
        {"pid": 1},
    )
    assert result.rows == [("Ana", "main"), ("Ana", "save")]


async def test_graph_table_needs_no_alias_and_works_in_a_cte(db: Database) -> None:
    bare = await db.execute(
        "SELECT * FROM GRAPH_TABLE(FinGraph MATCH (p:Person) RETURN p.id AS id) ORDER BY id"
    )
    assert bare.rows == [(1,), (2,)]
    cte = await db.execute(
        "WITH t AS (SELECT * FROM GRAPH_TABLE(FinGraph MATCH (p:Person) RETURN p.id AS id)) SELECT COUNT(*) FROM t"
    )
    assert cte.rows == [(2,)]


async def test_where_over_graph_table_columns_fails_on_the_emulator(db: Database) -> None:
    # A predicate of the enclosing query on a column of GRAPH_TABLE is rejected,
    # in a plain query and in a subquery. The same predicate in a join condition,
    # in a CTE's outer query and inside the MATCH works, so a filter goes there.
    body = "GRAPH_TABLE(FinGraph MATCH (p:Person) RETURN p.id AS id, p.name AS name)"
    with pytest.raises(ProgrammingError, match="Failed to find column"):
        await db.execute(f"SELECT id FROM {body} AS t WHERE t.name = 'Ana'")
    with pytest.raises(ProgrammingError, match="Failed to find column"):
        await db.execute(f"SELECT * FROM (SELECT id, name FROM {body} AS t) WHERE name = 'Ana'")
    cte = await db.execute(f"WITH t AS (SELECT * FROM {body}) SELECT id FROM t WHERE name = 'Ana'")
    assert cte.rows == [(1,)]


async def test_graph_table_cannot_return_an_element_on_the_emulator(db: Database) -> None:
    # The reference allows ``RETURN n`` inside GRAPH_TABLE and ``gt.n.name`` outside it.
    with pytest.raises(ProgrammingError, match="Returning graph-typed column is not supported"):
        await db.execute("SELECT * FROM GRAPH_TABLE(FinGraph MATCH (p:Person) RETURN p)")


async def test_gql_is_not_a_subquery(db: Database) -> None:
    with pytest.raises(ProgrammingError, match="Syntax error"):
        await db.execute("SELECT * FROM (GRAPH FinGraph MATCH (p:Person) RETURN p.id AS id)")
