"""Property graphs in Alembic: signatures, operations, rendering and what a graph uses.

The graphs are the grammar forms of ``test_graph_contract.py`` declared with the schema
objects (``tests/graph_models.py``); ``tests/fixtures/property_graphs.json`` holds what the
emulator reported for each. Autogenerate itself runs against the emulator in
``test_alembic_graphs_integration.py``.
"""

from __future__ import annotations

import io
import json
import pathlib
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa

pytest.importorskip("alembic")

from alembic.autogenerate.render import render_op_text
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError

from aiospanner.alembic.graphs import (
    GraphSignatureError,
    columns_used,
    declared_signature,
    explicit_graph,
    previous_graph,
    reflected_signature,
    uses_of,
)
from aiospanner.alembic.ops import CreatePropertyGraphOp, DropPropertyGraphOp, IrreversibleOp
from aiospanner.sqlalchemy import (
    CreatePropertyGraph,
    DefaultLabel,
    Described,
    EdgeTable,
    GraphLabel,
    NodeReference,
    NodeTable,
    NoProperties,
    Properties,
    PropertyGraph,
    SpannerDialect,
    parse_property_graph,
)
from graph_models import declare, define

FIXTURES: dict[str, Any] = json.loads(
    (pathlib.Path(__file__).parent.parent / "fixtures" / "property_graphs.json").read_text()
)
GOOGLESQL = "spanner+aiospanner:///projects/p/instances/i/databases/d"
POSTGRESQL = GOOGLESQL + "?dialect=postgresql"
NAMES = sorted(FIXTURES)


def reflect(name: str) -> Any:
    return parse_property_graph(name, FIXTURES[name])


def models() -> dict[str, PropertyGraph]:
    return define(sa.MetaData())


def ddl(graph: PropertyGraph, **kw: Any) -> str:
    return str(CreatePropertyGraph(graph, **kw).compile(dialect=SpannerDialect()))


def offline(url: str, run: Callable[[Operations], None]) -> str:
    buffer = io.StringIO()
    dialect = sa.engine.url.make_url(url).get_dialect()()
    context = MigrationContext.configure(
        dialect=dialect, opts={"as_sql": True, "output_buffer": buffer}
    )
    run(Operations(context))
    return buffer.getvalue()


def render(op: Any) -> tuple[str, set[str]]:
    """What autogenerate writes for an operation, and the imports it asks for."""
    autogen = SimpleNamespace(imports=set())
    return render_op_text(autogen, op), set(autogen.imports)  # type: ignore[arg-type]


# --- signatures ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_a_declared_graph_has_the_signature_spanner_reports_for_it(name: str) -> None:
    """Expanded ALL COLUMNS, default keys and default labels are what the emulator returned."""
    assert declared_signature(models()[name]) == reflected_signature(reflect(name))


@pytest.mark.parametrize("name", NAMES)
def test_a_graph_rebuilt_from_reflection_has_the_same_signature(name: str) -> None:
    metadata = sa.MetaData()
    declare(metadata)
    rebuilt = PropertyGraph.from_reflected(reflect(name), metadata)
    assert declared_signature(rebuilt) == reflected_signature(reflect(name))


@pytest.mark.parametrize("name", NAMES)
def test_the_explicit_graph_means_what_the_declaration_means(name: str) -> None:
    graph = models()[name]
    explicit = explicit_graph(graph)
    assert explicit.name == graph.name
    assert "ALL COLUMNS" not in ddl(explicit)
    # Tables by name: rebind them to the tables of a metadata to compare the signatures.
    metadata = sa.MetaData()
    declare(metadata)
    again = PropertyGraph(
        graph.name,
        metadata,
        [_bound(e, metadata) for e in explicit.node_tables],
        [_bound(e, metadata) for e in explicit.edge_tables],
    )
    assert declared_signature(again) == declared_signature(graph)


def _bound(element: Any, metadata: sa.MetaData) -> Any:
    return element._replace_table(metadata.tables[element.table_name])


def test_the_explicit_graph_spells_everything_out_and_keeps_aliases_and_options() -> None:
    graph = models()["g_alias"]
    text = ddl(explicit_graph(graph))
    assert "Person AS P KEY (id) LABEL Human PROPERTIES (name, age)" in text
    assert "Account AS A KEY (id) LABEL A PROPERTIES (id, nick, blocked)" in text
    assert (
        "SOURCE KEY (id) REFERENCES P (id) DESTINATION KEY (account_id) REFERENCES A (id)" in text
    )
    options = ddl(explicit_graph(models()["g_opts"]))
    assert options.endswith(
        "OPTIONS (validate_element_key_uniqueness = true, allow_view_with_volatile_column = false)"
    )


def test_a_node_reference_without_node_columns_gets_the_key_of_the_node() -> None:
    text = ddl(explicit_graph(models()["g_nonodecols"]))
    assert "SOURCE KEY (id) REFERENCES Person (id)" in text
    assert "DESTINATION KEY (account_id) REFERENCES Account (id)" in text


def test_a_reference_spelled_in_another_case_reaches_its_node() -> None:
    def graph(person: str, account: str) -> PropertyGraph:
        metadata = sa.MetaData()
        tables = declare(metadata)
        return PropertyGraph(
            "g",
            metadata,
            [NodeTable(tables["Person"]), NodeTable(tables["Account"])],
            [
                EdgeTable(
                    tables["PersonOwnAccount"],
                    source=NodeReference(person, ["id"]),
                    destination=NodeReference(account, ["account_id"]),
                )
            ],
        )

    lowered = graph("person", "ACCOUNT")
    assert declared_signature(lowered) == declared_signature(graph("Person", "Account"))
    text = ddl(explicit_graph(lowered))
    assert "SOURCE KEY (id) REFERENCES Person (id)" in text
    assert "DESTINATION KEY (account_id) REFERENCES Account (id)" in text


def test_the_signature_ignores_case_spelling_and_order() -> None:
    metadata = sa.MetaData()
    tables = declare(metadata)
    person = tables["Person"]
    one = PropertyGraph("one", metadata, [NodeTable(person, labels=[GraphLabel("Person")])])
    two = PropertyGraph(
        "TWO",
        metadata,
        [
            NodeTable(
                person,
                labels=[
                    GraphLabel("PERSON", Properties("props", "kind", "age", "name", "id")),
                ],
            )
        ],
    )
    assert declared_signature(one) == declared_signature(two)


@pytest.mark.parametrize(
    "change",
    [
        "a column added to an ALL COLUMNS table",
        "another label",
        "another key",
        "another property expression",
        "a dropped property",
        "another node an edge connects",
    ],
)
def test_a_changed_graph_has_another_signature(change: str) -> None:
    metadata = sa.MetaData()
    tables = declare(metadata)
    person, account, owns = tables["Person"], tables["Account"], tables["PersonOwnAccount"]
    base = reflected_signature(reflect("g_min"))
    edge = EdgeTable(
        owns,
        key=["id", "account_id"],
        source=NodeReference("Person", ["id"], ["id"]),
        destination=NodeReference("Account", ["account_id"], ["id"]),
    )
    nodes = [NodeTable(person), NodeTable(account)]
    if change == "a column added to an ALL COLUMNS table":
        person.append_column(sa.Column("extra", sa.String(10)))
    elif change == "another label":
        nodes[0] = NodeTable(person, labels=[GraphLabel("Human")])
    elif change == "another key":
        nodes[0] = NodeTable(person, key=["name"])
    elif change == "another property expression":
        nodes[0] = NodeTable(person, properties=Properties("id", name=person.c.age + 1))
    elif change == "a dropped property":
        nodes[0] = NodeTable(person, properties=Properties("id"))
    elif change == "another node an edge connects":
        edge = EdgeTable(
            owns,
            key=["id", "account_id"],
            source=NodeReference("Account", ["id"], ["id"]),
            destination=NodeReference("Account", ["account_id"], ["id"]),
        )
    graph = PropertyGraph("g_min", metadata, nodes, [edge])
    assert declared_signature(graph) != base


def test_another_dynamic_column_is_another_graph() -> None:
    metadata = sa.MetaData()
    person = declare(metadata)["Person"]
    graph = PropertyGraph(
        "g_dyn", metadata, [NodeTable(person, dynamic_label="name", dynamic_properties="props")]
    )
    assert declared_signature(graph) != reflected_signature(reflect("g_dyn"))


def test_a_graph_over_a_table_that_is_not_in_the_metadata_cannot_be_compared() -> None:
    metadata = sa.MetaData()
    graph = PropertyGraph("g", metadata, [NodeTable("Missing")])
    with pytest.raises(GraphSignatureError, match="Missing"):
        declared_signature(graph)


# --- what a graph uses ----------------------------------------------------------------------


def test_the_columns_a_graph_uses() -> None:
    g_min = reflect("g_min")
    assert columns_used(g_min, "person") == {"id", "name", "age", "kind", "props"}
    assert columns_used(g_min, "PersonOwnAccount") == {"id", "account_id", "since"}
    assert columns_used(g_min, "Transfer") is None


def test_a_column_left_out_is_not_used_and_an_alias_still_finds_its_node() -> None:
    used = columns_used(reflect("g_alias"), "Account")
    assert used == {"id", "nick", "blocked"}  # create_time was left out; edges refer to "A"


def test_the_columns_of_an_expression_and_of_dynamic_columns_are_used() -> None:
    # Function names count too: the search is by name and errs on the side of "used".
    assert columns_used(reflect("g_expr"), "Person") >= {"id", "name", "age"}  # type: ignore[operator]
    assert columns_used(reflect("g_dyn"), "Person") >= {"id", "kind", "props"}  # type: ignore[operator]


def test_no_properties_still_uses_the_key() -> None:
    assert columns_used(reflect("g_noprops"), "Person") == {"id"}


def test_uses_of_lists_the_graphs_in_order() -> None:
    graphs = [reflect(name) for name in ("g_min", "g_alias", "g_noprops")]
    assert uses_of(graphs, "Person") == ["g_min", "g_alias", "g_noprops"]
    assert uses_of(graphs, "Person", "age") == ["g_min", "g_alias"]
    assert uses_of(graphs, "Account", "create_time") == ["g_min"]
    assert uses_of(graphs, "Transfer") == []


# --- operations -----------------------------------------------------------------------------


def create_in_a_migration(op: Operations, **kw: Any) -> None:
    op.create_property_graph(  # type: ignore[attr-defined]
        "FinGraph",
        node_tables=[
            NodeTable("Person", key=["id"], labels=[GraphLabel("Person", Properties("id"))]),
            NodeTable("Account", key=["id"], labels=[GraphLabel("Account", Properties("id"))]),
        ],
        edge_tables=[
            EdgeTable(
                "PersonOwnAccount",
                key=["id", "account_id"],
                source=NodeReference("Person", ["id"], ["id"]),
                destination=NodeReference("Account", ["account_id"], ["id"]),
                labels=[GraphLabel("Owns", Properties("since"))],
            )
        ],
        **kw,
    )


def test_create_property_graph_writes_the_ddl() -> None:
    sql = offline(GOOGLESQL, create_in_a_migration)
    assert sql.startswith(
        "CREATE PROPERTY GRAPH FinGraph NODE TABLES (Person KEY (id) LABEL Person"
    )
    assert "EDGE TABLES (PersonOwnAccount KEY (id, account_id) SOURCE KEY (id)" in sql
    assert sql.rstrip().endswith(";")


def test_create_or_replace_and_if_not_exists() -> None:
    replaced = offline(GOOGLESQL, lambda op: create_in_a_migration(op, or_replace=True))
    assert replaced.startswith("CREATE OR REPLACE PROPERTY GRAPH FinGraph")
    guarded = offline(GOOGLESQL, lambda op: create_in_a_migration(op, if_not_exists=True))
    assert guarded.startswith("CREATE PROPERTY GRAPH IF NOT EXISTS FinGraph")
    with pytest.raises(CommandError, match="cannot be used together"):
        offline(
            GOOGLESQL, lambda op: create_in_a_migration(op, or_replace=True, if_not_exists=True)
        )


def test_graph_options_are_passed_on() -> None:
    sql = offline(
        GOOGLESQL, lambda op: create_in_a_migration(op, validate_element_key_uniqueness=False)
    )
    assert "OPTIONS (validate_element_key_uniqueness = false)" in sql


def test_drop_property_graph() -> None:
    assert offline(GOOGLESQL, lambda op: op.drop_property_graph("FinGraph")).startswith(  # type: ignore[attr-defined]
        "DROP PROPERTY GRAPH FinGraph"
    )
    guarded = offline(GOOGLESQL, lambda op: op.drop_property_graph("g", if_exists=True))  # type: ignore[attr-defined]
    assert guarded.startswith("DROP PROPERTY GRAPH IF EXISTS g")


def test_the_operations_refuse_a_postgresql_database() -> None:
    with pytest.raises(CommandError, match="not available in PostgreSQL"):
        offline(POSTGRESQL, create_in_a_migration)
    with pytest.raises(CommandError, match="not available in PostgreSQL"):
        offline(POSTGRESQL, lambda op: op.drop_property_graph("g"))  # type: ignore[attr-defined]


def test_the_reverse_of_a_create_is_a_drop_and_of_a_drop_a_create() -> None:
    graph = explicit_graph(models()["g_min"])
    created = CreatePropertyGraphOp(graph)
    dropped = created.reverse()
    assert isinstance(dropped, DropPropertyGraphOp)
    assert dropped.name == "g_min"
    assert isinstance(dropped.reverse(), CreatePropertyGraphOp)
    assert dropped.reverse().graph is graph  # type: ignore[attr-defined]


def test_the_reverse_of_a_replace_replaces_with_the_previous_graph() -> None:
    new, old = explicit_graph(models()["g_min"]), explicit_graph(models()["g_alias"])
    replace = CreatePropertyGraphOp(new, or_replace=True, previous=old)
    back = replace.reverse()
    assert isinstance(back, CreatePropertyGraphOp)
    assert back.or_replace
    assert back.graph is old
    assert back.previous is new


def test_what_cannot_be_reversed_becomes_a_placeholder_that_says_what_to_do() -> None:
    """The upgrade is still generated: the downgrade raises with the reason."""
    replaced = CreatePropertyGraphOp(explicit_graph(models()["g_min"]), or_replace=True).reverse()
    dropped = DropPropertyGraphOp("g").reverse()
    for op, words in ((replaced, "it replaced is not known"), (dropped, "could not be rebuilt")):
        assert isinstance(op, IrreversibleOp)
        text, _ = render(op)
        assert text.startswith("raise NotImplementedError(")
        assert "cannot " in text
        assert words in text
        assert "write the downgrade by hand" in text
    with pytest.raises(ValueError, match="could not be rebuilt"):
        dropped.reverse()  # type: ignore[attr-defined]
    assert dropped.to_diff_tuple()[0] == "irreversible"  # type: ignore[attr-defined]


def test_the_diff_tuples_of_compare_metadata() -> None:
    graph = explicit_graph(models()["g_min"])
    assert CreatePropertyGraphOp(graph).to_diff_tuple() == ("add_property_graph", graph)
    assert CreatePropertyGraphOp(graph, or_replace=True).to_diff_tuple()[0] == (
        "replace_property_graph"
    )
    assert DropPropertyGraphOp("g").to_diff_tuple() == ("remove_property_graph", "g")


def test_a_graph_that_cannot_be_rebuilt_has_no_previous_definition() -> None:
    reflected = reflect("g_alias")
    for node in reflected["node_tables"]:
        node["labels"] = ["Z" + node["table"]]
    for edge in reflected["edge_tables"]:
        edge["source"]["node"], edge["destination"]["node"] = "X", "Y"
    assert previous_graph(reflected) is None
    assert previous_graph(reflect("g_alias")) is not None


# --- rendering ------------------------------------------------------------------------------


def run_rendered(text: str, imports: set[str]) -> PropertyGraph:
    """Run rendered code with a recording ``op``: what a migration file would do."""
    recorded: list[PropertyGraph] = []

    class Op:
        def create_property_graph(self, name: str, **kw: Any) -> None:
            recorded.append(PropertyGraph(name, sa.MetaData(), **_split(kw)))

    scope: dict[str, Any] = {"op": Op(), "sa": sa}
    for line in sorted(imports):
        exec(line, scope)
    exec(text, scope)
    return recorded[0]


def _split(kw: dict[str, Any]) -> dict[str, Any]:
    kw = dict(kw)
    return {
        "node_tables": kw.pop("node_tables"),
        "edge_tables": kw.pop("edge_tables", []),
        **{k: v for k, v in kw.items() if k not in {"or_replace", "if_not_exists"}},
    }


@pytest.mark.parametrize("name", [*NAMES, "g_opts"])
def test_a_rendered_create_is_the_graph_again(name: str) -> None:
    graph = explicit_graph(models()[name])
    text, imports = render(CreatePropertyGraphOp(graph))
    assert text.startswith(f"op.create_property_graph(\n    {graph.name!r},")
    assert all(line.startswith("from aiospanner.sqlalchemy import ") for line in imports)
    again = run_rendered(text, imports)
    assert ddl(again) == ddl(graph)


def described_graph() -> PropertyGraph:
    """Options on the default label and on properties, columns and derived ones."""
    people = sa.Table(
        "People", sa.MetaData(), sa.Column("id", sa.BigInteger), sa.Column("n", sa.String)
    )
    properties = Properties(
        Described("id", "the id"),
        "n",
        shout=Described(sa.literal_column("upper(n)"), "shouted"),
        **{
            "my prop": Described(sa.literal_column("lower(n)"), "it's odd"),
            "class": sa.literal_column("n"),
        },
    )
    return PropertyGraph(
        "g_described",
        people.metadata,
        [
            NodeTable(
                people,
                key=["id"],
                labels=[DefaultLabel(properties, description="People", synonyms=["humans", "o'k"])],
            )
        ],
    )


def test_a_rendered_create_keeps_the_options() -> None:
    """A migration records the descriptions and synonyms, not only the signature."""
    graph = described_graph()
    text, imports = render(CreatePropertyGraphOp(graph))
    assert "DefaultLabel(" in text
    assert "Described('id', 'the id')" in text
    assert "description='People'" in text
    assert "synonyms=['humans', \"o'k\"]" in text
    again = run_rendered(text, imports)
    assert ddl(again) == ddl(graph)


def test_a_rendered_default_label_without_properties_keeps_its_options() -> None:
    people = sa.Table("People", sa.MetaData(), sa.Column("id", sa.BigInteger))
    graph = PropertyGraph(
        "g_nop",
        people.metadata,
        [NodeTable(people, key=["id"], labels=[DefaultLabel(NoProperties(), description="d")])],
    )
    text, imports = render(CreatePropertyGraphOp(graph))
    assert "DefaultLabel(NoProperties(), description='d')" in text
    assert ddl(run_rendered(text, imports)) == ddl(graph)


def test_a_rendered_replace_says_so() -> None:
    graph = explicit_graph(models()["g_min"])
    text, _ = render(CreatePropertyGraphOp(graph, or_replace=True, previous=graph))
    assert "    or_replace=True," in text
    guarded, _ = render(CreatePropertyGraphOp(graph, if_not_exists=True))
    assert "    if_not_exists=True," in guarded


def test_a_rendered_drop() -> None:
    assert render(DropPropertyGraphOp("FinGraph"))[0] == "op.drop_property_graph('FinGraph')"
    assert (
        render(DropPropertyGraphOp("g", if_exists=True))[0]
        == "op.drop_property_graph('g', if_exists=True)"
    )


def test_the_rendered_code_names_what_it_imports_and_writes_expressions_as_columns() -> None:
    text, imports = render(CreatePropertyGraphOp(explicit_graph(models()["g_expr"])))
    assert "sa.literal_column(" in text
    assert "next_age=sa.literal_column('age + 1')" in text
    assert "from aiospanner.sqlalchemy import Properties" in imports
    edges, edge_imports = render(CreatePropertyGraphOp(explicit_graph(models()["g_min"])))
    assert {
        "from aiospanner.sqlalchemy import EdgeTable",
        "from aiospanner.sqlalchemy import NodeReference",
    } <= edge_imports
    assert "edge_tables=[" in edges


def test_a_property_named_like_no_python_identifier_is_rendered_in_a_dict() -> None:
    metadata = sa.MetaData()
    person = declare(metadata)["Person"]
    graph = PropertyGraph(
        "g",
        metadata,
        [NodeTable(person, properties=Properties("id", **{"my prop": person.c.age + 1}))],
    )
    text, _ = render(CreatePropertyGraphOp(explicit_graph(graph)))
    assert "**{'my prop': sa.literal_column('age + 1')}" in text
    again = run_rendered(
        text, {"from aiospanner.sqlalchemy import NodeTable, GraphLabel, Properties"}
    )
    assert "age + 1 AS `my prop`" in ddl(again)


def test_a_graph_that_leaves_properties_implicit_is_not_rendered() -> None:
    graph = PropertyGraph("g", sa.MetaData(), [NodeTable("Person", labels=[GraphLabel("Person")])])
    with pytest.raises(CommandError, match="must name its properties"):
        render(CreatePropertyGraphOp(graph))
    bare = PropertyGraph("g", sa.MetaData(), [NodeTable("Person", properties=Properties("id"))])
    with pytest.raises(CommandError, match="records labels"):
        render(CreatePropertyGraphOp(bare))


# --- the expression normalizer --------------------------------------------------------------


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("CONCAT(Name, '!')", "concat( name,'!' )", True),
        ("(age + 1)", "age+1", True),
        ("(a) + (b)", "(a)+(b)", True),
        ("(a) + (b)", "a + b", False),  # only a pair around the whole expression goes
        ("`Name`", "name", True),
        ("name -- the name\n", "name", True),
        ("x /* note */ + 1", "x+1", True),
        ("CONCAT(name, 'A B')", "CONCAT(name, 'a b')", False),
        ('CONCAT(name, " A B")', 'CONCAT(name, " a b")', False),
        ("CONCAT(name, r'A')", "CONCAT(name, r'a')", False),
        ('CONCAT(name, """A""")', 'CONCAT(name, """a""")', False),
    ],
)
def test_expressions_compare_without_regard_to_case_and_spaces_except_in_literals(
    one: str, other: str, same: bool
) -> None:
    from aiospanner.alembic.graphs import _expression

    assert (_expression(one) == _expression(other)) is same


# --- the guards read the graphs once -------------------------------------------------------


def stub_impl(graphs: list[Any]) -> Any:
    """Enough of a SpannerImpl for the guards: counts how often the graphs are read."""
    from aiospanner.alembic import SpannerImpl

    reads: list[int] = []
    dialect = SimpleNamespace(get_property_graphs=lambda connection: reads.append(1) or graphs)
    impl = SimpleNamespace(
        as_sql=False,
        _is_postgresql=False,
        dialect=dialect,
        connection=object(),
        _graphs_found=None,
        reads=reads,
    )
    impl._property_graphs = lambda: SpannerImpl._property_graphs(impl)
    impl._refuse = lambda table, column=None: SpannerImpl._refuse_if_a_graph_uses(
        impl, table, column, "drop"
    )
    return impl


def test_the_guards_read_the_graphs_once_for_many_operations() -> None:
    impl = stub_impl([reflect("g_min")])
    for column in ("kind", "props", "age"):
        impl._refuse("Transfer", column)
    impl._refuse("Other")
    assert len(impl.reads) == 1


def test_a_guard_still_refuses_what_a_cached_graph_uses() -> None:
    impl = stub_impl([reflect("g_min")])
    impl._refuse("Transfer")
    with pytest.raises(CommandError, match="g_min"):
        impl._refuse("Person", "name")
    assert len(impl.reads) == 1


@pytest.mark.parametrize(
    "statement",
    [
        ddl(explicit_graph(models()["g_min"])),
        "DROP PROPERTY GRAPH g",
        "drop property graph g",
        "CREATE OR REPLACE PROPERTY GRAPH g NODE TABLES (T)",
    ],
)
def test_a_statement_that_names_a_graph_makes_the_next_guard_read_again(statement: str) -> None:
    from aiospanner.alembic import SpannerImpl
    from aiospanner.alembic.impl import _IMPLS_KEY, _forget_graphs_after_ddl

    impl = SpannerImpl.__new__(SpannerImpl)
    impl._graphs_found = [reflect("g_min")]
    connection = SimpleNamespace(info={_IMPLS_KEY: {impl}})
    # The connection of the migration reports every statement, whoever sent it.
    _forget_graphs_after_ddl(connection, None, statement, None, None, False)
    assert impl._graphs_found is None


def test_another_statement_leaves_the_cache_alone() -> None:
    from aiospanner.alembic import SpannerImpl
    from aiospanner.alembic.impl import _IMPLS_KEY, _forget_graphs_after_ddl

    impl = SpannerImpl.__new__(SpannerImpl)
    impl._graphs_found = [reflect("g_min")]
    connection = SimpleNamespace(info={_IMPLS_KEY: {impl}})
    _forget_graphs_after_ddl(connection, None, "UPDATE t SET a = 1", None, None, False)
    assert impl._graphs_found is not None


def test_the_connection_of_a_migration_reports_its_statements_to_the_impl() -> None:
    from aiospanner.alembic import SpannerImpl

    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        impl = SpannerImpl(SpannerDialect(), connection, False, False, None, {})
        impl._graphs_found = [reflect("g_min")]
        connection.exec_driver_sql("SELECT 1")
        assert impl._graphs_found is not None
        connection.exec_driver_sql("SELECT 'PROPERTY GRAPH'")
        assert impl._graphs_found is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("age", True),
        ("my prop", False),
        ("class", False),
        ("1a", False),
        ("__debug__", False),
        ("\ufb01x", False),  # NFKC turns it into "fix"
        ("caf\u00e9", True),
    ],
)
def test_a_property_name_is_a_keyword_argument_only_if_python_reads_it_back(
    name: str, expected: bool
) -> None:
    from aiospanner.alembic.graphs import python_name

    assert python_name(name) is expected
    if not expected:
        text, imports = render(
            CreatePropertyGraphOp(
                PropertyGraph(
                    "g",
                    sa.MetaData(),
                    [
                        NodeTable(
                            "T",
                            key=["id"],
                            labels=[GraphLabel("L", Properties(**{name: sa.literal_column("1")}))],
                        )
                    ],
                )
            )
        )
        again = run_rendered(text, imports)
        assert again.node_tables[0].labels[0].properties.expressions[0][0] == name  # type: ignore[union-attr]


def test_the_table_of_a_graph_is_found_in_another_case() -> None:
    metadata = sa.MetaData()
    people = sa.Table("People", metadata, sa.Column("id", sa.BigInteger, primary_key=True))
    graph = PropertyGraph("g", metadata, [NodeTable("people")])
    assert declared_signature(graph) is not None
    assert people.name == "People"


def test_many_contexts_on_one_connection_share_one_listener() -> None:
    """Each context used to add a listener that ran on every statement and was never removed."""
    from sqlalchemy import event

    from aiospanner.alembic import SpannerImpl
    from aiospanner.alembic.impl import _forget_graphs_after_ddl

    engine = sa.create_engine("sqlite://")
    with engine.connect() as connection:
        impls = [
            SpannerImpl(SpannerDialect(), connection, False, False, None, {}) for _ in range(5)
        ]
        assert event.contains(connection, "before_cursor_execute", _forget_graphs_after_ddl)
        for impl in impls:
            impl._graphs_found = [reflect("g_min")]
        connection.exec_driver_sql("SELECT 'DROP PROPERTY GRAPH g'")
        assert all(impl._graphs_found is None for impl in impls)
        assert len(connection.dispatch.before_cursor_execute) == 1
