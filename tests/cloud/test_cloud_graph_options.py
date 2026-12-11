"""``OPTIONS`` of a property graph on a real Enterprise instance.

The emulator rejects every ``OPTIONS`` clause, so what the DDL, the reflection and the
comparison of autogenerate do with them is checked here: the grammar Cloud Spanner accepts
(``DEFAULT LABEL`` and properties, not ``LABEL name``), the form its metadata reports them
in, and the text of a description that needs escaping.
"""

from __future__ import annotations

import itertools
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
import pytest_asyncio
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import BigInteger, Column, MetaData, String, Table, func
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner import DatabasePath
from aiospanner.alembic.graphs import declared_signature, reflected_signature
from aiospanner.sqlalchemy import (
    DefaultLabel,
    Described,
    NodeTable,
    Properties,
    PropertyGraph,
)
from aiospanner.sqlalchemy.property_graph import CreatePropertyGraph, DropPropertyGraph

pytestmark = pytest.mark.cloud

CloudDatabaseFactory = Callable[..., Awaitable[DatabasePath]]

SCHEMA = [
    "CREATE TABLE Person (id INT64 NOT NULL, name STRING(100), age INT64) PRIMARY KEY (id)",
    "CREATE TABLE Account (id INT64 NOT NULL, nick STRING(100)) PRIMARY KEY (id)",
]
BACKENDS = ["native", "threaded"]
_NAMES = itertools.count(1)

NASTY = [
    "it's",
    'say "hi"',
    "back\\slash",
    "two\nlines",
    "tab\there",
    "café ñ 日本",
    "emoji \U0001f600",
    "100% [ok] {x} @y",
]
"""Descriptions that need escaping: quotes, a backslash, control characters and non-ASCII."""


@pytest.fixture(scope="module", params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest_asyncio.fixture(scope="module")
async def path(cloud_database_factory: CloudDatabaseFactory) -> DatabasePath:
    return await cloud_database_factory(SCHEMA)


@pytest_asyncio.fixture(scope="module")
async def engine(backend: str, path: DatabasePath) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(f"spanner+aiospanner:///{path}?backend={backend}")
    yield engine
    await engine.dispose()


def build(
    *,
    description: str | None = "People",
    synonyms: tuple[str, ...] = ("human", "user"),
    name_description: str | None = "The full name",
    shout_description: str | None = "Shouted",
    **options: bool,
) -> PropertyGraph:
    """A graph with a unique name on its own metadata, over the tables of ``SCHEMA``."""
    metadata = MetaData()
    person = Table(
        "Person",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("name", String(100)),
        Column("age", BigInteger),
    )
    account = Table(
        "Account",
        metadata,
        Column("id", BigInteger, primary_key=True, autoincrement=False),
        Column("nick", String(100)),
    )
    name = Described("name", name_description) if name_description else "name"
    shout = func.concat(person.c.name, "!")
    return PropertyGraph(
        f"opt_{next(_NAMES)}",
        metadata,
        [
            NodeTable(
                person,
                key=["id"],
                labels=[
                    DefaultLabel(
                        Properties(
                            name,
                            "age",
                            shout=Described(shout, shout_description)
                            if shout_description
                            else shout,
                        ),
                        description=description,
                        synonyms=synonyms,
                    )
                ],
            ),
            NodeTable(account, key=["id"]),
        ],
        **options,
    )


class Created:
    """A graph created on the instance and dropped when the block ends."""

    def __init__(self, engine: AsyncEngine, graph: PropertyGraph) -> None:
        self.engine = engine
        self.graph = graph

    async def __aenter__(self) -> Created:
        async with self.engine.begin() as conn:
            await conn.execute(CreatePropertyGraph(self.graph))
        return self

    async def __aexit__(self, *exc: object) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(DropPropertyGraph(self.graph.name, if_exists=True))

    async def reflected(self) -> Any:
        async with self.engine.connect() as conn:
            graphs = await conn.run_sync(lambda sync: sync.dialect.get_property_graphs(sync))
        return next(graph for graph in graphs if graph["name"] == self.graph.name)

    async def diffs(self) -> list[Any]:
        """What autogenerate finds for this graph between its metadata and the database.

        The metadata may hold other graphs, such as the original of a rebuilt one, which
        the database no longer has: only the differences that name this graph count.
        """

        def compare(conn: Any) -> list[Any]:
            context = MigrationContext.configure(conn, opts={"compare_type": True})
            found: list[Any] = []

            def flatten(items: list[Any]) -> None:
                for item in items:
                    if isinstance(item, list):
                        flatten(item)
                    elif "property_graph" in str(item[0]) and f"'{self.graph.name}'" in str(
                        item[1:]
                    ):
                        found.append(item)

            flatten(compare_metadata(context, self.graph.metadata))
            return found

        async with self.engine.connect() as conn:
            return await conn.run_sync(compare)


def options_of(reflected: Any, owner: str) -> dict[str, Any]:
    """The options Cloud Spanner reports for a label (by name) or a property."""
    for label in reflected["labels"]:
        if label["name"] == owner:
            return dict(label.get("options", {}))
    for element in (*reflected["node_tables"], *reflected["edge_tables"]):
        for prop in element["properties"]:
            if prop["name"] == owner:
                return dict(prop.get("options", {}))
    raise AssertionError(f"{owner} not in {reflected!r}")


async def test_the_options_are_accepted_and_reported(engine: AsyncEngine) -> None:
    graph = build(validate_element_key_uniqueness=False)
    async with Created(engine, graph) as created:
        reflected = await created.reflected()
        assert options_of(reflected, "Person") == {
            "description": "People",
            "synonyms": ["human", "user"],
        }
        assert options_of(reflected, "name") == {"description": "The full name"}
        assert options_of(reflected, "shout") == {"description": "Shouted"}
        assert options_of(reflected, "age") == {}
        assert reflected["options"]["validate_element_key_uniqueness"] is False
        assert reflected["options"]["allow_view_with_volatile_column"] is False


async def test_autogenerate_finds_no_difference_once_created(engine: AsyncEngine) -> None:
    graph = build(validate_element_key_uniqueness=False)
    async with Created(engine, graph) as created:
        reflected = await created.reflected()
        assert declared_signature(graph) == reflected_signature(reflected)
        assert await created.diffs() == []


async def test_a_graph_without_options_matches_the_defaults_cloud_fills_in(
    engine: AsyncEngine,
) -> None:
    graph = build(description=None, synonyms=(), name_description=None, shout_description=None)
    async with Created(engine, graph) as created:
        reflected = await created.reflected()
        assert options_of(reflected, "Person") == {}
        assert reflected["options"]["validate_element_key_uniqueness"] is True
        assert await created.diffs() == []
        rebuilt = PropertyGraph.from_reflected(reflected, MetaData())
        assert rebuilt.validate_element_key_uniqueness is None
        assert rebuilt.allow_view_with_volatile_column is None


@pytest.mark.parametrize("text", NASTY)
async def test_a_description_that_needs_escaping_comes_back_as_written(
    engine: AsyncEngine, text: str
) -> None:
    graph = build(description=text, synonyms=(text, "plain"), name_description=text)
    async with Created(engine, graph) as created:
        reflected = await created.reflected()
        assert options_of(reflected, "Person") == {"description": text, "synonyms": [text, "plain"]}
        assert options_of(reflected, "name") == {"description": text}
        assert declared_signature(graph) == reflected_signature(reflected)
        assert await created.diffs() == []


async def test_a_graph_rebuilt_from_reflection_keeps_the_options(engine: AsyncEngine) -> None:
    graph = build(validate_element_key_uniqueness=False, allow_view_with_volatile_column=True)
    async with Created(engine, graph) as created:
        reflected = await created.reflected()
    rebuilt = PropertyGraph.from_reflected(reflected, graph.metadata, name=f"{graph.name}_copy")
    assert rebuilt.validate_element_key_uniqueness is False
    assert rebuilt.allow_view_with_volatile_column is True
    async with Created(engine, rebuilt) as copy:
        assert reflected_signature(await copy.reflected()) == reflected_signature(reflected)
        assert await copy.diffs() == []


async def test_a_changed_option_is_a_difference(engine: AsyncEngine) -> None:
    graph = build()
    async with Created(engine, graph) as created:
        for changed in (
            build(description="Other"),
            build(synonyms=("human",)),
            build(name_description="Another"),
            build(shout_description=None),
            build(validate_element_key_uniqueness=False),
        ):
            reflected = await created.reflected()
            assert declared_signature(changed) != reflected_signature(reflected)
