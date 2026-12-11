"""Property graphs in Alembic migrations, against the emulator.

The emulator aborts, and loses every database, when a table or column that a graph exposes
is dropped (ADR-0006), so the tests here drop the graph first, as autogenerate does, and
the guards that refuse the statement run before any DDL is sent.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from test_alembic import Project

from aiospanner.alembic.graphs import declared_signature, reflected_signature
from aiospanner.sqlalchemy import (
    EdgeTable,
    GraphLabel,
    NodeReference,
    NodeTable,
    Properties,
    PropertyGraph,
    property_graphs,
)
from aiospanner.testing import create_database, drop_database
from graph_models import declare, define

pytestmark = pytest.mark.integration


@pytest.fixture(params=["native", "threaded"])
async def project(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[tuple[Project, AsyncEngine]]:
    path = await create_database()
    url = f"spanner+aiospanner:///{path}?backend={request.param}"
    engine = create_async_engine(url)
    try:
        yield Project(tmp_path / "migrations", url), engine
    finally:
        await engine.dispose()
        await drop_database(path)


def person_and_account() -> tuple[sa.MetaData, sa.Table, sa.Table]:
    metadata = sa.MetaData()
    tables = declare(metadata)
    return metadata, tables["Person"], tables["Account"]


async def create_all(engine: AsyncEngine, metadata: sa.MetaData) -> None:
    """Create the tables and the graphs of a metadata, which is what the models do."""
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)


async def reflected(engine: AsyncEngine) -> dict[str, Any]:
    async with engine.connect() as conn:
        graphs = await conn.run_sync(lambda sync: sync.dialect.get_property_graphs(sync))
    return {graph["name"]: graph for graph in graphs}


async def graph_diffs(engine: AsyncEngine, metadata: sa.MetaData, **opts: Any) -> list[Any]:
    def compare(conn: sa.Connection) -> list[Any]:
        context = MigrationContext.configure(conn, opts={"compare_type": True, **opts})
        return [
            d for d in _flatten(compare_metadata(context, metadata)) if "property_graph" in d[0]
        ]

    async with engine.connect() as conn:
        return await conn.run_sync(compare)


def _flatten(diffs: list[Any]) -> list[tuple[Any, ...]]:
    flat: list[tuple[Any, ...]] = []
    for diff in diffs:
        flat.extend(_flatten(diff) if isinstance(diff, list) else [diff])
    return flat


async def autogenerate(proj: Project, metadata: sa.MetaData, rev: str) -> str:
    proj.config.attributes["target_metadata"] = metadata
    await proj.run(command.revision, message=rev, autogenerate=True, rev_id=rev)
    return next(proj.versions.glob(f"{rev}*.py")).read_text()


def upgrade_of(script: str) -> str:
    return script.split("def upgrade()")[1].split("def downgrade()")[0]


def downgrade_of(script: str) -> str:
    return script.split("def downgrade()")[1]


# --- the round trip of every grammar form --------------------------------------------------------


async def test_every_grammar_form_is_in_sync_once_created(
    project: tuple[Project, AsyncEngine],
) -> None:
    _, engine = project
    metadata = sa.MetaData()
    define(metadata)
    await create_all(engine, metadata)
    assert await graph_diffs(engine, metadata) == []


async def test_every_reflected_graph_rebuilt_is_in_sync_too(
    project: tuple[Project, AsyncEngine],
) -> None:
    """define, create, reflect, from_reflected(), autogenerate: nothing to do."""
    _, engine = project
    metadata = sa.MetaData()
    define(metadata)
    await create_all(engine, metadata)
    found = await reflected(engine)
    assert set(found) >= {"g_min", "g_alias", "g_dup2", "Group", "g_dyn", "g_expr", "g_noprops"}

    rebuilt = sa.MetaData()
    declare(rebuilt)
    for graph in found.values():
        PropertyGraph.from_reflected(graph, rebuilt)
    assert await graph_diffs(engine, rebuilt) == []
    for name, graph in property_graphs(rebuilt).items():
        assert declared_signature(graph) == reflected_signature(found[name])


# --- autogenerate and the migrations it writes ----------------------------------------------------


def fin_graph(
    metadata: sa.MetaData, person: sa.Table, account: sa.Table, **kw: Any
) -> PropertyGraph:
    return PropertyGraph(
        "FinGraph",
        metadata,
        [
            NodeTable(person, labels=[GraphLabel("Person", Properties("id", "name"))]),
            NodeTable(account, labels=[GraphLabel("Account", Properties("id", "nick"))]),
        ],
        **kw,
    )


async def test_a_new_graph_is_created_and_dropped_by_a_migration(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, person, account = person_and_account()
    await create_all(engine, metadata)  # the tables, which the models already had
    fin_graph(metadata, person, account)

    script = await autogenerate(proj, metadata, "0001")
    assert "op.create_property_graph(" in upgrade_of(script)
    assert "'FinGraph'" in upgrade_of(script)
    assert "from aiospanner.sqlalchemy import GraphLabel" in script
    assert "op.drop_property_graph('FinGraph')" in downgrade_of(script)

    await proj.upgrade()
    assert set(await reflected(engine)) == {"FinGraph"}
    assert await graph_diffs(engine, metadata) == []
    again = await autogenerate(proj, metadata, "0002")
    assert "op." not in upgrade_of(again)

    await proj.downgrade("base")
    assert await reflected(engine) == {}


async def test_a_changed_graph_is_replaced_and_the_downgrade_restores_it(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, person, account = person_and_account()
    old = fin_graph(metadata, person, account)
    await create_all(engine, metadata)
    old_signature = reflected_signature((await reflected(engine))["FinGraph"])

    changed, person2, account2 = person_and_account()
    PropertyGraph(
        "FinGraph",
        changed,
        [
            NodeTable(person2, labels=[GraphLabel("Human", Properties("id", "name", "age"))]),
            NodeTable(account2, labels=[GraphLabel("Account", Properties("id", "nick"))]),
        ],
    )
    script = await autogenerate(proj, changed, "0001")
    assert "or_replace=True" in upgrade_of(script)
    assert "or_replace=True" in downgrade_of(script)
    assert "'Person'" in downgrade_of(script)  # the previous definition, labels and all
    assert "op.drop_property_graph" not in script

    await proj.upgrade()
    labels = {label["name"] for label in (await reflected(engine))["FinGraph"]["labels"]}
    assert labels == {"Human", "Account"}
    assert await graph_diffs(engine, changed) == []

    await proj.downgrade("base")
    assert reflected_signature((await reflected(engine))["FinGraph"]) == old_signature
    assert declared_signature(old) == old_signature


async def test_a_column_added_to_an_all_columns_table_replaces_the_graph(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, person, _ = person_and_account()
    PropertyGraph("everyone", metadata, [NodeTable(person)])
    await create_all(engine, metadata)

    grown, person2, _ = person_and_account()
    person2.append_column(sa.Column("email", sa.String(100)))
    PropertyGraph("everyone", grown, [NodeTable(person2)])
    script = await autogenerate(proj, grown, "0001")
    upgrade = upgrade_of(script)
    assert upgrade.index("op.add_column('Person'") < upgrade.index("op.create_property_graph(")
    assert "or_replace=True" in upgrade

    await proj.upgrade()
    (label,) = (await reflected(engine))["everyone"]["labels"]
    assert "email" in label["properties"]
    assert await graph_diffs(engine, grown) == []

    await proj.downgrade("base")  # the graph, restored without the column, then the column dropped
    (label,) = (await reflected(engine))["everyone"]["labels"]
    assert "email" not in label["properties"]


async def test_a_graph_and_its_table_are_dropped_in_the_right_order(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, _, account = person_and_account()
    PropertyGraph("only_accounts", metadata, [NodeTable(account)])
    await create_all(engine, metadata)

    smaller = sa.MetaData()  # the models no longer have Account, nor its graph
    declare(smaller)
    smaller.remove(smaller.tables["Account"])
    smaller.remove(smaller.tables["PersonOwnAccount"])
    smaller.remove(smaller.tables["Transfer"])
    script = await autogenerate(proj, smaller, "0001")
    upgrade = upgrade_of(script)
    assert upgrade.index("op.drop_property_graph('only_accounts')") < upgrade.index(
        "op.drop_table('Account')"
    )
    assert "op.create_property_graph(" in downgrade_of(script)
    assert downgrade_of(script).index("op.create_table('Account'") < downgrade_of(script).index(
        "op.create_property_graph("
    )

    await proj.upgrade()
    assert await reflected(engine) == {}
    async with engine.connect() as conn:
        tables = set(await conn.run_sync(lambda c: sa.inspect(c).get_table_names()))
    assert "Account" not in tables

    await proj.downgrade("base")
    assert set(await reflected(engine)) == {"only_accounts"}


async def test_a_used_column_is_dropped_between_dropping_and_creating_the_graph(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, person, _ = person_and_account()
    PropertyGraph("named", metadata, [NodeTable(person, properties=Properties("id", "name"))])
    await create_all(engine, metadata)

    smaller = sa.MetaData()
    tables = declare(smaller)
    for gone in ("Account", "PersonOwnAccount", "Transfer"):
        smaller.remove(tables[gone])
    smaller.tables["Person"]._columns.remove(smaller.tables["Person"].c.name)  # type: ignore[attr-defined]
    PropertyGraph(
        "named", smaller, [NodeTable(smaller.tables["Person"], properties=Properties("id"))]
    )
    script = await autogenerate(proj, smaller, "0001")
    upgrade = upgrade_of(script)
    drop = upgrade.index("op.drop_property_graph('named')")
    column = upgrade.index("op.drop_column('Person', 'name')")
    create = upgrade.index("op.create_property_graph(")
    assert drop < column < create

    await proj.upgrade()
    (label,) = (await reflected(engine))["named"]["labels"]
    assert label["properties"] == ["id"]

    await proj.downgrade("base")
    (label,) = (await reflected(engine))["named"]["labels"]
    assert sorted(label["properties"]) == ["id", "name"]


async def test_a_column_no_graph_uses_is_dropped_without_touching_the_graph(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, person, _ = person_and_account()
    PropertyGraph("named", metadata, [NodeTable(person, properties=Properties("id", "name"))])
    await create_all(engine, metadata)

    smaller = sa.MetaData()
    tables = declare(smaller)
    for gone in ("Account", "PersonOwnAccount", "Transfer"):
        smaller.remove(tables[gone])
    smaller.tables["Person"]._columns.remove(smaller.tables["Person"].c.kind)  # type: ignore[attr-defined]
    PropertyGraph(
        "named",
        smaller,
        [NodeTable(smaller.tables["Person"], properties=Properties("id", "name"))],
    )
    script = await autogenerate(proj, smaller, "0001")
    assert "op.drop_column('Person', 'kind')" in upgrade_of(script)
    assert "property_graph" not in script
    await proj.upgrade()
    assert set(await reflected(engine)) == {"named"}


async def test_a_graph_only_in_the_database_is_dropped_unless_a_filter_keeps_it(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, person, account = person_and_account()
    fin_graph(metadata, person, account)
    await create_all(engine, metadata)

    bare = sa.MetaData()
    declare(bare)
    diffs = await graph_diffs(engine, bare)
    assert [d[0] for d in diffs] == ["remove_property_graph"]
    assert diffs[0][1].name == "FinGraph"  # the definition, so the downgrade can recreate it

    kept = await graph_diffs(
        engine,
        bare,
        include_object=lambda obj, name, type_, reflected, compare_to: type_ != "property_graph",
    )
    assert kept == []
    by_name = await graph_diffs(
        engine, bare, include_name=lambda name, type_, parent_names: type_ != "property_graph"
    )
    assert by_name == []

    script = await autogenerate(proj, bare, "0001")
    assert "op.drop_property_graph('FinGraph')" in upgrade_of(script)
    assert "op.create_property_graph(" in downgrade_of(script)
    await proj.upgrade()
    assert await reflected(engine) == {}
    await proj.downgrade("base")
    assert set(await reflected(engine)) == {"FinGraph"}


async def test_a_target_metadata_list_is_compared_as_one(
    project: tuple[Project, AsyncEngine],
) -> None:
    _, engine = project
    metadata, person, account = person_and_account()
    fin_graph(metadata, person, account)
    await create_all(engine, metadata)
    other = sa.MetaData()

    def compare(conn: sa.Connection) -> list[Any]:
        context = MigrationContext.configure(conn)
        return [
            d
            for d in _flatten(compare_metadata(context, [metadata, other]))  # type: ignore[arg-type]
            if "property_graph" in d[0]
        ]

    async with engine.connect() as conn:
        assert await conn.run_sync(compare) == []


# --- the operations and the guards -----------------------------------------------------------------


async def test_the_operations_run_in_a_migration_by_hand(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, _, _ = person_and_account()
    await create_all(engine, metadata)
    proj.revision(
        "0001",
        None,
        """
        op.create_property_graph(
            "hand",
            node_tables=[NodeTable("Person", labels=[GraphLabel("Person", Properties("id"))])],
        )
        op.create_property_graph(
            "hand",
            node_tables=[NodeTable("Person", labels=[GraphLabel("People", Properties("id"))])],
            or_replace=True,
        )
        """,
        'op.drop_property_graph("hand")',
        imports="from aiospanner.sqlalchemy import GraphLabel, NodeTable, Properties",
    )
    await proj.upgrade()
    (label,) = (await reflected(engine))["hand"]["labels"]
    assert label["name"] == "People"
    await proj.downgrade("base")
    assert await reflected(engine) == {}


async def test_drop_property_graph_if_exists_is_repeatable(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    proj.revision("0001", None, 'op.drop_property_graph("missing", if_exists=True)')
    await proj.upgrade()
    assert await reflected(engine) == {}


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        ('op.drop_table("Person")', "cannot drop the table Person"),
        ('op.drop_column("Person", "name")', "cannot drop Person.name"),
        (
            'op.alter_column("Person", "name", type_=sa.String(200),'
            " existing_type=sa.String(100), existing_nullable=True)",
            "cannot change the type of Person.name",
        ),
    ],
)
async def test_what_a_graph_uses_cannot_be_dropped_or_retyped(
    project: tuple[Project, AsyncEngine], statement: str, message: str
) -> None:
    """The guard raises before any DDL: sent to the emulator, these statements abort it."""
    proj, engine = project
    metadata, person, account = person_and_account()
    fin_graph(metadata, person, account)
    await create_all(engine, metadata)
    proj.revision("0001", None, statement)
    with pytest.raises(CommandError, match=message) as error:
        await proj.upgrade()
    assert "FinGraph" in str(error.value)
    assert "op.drop_property_graph('FinGraph')" in str(error.value)
    assert set(await reflected(engine)) == {"FinGraph"}


async def test_the_guards_read_the_graphs_once_per_migration(
    project: tuple[Project, AsyncEngine], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every query sends the DDL buffered so far: a read per operation is a batch per operation."""
    from aiospanner.sqlalchemy.reflection import SpannerReflectionMixin

    proj, engine = project
    metadata, _, _ = person_and_account()
    await create_all(engine, metadata)  # no graph at all
    reads: list[int] = []
    original = SpannerReflectionMixin.get_property_graphs

    def counting(self: Any, *args: Any, **kw: Any) -> Any:
        reads.append(1)
        return original(self, *args, **kw)

    monkeypatch.setattr(SpannerReflectionMixin, "get_property_graphs", counting)
    proj.revision(
        "0001",
        None,
        'op.drop_column("Person", "kind")\n'
        'op.drop_column("Person", "props")\n'
        'op.drop_column("Account", "blocked")\n'
        'op.drop_table("Transfer")',
    )
    await proj.upgrade()
    assert len(reads) == 1


async def test_the_guards_read_again_after_the_migration_changes_the_graphs(
    project: tuple[Project, AsyncEngine],
) -> None:
    """A graph dropped earlier in the migration no longer blocks the table."""
    proj, engine = project
    metadata, person, account = person_and_account()
    fin_graph(metadata, person, account)
    await create_all(engine, metadata)
    proj.revision(
        "0001",
        None,
        'op.drop_column("Account", "blocked")\n'  # read: the graph uses Account.id and nick only
        'op.drop_property_graph("FinGraph")\n'
        'op.drop_table("Transfer")\n'
        'op.drop_column("Person", "name")',  # read again: the graph is gone
    )
    await proj.upgrade()
    assert await reflected(engine) == {}


async def test_the_guards_see_a_graph_created_through_the_connection(
    project: tuple[Project, AsyncEngine],
) -> None:
    """DDL sent with ``op.get_bind()`` does not pass through the operations, but it counts."""
    proj, engine = project
    metadata, _, _ = person_and_account()
    await create_all(engine, metadata)
    proj.revision(
        "0001",
        None,
        'op.drop_column("Account", "blocked")\n'  # reads the graphs: there are none yet
        'op.get_bind().exec_driver_sql("CREATE PROPERTY GRAPH g NODE TABLES (Person)")\n'
        'op.drop_column("Person", "name")',  # the graph uses every column of Person
    )
    with pytest.raises(CommandError, match=r"cannot drop Person\.name") as error:
        await proj.upgrade()
    assert "'g'" in str(error.value)
    assert set(await reflected(engine)) == {"g"}


async def test_a_graph_that_cannot_be_rebuilt_still_gets_its_upgrade(
    project: tuple[Project, AsyncEngine],
) -> None:
    """The edges name P and A, which match no table and no label: Spanner reports no alias."""
    proj, engine = project
    metadata, _, _ = person_and_account()
    await create_all(engine, metadata)
    async with engine.begin() as conn:
        await conn.exec_driver_sql(
            "CREATE PROPERTY GRAPH ambiguous NODE TABLES ("
            "Person AS P KEY (id) LABEL Human, Account AS A KEY (id) LABEL Acct)"
            " EDGE TABLES (PersonOwnAccount KEY (id, account_id)"
            " SOURCE KEY (id) REFERENCES P (id) DESTINATION KEY (account_id) REFERENCES A (id))"
        )
    bare = sa.MetaData()
    declare(bare)
    script = await autogenerate(proj, bare, "0001")
    assert "op.drop_property_graph('ambiguous')" in upgrade_of(script)
    assert "raise NotImplementedError(" in downgrade_of(script)
    assert "write the downgrade by hand" in downgrade_of(script)

    await proj.upgrade()
    assert await reflected(engine) == {}


async def test_a_column_the_graph_does_not_use_can_change_and_go(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, person, account = person_and_account()
    fin_graph(metadata, person, account)  # exposes Person.id and name, Account.id and nick
    await create_all(engine, metadata)
    proj.revision(
        "0001",
        None,
        'op.drop_column("Person", "kind")\n'
        'op.alter_column("Person", "age", type_=sa.BigInteger(), existing_nullable=True)',
    )
    await proj.upgrade()
    assert set(await reflected(engine)) == {"FinGraph"}


async def test_the_guards_do_not_apply_to_a_table_no_graph_uses(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    metadata, person, account = person_and_account()
    fin_graph(metadata, person, account)
    await create_all(engine, metadata)
    proj.revision("0001", None, 'op.drop_table("Transfer")')
    await proj.upgrade()
    assert set(await reflected(engine)) == {"FinGraph"}


# --- PostgreSQL -----------------------------------------------------------------------------------


async def test_a_postgresql_database_has_no_graphs_to_compare_or_create(tmp_path: Path) -> None:
    path = await create_database(dialect="postgresql")
    url = f"spanner+aiospanner:///{path}?dialect=postgresql"
    engine = create_async_engine(url)
    try:
        metadata = sa.MetaData()
        sa.Table("t", metadata, sa.Column("id", sa.BigInteger, primary_key=True))
        PropertyGraph("g", metadata, [NodeTable("t")])
        assert await graph_diffs(engine, metadata) == []
        proj = Project(tmp_path / "migrations", url)
        proj.revision(
            "0001",
            None,
            'op.drop_property_graph("g")',
            imports="from aiospanner.sqlalchemy import *",
        )
        with pytest.raises(CommandError, match="not available in PostgreSQL"):
            await proj.upgrade()
    finally:
        await engine.dispose()
        await drop_database(path)


def test_the_edge_references_of_an_element_are_unchanged_by_a_second_declaration() -> None:
    """A graph declared in two metadata objects is two graphs: names are per metadata."""
    one, two = sa.MetaData(), sa.MetaData()
    for metadata in (one, two):
        tables = declare(metadata)
        PropertyGraph(
            "g",
            metadata,
            [NodeTable(tables["Person"]), NodeTable(tables["Account"])],
            [
                EdgeTable(
                    tables["PersonOwnAccount"],
                    source=NodeReference("Person", ["id"]),
                    destination=NodeReference("Account", ["account_id"]),
                )
            ],
        )
    assert declared_signature(property_graphs(one)["g"]) == declared_signature(
        property_graphs(two)["g"]
    )
