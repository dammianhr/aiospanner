"""Property graph definitions, their DDL and the ``MetaData`` hooks.

The DDL is compared with the statements the emulator accepted in
``tests/integration/test_graph_contract.py``. The hooks run against a mock
engine, so the order of the statements is checked without a database.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import BigInteger, Column, MetaData, String, Table, create_mock_engine, exc, func

from aiospanner.sqlalchemy import (
    AllColumns,
    CreatePropertyGraph,
    DefaultLabel,
    DropPropertyGraph,
    EdgeTable,
    GraphLabel,
    NodeReference,
    NodeTable,
    NoProperties,
    Properties,
    PropertyGraph,
    SpannerDialect,
    SpannerPGDialect,
    graph_table,
    property_graphs,
)
from aiospanner.sqlalchemy import property_graph as module

URLS = {
    "googlesql": "spanner+aiospanner:///projects/p/instances/i/databases/d",
    "postgresql": "spanner+aiospanner:///projects/p/instances/i/databases/d?dialect=postgresql",
}


def tables(metadata: MetaData) -> tuple[Table, Table, Table]:
    person = Table(
        "Person",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("name", String(100)),
        Column("age", BigInteger),
        Column("kind", String(20)),
    )
    account = Table(
        "Account",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("nick", String(100)),
        Column("created", BigInteger),
    )
    owns = Table(
        "PersonOwnAccount",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("account_id", BigInteger, primary_key=True, autoincrement=False),
        Column("since", BigInteger),
    )
    return person, account, owns


def sql(element, dialect=None) -> str:
    return str(element.compile(dialect=dialect or SpannerDialect()))


def minimal(metadata: MetaData | None = None, name: str = "g") -> PropertyGraph:
    metadata = metadata or MetaData()
    person, account, owns = tables(metadata)
    return PropertyGraph(
        name,
        metadata,
        [NodeTable(person), NodeTable(account)],
        [
            EdgeTable(
                owns,
                key=["id", "account_id"],
                source=NodeReference("Person", ["id"], ["id"]),
                destination=NodeReference("Account", ["account_id"], ["id"]),
            )
        ],
    )


# --- DDL: the forms the emulator accepts ----------------------------------------


def test_the_minimal_graph() -> None:
    graph = minimal()
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH g NODE TABLES (Person, Account) EDGE TABLES ("
        "PersonOwnAccount KEY (id, account_id) SOURCE KEY (id) REFERENCES Person (id) "
        "DESTINATION KEY (account_id) REFERENCES Account (id))"
    )


def test_a_reference_without_node_columns() -> None:
    metadata = MetaData()
    person, account, owns = tables(metadata)
    graph = PropertyGraph(
        "g",
        metadata,
        [NodeTable(person), NodeTable(account)],
        [
            EdgeTable(
                owns,
                source=NodeReference("Person", ["id"]),
                destination=NodeReference(NodeTable(account), ["account_id"]),
            )
        ],
    )
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH g NODE TABLES (Person, Account) EDGE TABLES ("
        "PersonOwnAccount SOURCE KEY (id) REFERENCES Person "
        "DESTINATION KEY (account_id) REFERENCES Account)"
    )


def test_aliases_labels_and_properties() -> None:
    metadata = MetaData()
    person, account, owns = tables(metadata)
    graph = PropertyGraph(
        "g_alias",
        metadata,
        [
            NodeTable(
                person,
                alias="P",
                key=["id"],
                labels=[GraphLabel("Human", Properties("name", person.c.age))],
            ),
            NodeTable(
                account,
                alias="A",
                labels=[DefaultLabel(AllColumns(except_=[account.c.created]))],
            ),
        ],
        [
            EdgeTable(
                owns,
                alias="Owns",
                key=["id", "account_id"],
                source=NodeReference("P", ["id"], ["id"]),
                destination=NodeReference("A", ["account_id"], ["id"]),
                labels=[GraphLabel("Owns", Properties("since"))],
            )
        ],
    )
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH g_alias NODE TABLES ("
        "Person AS P KEY (id) LABEL Human PROPERTIES (name, age), "
        "Account AS A DEFAULT LABEL PROPERTIES ALL COLUMNS EXCEPT (created)) "
        "EDGE TABLES (PersonOwnAccount AS Owns KEY (id, account_id) "
        "SOURCE KEY (id) REFERENCES P (id) DESTINATION KEY (account_id) REFERENCES A (id) "
        "LABEL Owns PROPERTIES (since))"
    )


def test_several_labels_and_no_properties() -> None:
    metadata = MetaData()
    person, account, _ = tables(metadata)
    graph = PropertyGraph(
        "g",
        metadata,
        [
            NodeTable(
                person,
                labels=[
                    GraphLabel("Human", Properties("name")),
                    GraphLabel("Entity", Properties("id", "name")),
                ],
            ),
            NodeTable(account, properties=NoProperties()),
        ],
    )
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH g NODE TABLES ("
        "Person LABEL Human PROPERTIES (name) LABEL Entity PROPERTIES (id, name), "
        "Account NO PROPERTIES)"
    )


def test_a_label_with_all_columns_renders_no_clause() -> None:
    metadata = MetaData()
    person, _, _ = tables(metadata)
    graph = PropertyGraph("g", metadata, [NodeTable(person, labels=[GraphLabel("Human")])])
    assert (
        sql(CreatePropertyGraph(graph))
        == "CREATE PROPERTY GRAPH g NODE TABLES (Person LABEL Human)"
    )


def test_bare_properties() -> None:
    metadata = MetaData()
    person, account, _ = tables(metadata)
    graph = PropertyGraph(
        "g",
        metadata,
        [
            NodeTable(person, properties=Properties("id", "name")),
            NodeTable(account, properties=AllColumns()),
        ],
    )
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH g NODE TABLES ("
        "Person PROPERTIES (id, name), Account PROPERTIES ALL COLUMNS)"
    )


def test_expression_properties_render_their_values() -> None:
    metadata = MetaData()
    person, _, _ = tables(metadata)
    graph = PropertyGraph(
        "g_expr",
        metadata,
        [
            NodeTable(
                person,
                properties=Properties(
                    "id",
                    shout=func.concat(person.c.name, "!"),
                    next_age=person.c.age + 1,
                    tag=func.concat(person.c.name, "a;b"),
                ),
            )
        ],
    )
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH g_expr NODE TABLES (Person PROPERTIES (id, "
        "concat(name, '!') AS shout, age + 1 AS next_age, concat(name, 'a;b') AS tag))"
    )


def test_dynamic_label_and_properties() -> None:
    metadata = MetaData()
    person, _, _ = tables(metadata)
    graph = PropertyGraph(
        "g_dyn",
        metadata,
        [NodeTable(person, dynamic_label=person.c.kind, dynamic_properties="props")],
    )
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH g_dyn NODE TABLES (Person DYNAMIC LABEL (kind) DYNAMIC PROPERTIES (props))"
    )


def test_the_same_table_twice_with_aliases() -> None:
    metadata = MetaData()
    person, _, _ = tables(metadata)
    graph = PropertyGraph(
        "g_dup2",
        metadata,
        [
            NodeTable(person, alias="A1", labels=[GraphLabel("A")]),
            NodeTable(person, alias="A2", labels=[GraphLabel("B")]),
        ],
    )
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH g_dup2 NODE TABLES (Person AS A1 LABEL A, Person AS A2 LABEL B)"
    )


def test_graph_options() -> None:
    metadata = MetaData()
    person, _, _ = tables(metadata)
    graph = PropertyGraph(
        "g",
        metadata,
        [NodeTable(person)],
        validate_element_key_uniqueness=True,
        allow_view_with_volatile_column=False,
    )
    assert sql(CreatePropertyGraph(graph)).endswith(
        " OPTIONS (validate_element_key_uniqueness = true, allow_view_with_volatile_column = false)"
    )


def test_reserved_words_are_quoted() -> None:
    metadata = MetaData()
    person, _, _ = tables(metadata)
    graph = PropertyGraph("Group", metadata, [NodeTable(person, alias="Order")])
    assert sql(CreatePropertyGraph(graph)) == (
        "CREATE PROPERTY GRAPH `Group` NODE TABLES (Person AS `Order`)"
    )


def test_tables_given_as_names() -> None:
    metadata = MetaData()
    graph = PropertyGraph("g", metadata, [NodeTable("Person"), NodeTable("Account")])
    assert (
        sql(CreatePropertyGraph(graph)) == "CREATE PROPERTY GRAPH g NODE TABLES (Person, Account)"
    )


def test_create_or_replace_and_if_not_exists() -> None:
    graph = minimal()
    assert sql(CreatePropertyGraph(graph, or_replace=True)).startswith(
        "CREATE OR REPLACE PROPERTY GRAPH g "
    )
    assert sql(CreatePropertyGraph(graph, if_not_exists=True)).startswith(
        "CREATE PROPERTY GRAPH IF NOT EXISTS g "
    )
    with pytest.raises(exc.ArgumentError, match="cannot be used together"):
        CreatePropertyGraph(graph, or_replace=True, if_not_exists=True)


def test_drop() -> None:
    graph = minimal()
    assert sql(DropPropertyGraph(graph)) == "DROP PROPERTY GRAPH g"
    assert (
        sql(DropPropertyGraph("Group", if_exists=True)) == "DROP PROPERTY GRAPH IF EXISTS `Group`"
    )


def test_str_prints_the_spanner_text() -> None:
    assert str(CreatePropertyGraph(minimal())).startswith("CREATE PROPERTY GRAPH g NODE TABLES")
    assert str(DropPropertyGraph("g")) == "DROP PROPERTY GRAPH g"


def test_postgresql_dialect_cannot_compile_it() -> None:
    with pytest.raises(exc.CompileError, match="PostgreSQL"):
        sql(CreatePropertyGraph(minimal()), SpannerPGDialect())
    with pytest.raises(exc.CompileError, match="PostgreSQL"):
        sql(DropPropertyGraph("g"), SpannerPGDialect())


def test_other_dialects_cannot_compile_it() -> None:
    from sqlalchemy.dialects import sqlite

    with pytest.raises(exc.CompileError, match="Spanner DDL"):
        sql(CreatePropertyGraph(minimal()), sqlite.dialect())


# --- validation ---------------------------------------------------------------------


def test_labels_and_bare_properties_are_exclusive() -> None:
    with pytest.raises(exc.ArgumentError, match="not both"):
        NodeTable("Person", labels=[GraphLabel("A")], properties=NoProperties())


def test_a_label_cannot_repeat_and_there_is_one_default_label() -> None:
    with pytest.raises(exc.ArgumentError, match="label twice"):
        NodeTable("Person", labels=[GraphLabel("A"), GraphLabel("A")])
    with pytest.raises(exc.ArgumentError, match="more than one DefaultLabel"):
        NodeTable("Person", labels=[DefaultLabel(), DefaultLabel()])


def test_element_names_are_unique() -> None:
    with pytest.raises(exc.ArgumentError, match="unique"):
        PropertyGraph("g", MetaData(), [NodeTable("Person"), NodeTable("Person")])
    PropertyGraph("g", MetaData(), [NodeTable("Person", alias="A"), NodeTable("Person", alias="B")])


def test_an_edge_refers_to_a_declared_node() -> None:
    edge = EdgeTable(
        "Owns", source=NodeReference("Person", ["id"]), destination=NodeReference("Ghost", ["gid"])
    )
    with pytest.raises(exc.ArgumentError, match="'Ghost', which is not a node table"):
        PropertyGraph("g", MetaData(), [NodeTable("Person")], [edge])


def test_a_graph_needs_a_node_table() -> None:
    with pytest.raises(exc.ArgumentError, match="needs a node table"):
        PropertyGraph("g", MetaData(), [])


def test_a_dynamic_label_table_is_the_only_one_of_its_kind() -> None:
    """The documentation: "You can only have one node table if a dynamic label is used"."""
    with pytest.raises(exc.ArgumentError, match="must be the only node table"):
        PropertyGraph(
            "g",
            MetaData(),
            [NodeTable("A", dynamic_label="k"), NodeTable("B", dynamic_label="k")],
        )
    with pytest.raises(exc.ArgumentError, match="must be the only node table"):
        PropertyGraph("g", MetaData(), [NodeTable("A", dynamic_label="k"), NodeTable("B")])
    with pytest.raises(exc.ArgumentError, match="must be the only edge table"):
        PropertyGraph(
            "g",
            MetaData(),
            [NodeTable("N")],
            [
                EdgeTable(
                    "E1",
                    dynamic_label="k",
                    source=NodeReference("N", ["a"]),
                    destination=NodeReference("N", ["b"]),
                ),
                EdgeTable(
                    "E2",
                    source=NodeReference("N", ["a"]),
                    destination=NodeReference("N", ["b"]),
                ),
            ],
        )


def test_a_dynamic_label_next_to_the_other_kind_is_fine() -> None:
    PropertyGraph(
        "g",
        MetaData(),
        [NodeTable("N", dynamic_label="k")],
        [
            EdgeTable(
                "E",
                source=NodeReference("N", ["a"]),
                destination=NodeReference("N", ["b"]),
            )
        ],
    )


def test_names_ignore_case() -> None:
    metadata = MetaData()
    tables(metadata)
    with pytest.raises(exc.ArgumentError, match="name of a table"):
        PropertyGraph("person", metadata, [NodeTable("Account")])
    PropertyGraph("g", metadata, [NodeTable("Account")])
    with pytest.raises(exc.ArgumentError, match="ignore case"):
        PropertyGraph("G", metadata, [NodeTable("Account")])
    with pytest.raises(exc.ArgumentError, match="must be unique"):
        PropertyGraph(
            "h", MetaData(), [NodeTable("Person", alias="P"), NodeTable("Account", alias="p")]
        )
    with pytest.raises(exc.ArgumentError, match="not a node table"):
        PropertyGraph(
            "h",
            MetaData(),
            [NodeTable("Person", alias="P")],
            [
                EdgeTable(
                    "E",
                    source=NodeReference("Q", ["a"]),
                    destination=NodeReference("p", ["b"]),
                )
            ],
        )
    PropertyGraph(
        "h2",
        MetaData(),
        [NodeTable("Person", alias="P")],
        [EdgeTable("E", source=NodeReference("p", ["a"]), destination=NodeReference("P", ["b"]))],
    )


def test_properties_accepts_a_property_named_self() -> None:
    from sqlalchemy import literal_column

    properties = Properties("id", self=literal_column("1"))
    assert [name for name, _ in properties.expressions] == ["self"]


def test_a_graph_cannot_have_a_table_name() -> None:
    metadata = MetaData()
    tables(metadata)
    with pytest.raises(exc.ArgumentError, match="name of a table"):
        PropertyGraph("Person", metadata, [NodeTable("Account")])


def test_a_graph_registers_once() -> None:
    metadata = MetaData()
    minimal(metadata)
    with pytest.raises(exc.ArgumentError, match="already"):
        PropertyGraph("g", metadata, [NodeTable("Person")])


def test_a_table_in_a_named_schema_is_refused() -> None:
    table = Table("T", MetaData(), Column("id", BigInteger, primary_key=True), schema="s")
    with pytest.raises(exc.ArgumentError, match="named schema"):
        NodeTable(table)


@pytest.mark.parametrize(
    "build",
    [
        lambda: NodeTable(""),
        lambda: NodeTable("T", key="id"),
        lambda: NodeTable("T", properties="id"),
        lambda: NodeReference("N", []),
        lambda: NodeReference("N", ["a"], ["b", "c"]),
        lambda: Properties(),
        lambda: Properties("a", a=func.now()),
        lambda: Properties(x="not an expression"),
        lambda: AllColumns(except_="id"),
        lambda: EdgeTable("E", source="x", destination=NodeReference("N", ["a"])),
        lambda: GraphLabel(""),
    ],
)
def test_bad_arguments_raise_argument_error(build) -> None:
    with pytest.raises(exc.ArgumentError):
        build()


def test_definitions_are_immutable() -> None:
    label = GraphLabel("A")
    with pytest.raises(AttributeError):
        label.name = "B"  # type: ignore[misc]
    with pytest.raises(AttributeError):
        NodeReference("N", ["a"]).node = "M"  # type: ignore[misc]


# --- registry and to_metadata ----------------------------------------------------------


def test_property_graphs_lists_the_registry() -> None:
    metadata = MetaData()
    graph = minimal(metadata)
    assert property_graphs(metadata) == {"g": graph}
    assert property_graphs(MetaData()) == {}


def test_to_metadata_copies_the_graph_over_the_target_tables() -> None:
    source = MetaData()
    person, _, _ = tables(source)
    graph = PropertyGraph(
        "g",
        source,
        [NodeTable(person, properties=Properties("id", shout=func.concat(person.c.name, "!")))],
    )
    target = MetaData()
    tables(target)
    copy = graph.to_metadata(target)

    assert property_graphs(target) == {"g": copy}
    assert copy is not graph
    assert sql(CreatePropertyGraph(copy)) == sql(CreatePropertyGraph(graph))
    assert copy.node_tables[0].table is target.tables["Person"]
    (_, expression) = copy.node_tables[0].properties.expressions[0]
    assert {column.table for column in expression.get_children() if hasattr(column, "table")} <= {
        target.tables["Person"]
    }


def test_to_metadata_renames_and_needs_the_tables() -> None:
    graph = minimal()
    with pytest.raises(exc.ArgumentError, match="not in the target"):
        graph.to_metadata(MetaData())
    target = MetaData()
    tables(target)
    assert graph.to_metadata(target, name="h").name == "h"


def test_graph_table_takes_a_property_graph() -> None:
    from sqlalchemy import column, select

    from aiospanner.sqlalchemy import INT64

    graph = minimal()
    gt = graph_table(graph, "MATCH (p:Person) RETURN p.id AS id", column("id", INT64))
    assert "GRAPH_TABLE(`g` MATCH (p:Person) RETURN p.id AS id)" in sql(select(gt))


# --- hooks ---------------------------------------------------------------------------------


def statements(metadata: MetaData, url: str, action: str, **kw) -> list[str]:
    found: list[str] = []

    def dump(element, *args, **kwargs) -> None:
        found.append(str(element.compile(dialect=engine.dialect)).strip())

    engine = create_mock_engine(url, dump)
    getattr(metadata, action)(engine, **kw)
    return found


def test_create_all_creates_the_graph_after_its_tables() -> None:
    metadata = MetaData()
    minimal(metadata)
    found = statements(metadata, URLS["googlesql"], "create_all", checkfirst=False)

    heads = [s.split(" (")[0] for s in found]
    assert sorted(heads[:3]) == [
        "CREATE TABLE Account",
        "CREATE TABLE Person",
        "CREATE TABLE PersonOwnAccount",
    ]
    assert heads[3] == "CREATE PROPERTY GRAPH g NODE TABLES"
    assert len(found) == 4


def test_drop_all_drops_the_graph_before_the_tables() -> None:
    metadata = MetaData()
    minimal(metadata)
    found = statements(metadata, URLS["googlesql"], "drop_all", checkfirst=False)

    assert found[0] == "DROP PROPERTY GRAPH IF EXISTS g"
    assert sorted(found[1:]) == [
        "DROP TABLE Account",
        "DROP TABLE Person",
        "DROP TABLE PersonOwnAccount",
    ]


def test_drop_all_of_other_tables_leaves_the_graph() -> None:
    metadata = MetaData()
    minimal(metadata)
    Table("unrelated", metadata, Column("id", BigInteger, primary_key=True))
    found = statements(
        metadata,
        URLS["googlesql"],
        "drop_all",
        checkfirst=False,
        tables=[metadata.tables["unrelated"]],
    )
    assert found == ["DROP TABLE unrelated"]


def test_create_all_of_a_subset_without_checkfirst_skips_a_graph_with_missing_tables() -> None:
    metadata = MetaData()
    minimal(metadata)
    found = statements(
        metadata,
        URLS["googlesql"],
        "create_all",
        checkfirst=False,
        tables=[metadata.tables["Person"]],
    )
    assert [s.split(" (")[0] for s in found] == ["CREATE TABLE Person"]


def test_a_postgresql_database_raises() -> None:
    metadata = MetaData()
    minimal(metadata)
    with pytest.raises(exc.CompileError, match="PostgreSQL"):
        statements(metadata, URLS["postgresql"], "create_all", checkfirst=False)


def test_metadata_without_graphs_is_untouched_on_postgresql() -> None:
    metadata = MetaData()
    tables(metadata)
    found = statements(metadata, URLS["postgresql"], "create_all", checkfirst=False)
    assert all("PROPERTY GRAPH" not in s for s in found)


def test_other_dialects_skip_the_hooks() -> None:
    metadata = MetaData()
    minimal(metadata)
    created = statements(metadata, "sqlite://", "create_all", checkfirst=False)
    dropped = statements(metadata, "sqlite://", "drop_all", checkfirst=False)
    assert all("PROPERTY GRAPH" not in s for s in [*created, *dropped])


class FakeConnection:
    """Records the DDL a hook executes and answers ``has_table``."""

    def __init__(self, existing: set[str], graphs: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        self.dialect = SimpleNamespace(
            name="spanner", has_property_graph=lambda conn, name: name in graphs
        )
        self.existing = existing
        self.executed: list[str] = []
        self.looked_up: list[str] = []

    def execute(self, element) -> None:
        self.executed.append(sql(element))


@pytest.fixture
def fake_inspector(monkeypatch: pytest.MonkeyPatch):
    def install(connection: FakeConnection) -> None:
        monkeypatch.setattr(
            module,
            "inspect",
            lambda conn: SimpleNamespace(has_table=lambda name: name in conn.existing),
        )

    return install


def test_checkfirst_creates_a_graph_over_tables_that_exist(fake_inspector) -> None:
    metadata = MetaData()
    minimal(metadata)
    connection = FakeConnection({"Person", "Account", "PersonOwnAccount"})
    fake_inspector(connection)

    module._create_graphs_after_the_tables(metadata, connection, tables=[], checkfirst=True)

    assert len(connection.executed) == 1
    assert connection.executed[0].startswith("CREATE PROPERTY GRAPH IF NOT EXISTS g ")


def test_checkfirst_sends_no_ddl_for_a_graph_that_exists(fake_inspector) -> None:
    """A second create_all() at start-up must not start a schema update."""
    metadata = MetaData()
    minimal(metadata)
    connection = FakeConnection({"Person", "Account", "PersonOwnAccount"}, graphs={"g"})
    fake_inspector(connection)

    module._create_graphs_after_the_tables(metadata, connection, tables=[], checkfirst=True)

    assert connection.executed == []


def test_checkfirst_skips_a_graph_when_a_table_is_missing(fake_inspector) -> None:
    metadata = MetaData()
    minimal(metadata)
    connection = FakeConnection({"Person", "Account"})
    fake_inspector(connection)

    module._create_graphs_after_the_tables(metadata, connection, tables=[], checkfirst=True)

    assert connection.executed == []


def test_tables_created_now_count_as_existing(fake_inspector) -> None:
    metadata = MetaData()
    minimal(metadata)
    connection = FakeConnection({"Person", "Account"})
    fake_inspector(connection)

    module._create_graphs_after_the_tables(
        metadata, connection, tables=[metadata.tables["PersonOwnAccount"]], checkfirst=True
    )

    assert len(connection.executed) == 1


def test_without_checkfirst_a_graph_with_missing_tables_is_not_created() -> None:
    metadata = MetaData()
    minimal(metadata)
    connection = FakeConnection(set())

    module._create_graphs_after_the_tables(metadata, connection, tables=[], checkfirst=False)

    assert connection.executed == []


def test_a_lone_table_drop_is_refused_when_the_graph_exists() -> None:
    metadata = MetaData()
    minimal(metadata)

    class Result:
        def __init__(self, row) -> None:
            self.row = row

        def first(self):
            return self.row

    class Connection:
        dialect = SpannerDialect()

        def __init__(self, row) -> None:
            self.row = row
            self.queries: list[tuple[str, dict]] = []

        def execute(self, statement, parameters):
            self.queries.append((statement, parameters))
            return Result(self.row)

    present = Connection((1,))
    with pytest.raises(exc.InvalidRequestError, match="property graph 'g' uses it"):
        module._refuse_to_drop_a_table_a_graph_uses(metadata.tables["Person"], present)
    assert present.queries[0][1] == {"name": "g"}
    # Cloud Spanner rejects INFORMATION_SCHEMA in a read-write transaction.
    assert present.queries[0][0].get_execution_options()["single_use_read"] is True

    absent = Connection(None)
    module._refuse_to_drop_a_table_a_graph_uses(metadata.tables["Person"], absent)

    metadata_drop = Connection((1,))
    module._refuse_to_drop_a_table_a_graph_uses(
        metadata.tables["Person"], metadata_drop, _is_metadata_operation=True
    )
    assert metadata_drop.queries == []

    unrelated = Table("unrelated", metadata, Column("id", BigInteger, primary_key=True))
    untouched = Connection((1,))
    module._refuse_to_drop_a_table_a_graph_uses(unrelated, untouched)
    assert untouched.queries == []


# --- table names in another case --------------------------------------------------------------


def miscased(metadata: MetaData) -> PropertyGraph:
    """A graph that names its table ``person``, when the table is ``Person``."""
    tables(metadata)
    return PropertyGraph("G", metadata, [NodeTable("person")])


def test_a_table_named_in_another_case_is_the_same_table() -> None:
    metadata = MetaData()
    miscased(metadata)
    dropped = statements(metadata, URLS["googlesql"], "drop_all", checkfirst=False)
    assert dropped[0].startswith("DROP PROPERTY GRAPH IF EXISTS")
    created = statements(metadata, URLS["googlesql"], "create_all", checkfirst=False)
    assert any(s.startswith("CREATE PROPERTY GRAPH") for s in created)


def test_to_metadata_finds_a_table_in_another_case() -> None:
    source = MetaData()
    graph = miscased(source)
    target = MetaData()
    tables(target)
    copy = graph.to_metadata(target)
    assert copy.node_tables[0].table is target.tables["Person"]


def test_the_drop_guard_matches_names_without_regard_to_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metadata = MetaData()
    miscased(metadata)
    sent: list[tuple[str, dict]] = []

    class Result:
        def first(self) -> tuple[int]:
            return (1,)

    class Connection:
        dialect = SimpleNamespace(name="spanner", database_dialect="googlesql")

        def execute(self, statement, params=None) -> Result:
            sent.append((str(statement), params))
            return Result()

    with pytest.raises(exc.InvalidRequestError, match="uses it"):
        module._refuse_to_drop_a_table_a_graph_uses(metadata.tables["Person"], Connection())
    assert "LOWER(PROPERTY_GRAPH_NAME) = LOWER(:name)" in sent[0][0]


def test_drop_all_skips_the_graphs_on_a_postgresql_database() -> None:
    """No graph can exist there, so a teardown has nothing to drop and does not fail."""
    metadata = MetaData()
    minimal(metadata)
    dropped = statements(metadata, URLS["postgresql"], "drop_all", checkfirst=False)
    assert all("PROPERTY GRAPH" not in s for s in dropped)
