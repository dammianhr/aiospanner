"""Reflecting property graphs: the parser, the dialect methods and ``from_reflected()``.

The JSON documents are the ones the emulator returned for the graphs of
``test_graph_contract.py`` (``tests/fixtures/property_graphs.json``), so the
parser meets the real quirks of ADR-0006 here without a database.
"""

from __future__ import annotations

import copy
import json
import pathlib
import random
from typing import Any

import pytest
from sqlalchemy import MetaData, exc

from aiospanner.sqlalchemy import (
    CreatePropertyGraph,
    NoSuchPropertyGraphError,
    PropertyGraph,
    SpannerDialect,
    SpannerPGDialect,
    parse_property_graph,
    property_graphs,
)

FIXTURES: dict[str, dict[str, Any]] = json.loads(
    (pathlib.Path(__file__).parent.parent / "fixtures" / "property_graphs.json").read_text()
)


def reflect(name: str) -> Any:
    return parse_property_graph(name, FIXTURES[name])


def ddl(graph: PropertyGraph) -> str:
    return str(CreatePropertyGraph(graph).compile(dialect=SpannerDialect()))


def rebuilt(name: str) -> PropertyGraph:
    return PropertyGraph.from_reflected(reflect(name))


# --- the parser ---------------------------------------------------------------------------


def shuffled(value: Any, rng: random.Random) -> Any:
    """The same document with every list in another order, except the ordered ones."""
    if isinstance(value, dict):
        return {
            key: item
            if key in {"keyColumns", "edgeTableColumns", "nodeTableColumns"}
            else shuffled(item, rng)
            for key, item in value.items()
        }
    if isinstance(value, list):
        items = [shuffled(item, rng) for item in value]
        rng.shuffle(items)
        return items
    return value


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_the_parser_ignores_the_order_spanner_returns(name: str) -> None:
    expected = reflect(name)
    for seed in range(5):
        document = shuffled(copy.deepcopy(FIXTURES[name]), random.Random(seed))
        assert parse_property_graph(name, document) == expected


def test_the_parser_accepts_json_text() -> None:
    assert parse_property_graph("g_min", json.dumps(FIXTURES["g_min"])) == reflect("g_min")


def test_a_minimal_graph() -> None:
    graph = reflect("g_min")
    assert graph["name"] == "g_min"
    assert [e["table"] for e in graph["node_tables"]] == ["Account", "Person"]
    (edge,) = graph["edge_tables"]
    assert edge["table"] == "PersonOwnAccount"
    assert edge["key"] == ["id", "account_id"]
    assert edge["source"] == {"node": "Person", "edge_columns": ["id"], "node_columns": ["id"]}
    assert edge["destination"] == {
        "node": "Account",
        "edge_columns": ["account_id"],
        "node_columns": ["id"],
    }
    person = graph["node_tables"][1]
    assert person["labels"] == ["Person"]
    assert [p["name"] for p in person["properties"]] == ["age", "id", "kind", "name", "props"]
    assert graph["property_types"]["age"] == "INT64"
    assert graph["property_types"]["props"] == "JSON"
    assert person["dynamic_label"] is None


def test_the_alias_survives_only_in_the_references() -> None:
    graph = reflect("g_alias")
    assert [e["table"] for e in graph["node_tables"]] == ["Account", "Person"]
    (edge,) = graph["edge_tables"]
    assert (edge["source"]["node"], edge["destination"]["node"]) == ("P", "A")
    assert [e["labels"] for e in graph["node_tables"]] == [["A"], ["Human"]]


def test_no_properties_leaves_keys_out_and_the_parser_copes() -> None:
    graph = reflect("g_noprops")
    assert graph["node_tables"][0]["properties"] == []
    assert graph["labels"] == [{"name": "Person", "properties": []}]
    assert graph["property_types"] == {}


def test_dynamic_label_and_properties() -> None:
    (person,) = reflect("g_dyn")["node_tables"]
    assert (person["dynamic_label"], person["dynamic_properties"]) == ("kind", "props")


def test_expressions_come_back_as_written() -> None:
    (person,) = reflect("g_expr")["node_tables"]
    assert {p["name"]: p["expression"] for p in person["properties"]} == {
        "id": "id",
        "next_age": "age + 1",
        "shout": "CONCAT(name, '!')",
    }


def test_two_elements_of_one_table_are_told_apart_by_their_labels() -> None:
    graph = reflect("g_dup2")
    assert [(e["table"], e["labels"]) for e in graph["node_tables"]] == [
        ("Person", ["A"]),
        ("Person", ["B"]),
    ]


@pytest.mark.parametrize("document", [{}, {"nodeTables": "no"}, []])
def test_a_document_that_is_not_a_graph_raises(document: Any) -> None:
    with pytest.raises(ValueError, match="nodeTables"):
        parse_property_graph("g", document)


# --- the dialect methods --------------------------------------------------------------------


class Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self.rows


class FakeConnection:
    """Answers the three reflection queries from the fixtures."""

    def __init__(self) -> None:
        self.queries: list[tuple[str, dict[str, Any]]] = []

    def execute(self, statement: Any, params: dict[str, Any]) -> Result:
        sql = str(statement)
        self.queries.append((sql, params))
        graphs = sorted(FIXTURES.items())
        if "PROPERTY_GRAPH_METADATA_JSON" not in sql:
            if "SELECT 1" in sql:
                wanted = params["name"].lower()
                return Result([(1,)] if any(n.lower() == wanted for n, _ in graphs) else [])
            return Result([(name,) for name, _ in graphs])
        if "LOWER(" in sql:
            wanted = params["name"].lower()
            return Result([(n, d) for n, d in graphs if n.lower() == wanted])
        return Result(list(graphs))


def test_names_and_existence() -> None:
    dialect, connection = SpannerDialect(), FakeConnection()
    assert dialect.get_property_graph_names(connection) == sorted(FIXTURES)
    assert dialect.has_property_graph(connection, "g_min") is True
    assert dialect.has_property_graph(connection, "G_MIN") is True
    assert dialect.has_property_graph(connection, "missing") is False
    assert "PROPERTY_GRAPH_SCHEMA = ''" in connection.queries[0][0]


def test_get_property_graph_and_get_property_graphs() -> None:
    dialect, connection = SpannerDialect(), FakeConnection()
    assert dialect.get_property_graph(connection, "g_alias") == reflect("g_alias")
    assert dialect.get_property_graph(connection, "G_ALIAS")["name"] == "g_alias"
    assert dialect.get_property_graphs(connection) == [reflect(n) for n in sorted(FIXTURES)]
    with pytest.raises(NoSuchPropertyGraphError):
        dialect.get_property_graph(connection, "missing")
    assert issubclass(NoSuchPropertyGraphError, exc.NoSuchTableError)


def test_postgresql_dialect_has_no_graphs() -> None:
    dialect, connection = SpannerPGDialect(), FakeConnection()
    assert dialect.get_property_graph_names(connection) == []
    assert dialect.get_property_graphs(connection) == []
    assert dialect.has_property_graph(connection, "g_min") is False
    with pytest.raises(NoSuchPropertyGraphError):
        dialect.get_property_graph(connection, "g_min")
    assert connection.queries == []  # nothing is sent to a database that has no such tables


# --- from_reflected -----------------------------------------------------------------------------


def test_a_minimal_graph_is_rebuilt() -> None:
    assert ddl(rebuilt("g_min")) == (
        "CREATE PROPERTY GRAPH g_min NODE TABLES ("
        "Account KEY (id) LABEL Account PROPERTIES (blocked, create_time, id, nick), "
        "Person KEY (id) LABEL Person PROPERTIES (age, id, kind, name, props)) "
        "EDGE TABLES (PersonOwnAccount KEY (id, account_id) "
        "SOURCE KEY (id) REFERENCES Person (id) "
        "DESTINATION KEY (account_id) REFERENCES Account (id) LABEL PersonOwnAccount PROPERTIES (account_id, id, since))"
    )


def test_aliases_come_back_from_references_and_labels() -> None:
    text = ddl(rebuilt("g_alias"))
    assert "Person AS P KEY (id) LABEL Human PROPERTIES (age, name)" in text
    assert "Account AS A KEY (id) LABEL A PROPERTIES (blocked, id, nick)" in text
    assert (
        "SOURCE KEY (id) REFERENCES P (id) DESTINATION KEY (account_id) REFERENCES A (id)" in text
    )
    assert "LABEL Owns PROPERTIES (since)" in text


def test_no_properties_and_expressions() -> None:
    assert "Person KEY (id) LABEL Person NO PROPERTIES" in ddl(rebuilt("g_noprops"))
    assert ddl(rebuilt("g_expr")) == (
        "CREATE PROPERTY GRAPH g_expr NODE TABLES (Person KEY (id) LABEL Person "
        "PROPERTIES (id, age + 1 AS next_age, CONCAT(name, '!') AS shout))"
    )


def test_dynamic_columns_are_kept() -> None:
    text = ddl(rebuilt("g_dyn"))
    assert text.endswith("DYNAMIC LABEL (kind) DYNAMIC PROPERTIES (props))")


def test_one_table_behind_two_elements_gets_distinct_names() -> None:
    graph = rebuilt("g_dup2")
    assert [e.name for e in graph.node_tables] == ["Person", "Person_2"]
    text = ddl(graph)
    assert "Person KEY (id) LABEL A" in text
    assert "Person AS Person_2 KEY (id) LABEL B" in text


def test_a_graph_named_like_a_reserved_word() -> None:
    graph = rebuilt("Group")
    assert graph.name == "Group"
    assert ddl(graph).startswith(
        "CREATE PROPERTY GRAPH `Group` NODE TABLES (Person KEY (id) LABEL `Order`"
    )


def test_from_reflected_registers_and_uses_the_tables_it_finds() -> None:
    from sqlalchemy import BigInteger, Column, Table

    metadata = MetaData()
    person = Table("Person", metadata, Column("id", BigInteger, primary_key=True))
    graph = PropertyGraph.from_reflected(reflect("g_noprops"), metadata, name="copy")
    assert property_graphs(metadata) == {"copy": graph}
    assert graph.node_tables[0].table is person


def test_unmatched_references_raise_rather_than_guess() -> None:
    reflected = reflect("g_alias")
    for edge in reflected["edge_tables"]:
        edge["source"]["node"], edge["destination"]["node"] = "X", "Y"
    # Two nodes, two references, and neither name matches a table or a label.
    for node in reflected["node_tables"]:
        node["labels"] = ["Z" + node["table"]]
    with pytest.raises(exc.ArgumentError, match="cannot be matched"):
        PropertyGraph.from_reflected(reflected)


def test_a_reference_is_matched_to_the_one_node_left() -> None:
    reflected = reflect("g_alias")
    for node in reflected["node_tables"]:
        node["labels"] = ["Z" + node["table"]]
    for edge in reflected["edge_tables"]:
        edge["source"]["node"] = "Person"  # matched by table
        edge["destination"]["node"] = "Alias"  # the one node left is Account
    graph = PropertyGraph.from_reflected(reflected)
    assert [e.name for e in graph.node_tables] == ["Alias", "Person"]
    assert "Account AS Alias" in ddl(graph)


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_every_recorded_graph_rebuilds_into_valid_ddl(name: str) -> None:
    text = ddl(rebuilt(name))
    assert text.startswith("CREATE PROPERTY GRAPH ")
    assert "ALL COLUMNS" not in text  # always expanded


def test_a_rebuilt_graph_reflects_to_the_same_description_in_the_parser_sense() -> None:
    """Rebuilding and re-rendering names every label and property the original had."""
    original = reflect("g_alias")
    text = ddl(rebuilt("g_alias"))
    for label in original["labels"]:
        assert f"LABEL {label['name']}" in text
        for property_name in label["properties"]:
            assert property_name in text


# --- the element name ------------------------------------------------------------------------


def with_reported_aliases(name: str, **aliases: str) -> Any:
    """The fixture of a graph as a database would return it if ``name`` were the alias."""
    document = copy.deepcopy(FIXTURES[name])
    for element in (*document["nodeTables"], *document.get("edgeTables", [])):
        label = element["labelNames"][0]
        if label in aliases:
            element["name"] = aliases[label]
    return parse_property_graph(name, document)


def test_the_element_name_is_kept_and_is_the_table_on_the_emulator() -> None:
    for name in FIXTURES:
        graph = reflect(name)
        assert all(
            element["name"] == element["table"]
            for element in (*graph["node_tables"], *graph["edge_tables"])
        )


def test_a_reported_alias_is_the_alias_even_where_references_cannot_say() -> None:
    """Two nodes and two references that match no table and no label: now certain."""
    reflected = reflect("g_alias")
    for node in reflected["node_tables"]:
        node["labels"] = ["Z" + node["table"]]
        node["name"] = {"Person": "Alpha", "Account": "Beta"}[node["table"]]
    for edge in reflected["edge_tables"]:
        edge["source"]["node"], edge["destination"]["node"] = "Alpha", "Beta"
        edge["name"] = "Owns"
    text = ddl(PropertyGraph.from_reflected(reflected))
    assert "Person AS Alpha KEY (id)" in text
    assert "Account AS Beta KEY (id)" in text
    assert "SOURCE KEY (id) REFERENCES Alpha (id)" in text
    assert "PersonOwnAccount AS Owns KEY (id, account_id)" in text


def test_an_equal_name_leaves_the_matching_by_references_in_charge() -> None:
    assert "Person AS P KEY (id) LABEL Human" in ddl(rebuilt("g_alias"))


def test_a_reference_in_another_case_is_matched_to_its_table() -> None:
    """Spanner names ignore case, and the document keeps the reference as it was written."""
    reflected = reflect("g_min")
    for edge in reflected["edge_tables"]:
        for end in ("source", "destination"):
            edge[end]["node"] = edge[end]["node"].lower()  # type: ignore[literal-required]
    text = ddl(PropertyGraph.from_reflected(reflected))
    assert "REFERENCES person (" in text or "REFERENCES account (" in text
    assert " AS person" not in text
    assert " AS account" not in text
