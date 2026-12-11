"""``OPTIONS`` on the default label and on the properties of a property graph.

Cloud Spanner accepts ``OPTIONS (description, synonyms)`` after ``DEFAULT LABEL`` and
``OPTIONS (description)`` after a property, and reports them in the metadata JSON. The
emulator rejects both, so these tests cover the DDL text, the parser and the
comparison with a description in the shape Cloud Spanner returns.
"""

from __future__ import annotations

from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import exc, func

from aiospanner.alembic.graphs import declared_signature, explicit_graph, reflected_signature
from aiospanner.sqlalchemy import (
    CreatePropertyGraph,
    DefaultLabel,
    Described,
    GraphLabel,
    NodeTable,
    NoProperties,
    Properties,
    PropertyGraph,
    SpannerDialect,
    parse_property_graph,
)
from aiospanner.sqlalchemy.graph_reflection import _option_value
from graph_models import declare


def graph(
    description: str | None = "People",
    synonyms: tuple[str, ...] = ("human", "user"),
    name_description: str | None = "The full name",
    shout_description: str | None = "Shouted",
    **options: bool,
) -> PropertyGraph:
    metadata = sa.MetaData()
    person = declare(metadata)["Person"]
    name = Described("name", name_description) if name_description else "name"
    return PropertyGraph(
        "g",
        metadata,
        [
            NodeTable(
                person,
                key=["id"],
                labels=[
                    DefaultLabel(
                        Properties(
                            name,
                            shout=(
                                Described(func.concat(person.c.name, "!"), shout_description)
                                if shout_description
                                else func.concat(person.c.name, "!")
                            ),
                        ),
                        description=description,
                        synonyms=synonyms,
                    )
                ],
            )
        ],
        **options,
    )


def ddl(value: PropertyGraph) -> str:
    return str(CreatePropertyGraph(value).compile(dialect=SpannerDialect()))


def metadata_document(
    label_options: list[dict[str, str]] | None = None,
    name_options: list[dict[str, str]] | None = None,
    shout_options: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """What Cloud Spanner reports for ``graph()``, with the options as it writes them."""

    def definition(name: str, expression: str, options: list[dict[str, str]] | None) -> Any:
        entry: dict[str, Any] = {"propertyDeclarationName": name, "valueExpressionSql": expression}
        if options:
            entry["options"] = options
        return entry

    label: dict[str, Any] = {"name": "Person", "propertyDeclarationNames": ["name", "shout"]}
    if label_options:
        label["options"] = label_options
    return {
        "catalog": "",
        "schema": "",
        "name": "g",
        "nodeTables": [
            {
                "kind": "NODE",
                "name": "Person",
                "baseCatalogName": "",
                "baseSchemaName": "",
                "baseTableName": "Person",
                "keyColumns": ["id"],
                "labelNames": ["Person"],
                "propertyDefinitions": [
                    definition("name", "name", name_options),
                    definition("shout", "CONCAT(name, '!')", shout_options),
                ],
            }
        ],
        "labels": [label],
        "propertyDeclarations": [
            {"name": "name", "type": "STRING"},
            {"name": "shout", "type": "STRING"},
        ],
    }


CLOUD = metadata_document(
    label_options=[
        {"name": "description", "type": "STRING", "value": "'People'"},
        {"name": "synonyms", "type": "ARRAY<STRING>", "value": "['human', 'user']"},
    ],
    name_options=[{"name": "description", "type": "STRING", "value": "'The full name'"}],
    shout_options=[{"name": "description", "type": "STRING", "value": "'Shouted'"}],
)


# --- DDL ---------------------------------------------------------------------------------


def test_the_default_label_and_the_properties_render_their_options() -> None:
    text = ddl(graph())
    assert (
        "DEFAULT LABEL OPTIONS (description = 'People', synonyms = ['human', 'user']) "
        "PROPERTIES (name OPTIONS (description = 'The full name'), "
        "concat(name, '!') AS shout OPTIONS (description = 'Shouted'))"
    ) in text


def test_an_option_that_is_not_set_is_left_out() -> None:
    text = ddl(graph(description=None, synonyms=(), name_description=None))
    assert "DEFAULT LABEL PROPERTIES (name, concat(name, '!') AS shout OPTIONS" in text
    only_synonyms = ddl(graph(description=None, name_description=None))
    assert "DEFAULT LABEL OPTIONS (synonyms = ['human', 'user']) PROPERTIES" in only_synonyms


def test_a_description_is_escaped_as_a_googlesql_string() -> None:
    text = ddl(graph(description="it's a \\ test\nwith a line", synonyms=("a'b",)))
    assert "description = 'it\\'s a \\\\ test\\nwith a line'" in text
    assert "synonyms = ['a\\'b']" in text


def test_a_graph_label_takes_no_options() -> None:
    # Cloud Spanner rejects OPTIONS after LABEL name: only DefaultLabel has the arguments.
    with pytest.raises(TypeError):
        GraphLabel("Person", description="People")  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "build",
    [
        lambda: DefaultLabel(description=1),
        lambda: DefaultLabel(synonyms="human"),
        lambda: DefaultLabel(synonyms=["human", 1]),
        lambda: Described("name", 1),
        lambda: Properties(Described("name", "x"), shout=Described("not an expression", "x")),
    ],
)
def test_options_are_validated(build: Any) -> None:
    with pytest.raises(exc.ArgumentError):
        build()


def test_a_described_property_keeps_its_place_and_name() -> None:
    column = sa.Column("age", sa.BigInteger)
    properties = Properties("id", Described(column, "Age"), Described("name", "Name"))
    assert properties.columns == ("id", "age", "name")
    assert properties.descriptions == (("age", "Age"), ("name", "Name"))
    assert Properties("id", "name").descriptions == ()


# --- the metadata JSON ---------------------------------------------------------------------


def test_the_options_of_cloud_spanner_are_decoded() -> None:
    reflected = parse_property_graph("g", CLOUD)
    assert reflected["labels"][0]["options"] == {
        "description": "People",
        "synonyms": ["human", "user"],
    }
    properties = {p["name"]: p for p in reflected["node_tables"][0]["properties"]}
    assert properties["name"]["options"] == {"description": "The full name"}
    assert properties["shout"]["options"] == {"description": "Shouted"}


def test_a_document_without_options_reflects_none() -> None:
    reflected = parse_property_graph("g", metadata_document())
    assert "options" not in reflected["labels"][0]
    assert all("options" not in p for p in reflected["node_tables"][0]["properties"])


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("'People'", "People"),
        ("'it''s'", "it's"),
        ("''", ""),
        ("''''", "'"),
        ("'a'' b'", "a' b"),
        # Only a quote is doubled: a backslash and a control character come as written.
        ("'a\\b\n\t'", "a\\b\n\t"),
        ("""'say "hi"'""", 'say "hi"'),
        ("['human', 'user']", ["human", "user"]),
        ("['it''s', 'plain']", ["it's", "plain"]),
        ("[]", []),
        ("TRUE", True),
        # A form that was not seen from Cloud Spanner comes back as the text it reported.
        ("r'raw'", "r'raw'"),
        ('"People"', '"People"'),
        ("'it\\'s'", "'it\\'s'"),
        ("['unterminated'", "['unterminated'"),
        ("'a' 'b'", "'a' 'b'"),
        ("42", "42"),
    ],
)
def test_an_option_value_is_decoded_or_kept_as_text(text: str, value: Any) -> None:
    assert _option_value(text) == value


# --- comparison with the database -----------------------------------------------------------


def test_the_declared_and_the_reflected_signature_agree() -> None:
    declared = declared_signature(graph())
    assert declared == reflected_signature(parse_property_graph("g", CLOUD))
    element = declared.elements[0]
    assert element.label_options == (
        ("person", (("description", "People"), ("synonyms", ("human", "user")))),
    )
    assert element.property_options == (
        ("name", (("description", "The full name"),)),
        ("shout", (("description", "Shouted"),)),
    )


@pytest.mark.parametrize(
    "changed",
    [
        graph(description="Persons"),
        graph(synonyms=("human",)),
        graph(name_description="A name"),
        graph(name_description=None),
        graph(description=None, synonyms=()),
    ],
)
def test_a_changed_option_is_a_difference(changed: PropertyGraph) -> None:
    assert declared_signature(changed) != reflected_signature(parse_property_graph("g", CLOUD))


def test_a_reported_option_the_declaration_lacks_is_a_difference() -> None:
    plain = graph(description=None, synonyms=(), name_description=None)
    assert declared_signature(plain) != reflected_signature(parse_property_graph("g", CLOUD))
    assert declared_signature(plain) == reflected_signature(
        parse_property_graph(
            "g",
            metadata_document(
                shout_options=[{"name": "description", "type": "STRING", "value": "'Shouted'"}]
            ),
        )
    )


def test_options_other_than_the_known_ones_are_not_compared() -> None:
    document = metadata_document(
        label_options=[
            {"name": "description", "type": "STRING", "value": "'People'"},
            {"name": "synonyms", "type": "ARRAY<STRING>", "value": "['human', 'user']"},
            {"name": "something_new", "type": "STRING", "value": "'x'"},
        ],
        name_options=[{"name": "description", "type": "STRING", "value": "'The full name'"}],
        shout_options=[{"name": "description", "type": "STRING", "value": "'Shouted'"}],
    )
    assert declared_signature(graph()) == reflected_signature(parse_property_graph("g", document))


# --- the snapshot of a migration and the rebuilt graph --------------------------------------


def test_the_explicit_graph_keeps_the_options() -> None:
    text = ddl(explicit_graph(graph()))
    assert "DEFAULT LABEL OPTIONS (description = 'People', synonyms = ['human', 'user'])" in text
    assert "name OPTIONS (description = 'The full name')" in text
    assert "AS shout OPTIONS (description = 'Shouted')" in text
    assert 'LABEL "Person"' not in text
    assert "LABEL Person" not in text


def test_the_explicit_graph_of_a_graph_without_options_is_unchanged() -> None:
    text = ddl(explicit_graph(graph(description=None, synonyms=(), name_description=None)))
    assert "OPTIONS" in text  # the derived property is still described
    plain = sa.MetaData()
    person = declare(plain)["Person"]
    simple = PropertyGraph("g", plain, [NodeTable(person, labels=[DefaultLabel(NoProperties())])])
    assert "OPTIONS" not in ddl(explicit_graph(simple))


def test_a_graph_rebuilt_from_reflection_keeps_the_options() -> None:
    reflected = parse_property_graph("g", CLOUD)
    rebuilt = PropertyGraph.from_reflected(reflected, sa.MetaData())
    text = ddl(rebuilt)
    assert "DEFAULT LABEL OPTIONS (description = 'People', synonyms = ['human', 'user'])" in text
    assert "name OPTIONS (description = 'The full name')" in text
    assert "shout OPTIONS (description = 'Shouted')" in text
    assert declared_signature(
        PropertyGraph.from_reflected(reflected, _with_tables())
    ) == reflected_signature(reflected)


def test_a_label_that_is_not_the_default_one_drops_its_reported_options() -> None:
    # Cloud Spanner cannot create options on LABEL name, so a rebuilt graph has none to keep.
    document = metadata_document()
    document["nodeTables"][0]["labelNames"] = ["Human"]
    document["labels"] = [
        {
            "name": "Human",
            "propertyDeclarationNames": ["name", "shout"],
            "options": [{"name": "description", "type": "STRING", "value": "'x'"}],
        }
    ]
    text = ddl(PropertyGraph.from_reflected(parse_property_graph("g", document), sa.MetaData()))
    assert "LABEL Human" in text or 'LABEL "Human"' in text
    assert "description = 'x'" not in text


def _with_tables() -> sa.MetaData:
    metadata = sa.MetaData()
    declare(metadata)
    return metadata


# --- the graph options ----------------------------------------------------------------------

GRAPH_OPTIONS = [
    {"name": "validate_element_key_uniqueness", "type": "BOOL", "value": "TRUE"},
    {"name": "allow_view_with_volatile_column", "type": "BOOL", "value": "FALSE"},
    {"name": "preserve_dynamic_case", "type": "BOOL", "value": "FALSE"},
]


def plain(**options: bool) -> PropertyGraph:
    """``graph()`` with no description or synonyms, as the documents below report it."""
    return graph(None, (), None, None, **options)


def with_graph_options(options: list[dict[str, str]]) -> dict[str, Any]:
    document = metadata_document()
    document["options"] = options
    return document


def test_the_graph_options_of_cloud_spanner_are_decoded() -> None:
    reflected = parse_property_graph("g", with_graph_options(GRAPH_OPTIONS))
    assert reflected["options"] == {
        "allow_view_with_volatile_column": False,
        "preserve_dynamic_case": False,
        "validate_element_key_uniqueness": True,
    }
    assert "options" not in parse_property_graph("g", metadata_document())


def test_a_graph_that_sets_nothing_matches_the_defaults_cloud_spanner_fills_in() -> None:
    reflected = parse_property_graph("g", with_graph_options(GRAPH_OPTIONS))
    assert declared_signature(plain()).options == (
        ("validate_element_key_uniqueness", True),
        ("allow_view_with_volatile_column", False),
    )
    assert declared_signature(plain()) == reflected_signature(reflected)
    assert declared_signature(plain(validate_element_key_uniqueness=True)) == reflected_signature(
        reflected
    )


def test_a_changed_graph_option_is_a_difference() -> None:
    reported = parse_property_graph("g", with_graph_options(GRAPH_OPTIONS))
    assert declared_signature(plain(validate_element_key_uniqueness=False)) != reflected_signature(
        reported
    )
    assert declared_signature(plain(allow_view_with_volatile_column=True)) != reflected_signature(
        reported
    )
    off = [{**GRAPH_OPTIONS[0], "value": "FALSE"}, *GRAPH_OPTIONS[1:]]
    assert declared_signature(plain(validate_element_key_uniqueness=False)) == reflected_signature(
        parse_property_graph("g", with_graph_options(off))
    )
    assert declared_signature(plain()) != reflected_signature(
        parse_property_graph("g", with_graph_options(off))
    )


def test_a_database_that_reports_no_graph_options_matches_any_declaration() -> None:
    # The emulator reports none: comparing them would be a difference no migration removes.
    reflected = reflected_signature(parse_property_graph("g", metadata_document()))
    assert reflected.options is None
    assert declared_signature(plain(validate_element_key_uniqueness=False)) == reflected
    assert reflected == declared_signature(plain(allow_view_with_volatile_column=True))


def test_a_graph_rebuilt_from_reflection_keeps_the_options_that_are_not_the_default() -> None:
    off = [{**GRAPH_OPTIONS[0], "value": "FALSE"}, {**GRAPH_OPTIONS[1], "value": "TRUE"}]
    rebuilt = PropertyGraph.from_reflected(
        parse_property_graph("g", with_graph_options(off)), sa.MetaData()
    )
    assert rebuilt.validate_element_key_uniqueness is False
    assert rebuilt.allow_view_with_volatile_column is True
    assert (
        "OPTIONS (validate_element_key_uniqueness = false, allow_view_with_volatile_column = true)"
        in ddl(rebuilt)
    )
    defaults = PropertyGraph.from_reflected(
        parse_property_graph("g", with_graph_options(GRAPH_OPTIONS)), sa.MetaData()
    )
    assert defaults.validate_element_key_uniqueness is None
    assert defaults.allow_view_with_volatile_column is None
    assert not ddl(defaults).endswith(")))")
    assert "validate_element_key_uniqueness" not in ddl(defaults)
