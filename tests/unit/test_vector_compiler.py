import decimal
import re
import warnings

import pytest
from google.cloud.spanner_v1 import param_types
from sqlalchemy import (
    ARRAY,
    JSON,
    REAL,
    BigInteger,
    Column,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    TypeDecorator,
    bindparam,
    exc,
    select,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, aliased, mapped_column
from sqlalchemy.schema import CreateIndex, DropIndex
from sqlalchemy.sql import visitors

from aiospanner import InvalidVectorQueryError
from aiospanner.sqlalchemy import (
    FLOAT32,
    FLOAT64,
    Vector,
    approx_cosine_distance,
    approx_dot_product,
    approx_euclidean_distance,
    cosine_distance,
    dot_product,
    euclidean_distance,
    force_index,
)
from aiospanner.sqlalchemy.dialect import SpannerDialect
from aiospanner.sqlalchemy.types import spanner_param_type

dialect = SpannerDialect()
metadata = MetaData()


class Embedding(TypeDecorator):
    impl = Vector
    cache_ok = True


docs = Table(
    "docs",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("title", String(50)),
    Column("embedding", Vector(3)),
    Column("required", Vector(3), nullable=False),
    Column("wide", Vector(2, "FLOAT64")),
    Column("plain", ARRAY(FLOAT32)),
    Column("doubles", ARRAY(Float)),
    Column("variant", ARRAY(Float).with_variant(Vector(2), "spanner")),
    Column("decorated", Embedding(3)),
    Column("tags", ARRAY(String(10))),
    Column("rank", Integer),
    Column("meta", JSON),
)
reserved = Table(
    "order",
    metadata,
    Column("id", BigInteger, primary_key=True),
    Column("select", Vector(2), nullable=False),
    Column("group", String(10)),
)


class Base(DeclarativeBase):
    pass


class Doc(Base):
    __tablename__ = "orm_docs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    embedding: Mapped[list[float] | None] = mapped_column(Vector(3))


def sql(statement, **kw) -> str:
    return re.sub(r"\s+", " ", str(statement.compile(dialect=dialect, **kw))).strip()


def ddl(element) -> str:
    return re.sub(r"\s+", " ", str(element.compile(dialect=dialect))).strip()


def bound_type(statement, name: str = "param_1"):
    """The Spanner type the cursor receives for a parameter."""
    bind = statement.compile(dialect=dialect).binds[name]
    return spanner_param_type(bind.type.dialect_impl(dialect))


QUERY = [1.0, 0.0, 0.0]


class TestDistanceFunctions:
    @pytest.mark.parametrize(
        ("function", "name"),
        [
            (cosine_distance, "COSINE_DISTANCE"),
            (euclidean_distance, "EUCLIDEAN_DISTANCE"),
            (dot_product, "DOT_PRODUCT"),
        ],
    )
    def test_exact_function_renders_and_binds_the_query_as_the_column_type(
        self, function, name
    ) -> None:
        statement = select(docs.c.id).order_by(function(docs.c.embedding, QUERY)).limit(5)

        assert sql(statement) == (
            f"SELECT docs.id FROM docs ORDER BY {name}(docs.embedding, @param_1) LIMIT @param_2"
        )
        assert statement.compile(dialect=dialect).params["param_1"] == QUERY
        assert bound_type(statement) == param_types.Array(param_types.FLOAT32)

    @pytest.mark.parametrize(
        ("function", "name"),
        [
            (approx_cosine_distance, "APPROX_COSINE_DISTANCE"),
            (approx_euclidean_distance, "APPROX_EUCLIDEAN_DISTANCE"),
            (approx_dot_product, "APPROX_DOT_PRODUCT"),
        ],
    )
    def test_approx_function_renders_its_options_as_a_json_literal(self, function, name) -> None:
        statement = (
            select(docs.c.id)
            .order_by(function(docs.c.embedding, QUERY, num_leaves_to_search=10))
            .limit(5)
        )

        assert sql(statement) == (
            f"SELECT docs.id FROM docs ORDER BY {name}(docs.embedding, @param_1, "
            """options => JSON '{"num_leaves_to_search": 10}') LIMIT @param_2"""
        )
        assert bound_type(statement) == param_types.Array(param_types.FLOAT32)

    def test_approx_function_with_force_index_and_label(self) -> None:
        distance = approx_cosine_distance(QUERY, docs.c.embedding, num_leaves_to_search=3)
        statement = force_index(
            select(docs.c.id, distance.label("distance"))
            .where(docs.c.embedding.is_not(None))
            .order_by(distance.label("distance"))
            .limit(2),
            docs,
            "docs_by_embedding",
        )

        assert sql(statement) == (
            "SELECT docs.id, APPROX_COSINE_DISTANCE(@param_1, docs.embedding, "
            """options => JSON '{"num_leaves_to_search": 3}') AS distance """
            "FROM docs@{FORCE_INDEX=docs_by_embedding} WHERE docs.embedding IS NOT NULL "
            "ORDER BY distance LIMIT @param_2"
        )

    @pytest.mark.parametrize(
        "options",
        [{}, {"num_leaves_to_search": 10, "pct_leaves_to_search": 10.0}],
    )
    def test_approx_function_requires_exactly_one_search_option(self, options) -> None:
        with pytest.raises(InvalidVectorQueryError, match="exactly one search option"):
            approx_cosine_distance(docs.c.embedding, QUERY, **options)

    @pytest.mark.parametrize("value", [0, -1, True, False, "10", 1.5])
    def test_approx_function_rejects_invalid_num_leaves_to_search(self, value) -> None:
        with pytest.raises(InvalidVectorQueryError, match="num_leaves_to_search"):
            approx_cosine_distance(docs.c.embedding, QUERY, num_leaves_to_search=value)

    @pytest.mark.parametrize(
        ("value", "rendered"),
        [
            (10.0, "10.0"),
            (100, "100.0"),
            (0.5, "0.5"),
            (12.25, "12.25"),
            (1e-05, "0.00001"),
            (1e-10, "0.0000000001"),
        ],
    )
    def test_pct_leaves_to_search_renders_with_a_decimal_point(self, value, rendered) -> None:
        distance = approx_euclidean_distance(docs.c.embedding, QUERY, pct_leaves_to_search=value)

        assert sql(select(distance)) == (
            "SELECT APPROX_EUCLIDEAN_DISTANCE(docs.embedding, @param_1, "
            f"""options => JSON '{{"pct_leaves_to_search": {rendered}}}') """
            "AS approx_euclidean_distance_1 FROM docs"
        )

    @pytest.mark.parametrize(
        "value", [0, 0.0, -1.0, 100.5, True, "10.0", float("nan"), float("inf")]
    )
    def test_approx_function_rejects_invalid_pct_leaves_to_search(self, value) -> None:
        with pytest.raises(InvalidVectorQueryError, match="pct_leaves_to_search"):
            approx_cosine_distance(docs.c.embedding, QUERY, pct_leaves_to_search=value)

    def test_approx_function_needs_a_column(self) -> None:
        with pytest.raises(InvalidVectorQueryError, match="needs a column"):
            approx_cosine_distance(bindparam("a", type_=Vector(3)), QUERY, num_leaves_to_search=1)
        two_columns = approx_cosine_distance(
            docs.c.embedding, docs.c.required, num_leaves_to_search=1
        )
        assert sql(select(two_columns)).startswith(
            "SELECT APPROX_COSINE_DISTANCE(docs.embedding, docs.required, options => "
        )

    def test_num_leaves_to_search_is_part_of_the_cache_key(self) -> None:
        def key(leaves: int, query: list[float]):
            statement = select(docs.c.id).order_by(
                approx_cosine_distance(docs.c.embedding, query, num_leaves_to_search=leaves)
            )
            return statement._generate_cache_key()

        def pct_key(pct: float):
            statement = select(docs.c.id).order_by(
                approx_cosine_distance(docs.c.embedding, QUERY, pct_leaves_to_search=pct)
            )
            return statement._generate_cache_key()

        assert key(5, QUERY) == key(5, [0.0, 1.0, 0.0])  # parameter values do not split it
        assert key(5, QUERY) != key(6, QUERY)
        assert pct_key(5.0) != pct_key(6.0)
        assert pct_key(5.0) != key(5, QUERY)

    def test_result_type_is_float64(self) -> None:
        assert isinstance(cosine_distance(docs.c.embedding, QUERY).type, FLOAT64)
        statement = select(1 - approx_dot_product(docs.c.embedding, QUERY, num_leaves_to_search=1))
        assert isinstance(statement.selected_columns[0].type, Float)

    def test_value_on_either_side_and_orm_attributes(self) -> None:
        statement = select(Doc.id).order_by(euclidean_distance(QUERY, Doc.embedding)).limit(1)

        assert sql(statement) == (
            "SELECT orm_docs.id FROM orm_docs ORDER BY "
            "EUCLIDEAN_DISTANCE(@param_1, orm_docs.embedding) LIMIT @param_2"
        )
        assert bound_type(statement) == param_types.Array(param_types.FLOAT32)

    def test_float64_vector_binds_float64(self) -> None:
        statement = select(cosine_distance(docs.c.wide, (1, 2)))

        assert bound_type(statement) == param_types.Array(param_types.FLOAT64)
        assert statement.compile(dialect=dialect).construct_params()["param_1"] == [1, 2]

    @pytest.mark.parametrize(
        ("column", "expected"),
        [
            ("plain", param_types.Array(param_types.FLOAT32)),
            ("variant", param_types.Array(param_types.FLOAT32)),
            ("decorated", param_types.Array(param_types.FLOAT32)),
        ],
    )
    def test_float_arrays_variants_and_decorators_type_the_parameter(
        self, column, expected
    ) -> None:
        value = [1.0, 2.0] if column == "variant" else [1.0, 2.0, 3.0]
        statement = select(cosine_distance(docs.c[column], value))

        assert bound_type(statement) == expected

    def test_untyped_bindparam_takes_the_vector_type(self) -> None:
        statement = select(docs.c.id).order_by(dot_product(docs.c.embedding, bindparam("q")))

        assert sql(statement) == (
            "SELECT docs.id FROM docs ORDER BY DOT_PRODUCT(docs.embedding, @q)"
        )
        assert bound_type(statement, "q") == param_types.Array(param_types.FLOAT32)

    def test_two_parameters_need_one_typed_as_a_vector(self) -> None:
        statement = select(cosine_distance(bindparam("a", type_=Vector(2)), [1.0, 0.0]))

        assert bound_type(statement, "a") == param_types.Array(param_types.FLOAT32)
        assert bound_type(statement) == param_types.Array(param_types.FLOAT32)

    def test_two_vector_columns(self) -> None:
        assert sql(select(cosine_distance(docs.c.embedding, docs.c.required))) == (
            "SELECT COSINE_DISTANCE(docs.embedding, docs.required) AS cosine_distance_1 FROM docs"
        )

    def test_numpy_arrays_bind_as_lists(self) -> None:
        numpy = pytest.importorskip("numpy")
        statement = select(cosine_distance(docs.c.embedding, numpy.array([1, 2, 3])))

        assert sql(statement, compile_kwargs={"literal_binds": True}) == (
            "SELECT COSINE_DISTANCE(docs.embedding, ARRAY<FLOAT32>[1.0, 2.0, 3.0]) "
            "AS cosine_distance_1 FROM docs"
        )

    @pytest.mark.parametrize(
        ("a", "b"),
        [
            ([1.0, 0.0], [1.0, 0.0]),
            (docs.c.tags, ["a"]),
            (docs.c.rank, [1.0]),
            (docs.c.rank, docs.c.title),
            (bindparam("a"), bindparam("b")),
        ],
    )
    def test_arguments_without_a_vector_expression_are_rejected(self, a, b) -> None:
        with pytest.raises(InvalidVectorQueryError, match="needs a Vector"):
            cosine_distance(a, b)

    @pytest.mark.parametrize("value", ["1,2,3", b"abc", None, {"a": 1.0}])
    def test_values_that_are_not_vectors_are_rejected(self, value) -> None:
        with pytest.raises(InvalidVectorQueryError, match="needs a vector"):
            cosine_distance(docs.c.embedding, value)

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            ([1.0, None, 0.0], "NULL at position 1"),
            ([1.0, "x", 0.0], "needs numbers, got str at position 1"),
            ([1.0, True, 0.0], "needs numbers, got bool at position 1"),
            (5, "needs a vector, got int"),
        ],
    )
    def test_vector_elements_are_checked(self, value, message) -> None:
        with pytest.raises(InvalidVectorQueryError, match=message):
            euclidean_distance(docs.c.embedding, value)

    @pytest.mark.parametrize("column", ["plain", "doubles", "embedding"])
    @pytest.mark.parametrize(
        "value", [[1, 2, 3], (1, 2, 3), [decimal.Decimal("1"), decimal.Decimal("2.0"), 3]]
    )
    def test_query_vectors_bind_as_floats(self, column, value) -> None:
        params = select(euclidean_distance(docs.c[column], value)).compile(dialect=dialect).params

        assert params["param_1"] == [1.0, 2.0, 3.0]
        assert all(type(element) is float for element in params["param_1"])

    def test_numpy_scalars_are_not_vectors(self) -> None:
        numpy = pytest.importorskip("numpy")
        for value in (numpy.float32(1.0), numpy.array(1.0)):
            with pytest.raises(InvalidVectorQueryError, match="needs a vector, got"):
                cosine_distance(docs.c.embedding, value)

    @pytest.mark.parametrize(
        "build",
        [
            lambda v: cosine_distance(docs.c.plain, v),
            lambda v: euclidean_distance(docs.c.plain, v),
            lambda v: dot_product(docs.c.plain, v),
            lambda v: approx_cosine_distance(docs.c.plain, v, num_leaves_to_search=1),
            lambda v: approx_euclidean_distance(docs.c.plain, v, num_leaves_to_search=1),
            lambda v: approx_dot_product(docs.c.plain, v, num_leaves_to_search=1),
        ],
    )
    def test_empty_vectors_are_rejected(self, build) -> None:
        with pytest.raises(InvalidVectorQueryError, match="at least one element"):
            build([])

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_elements_are_rejected(self, bad) -> None:
        with pytest.raises(InvalidVectorQueryError, match=r"finite numbers, got .* at position 1"):
            dot_product(docs.c.embedding, [1.0, bad, 0.0])

    def test_int64_bounds_of_num_leaves_to_search(self) -> None:
        largest = approx_cosine_distance(
            docs.c.embedding, QUERY, num_leaves_to_search=9_223_372_036_854_775_807
        )
        assert "9223372036854775807" in sql(select(largest))
        with pytest.raises(InvalidVectorQueryError, match="at most 9223372036854775807"):
            approx_cosine_distance(docs.c.embedding, QUERY, num_leaves_to_search=2**63)

    def test_orm_traversal_and_aliasing_emit_no_warnings(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            statement = select(Doc.embedding).where(Doc.embedding.is_not(None))
            visitors.cloned_traverse(statement, {}, {})
            alias = aliased(Doc)
            aliased_sql = sql(select(alias.embedding).where(alias.embedding.is_not(None)))
            docs.alias().corresponding_column(docs.c.embedding)

        assert aliased_sql == (
            "SELECT orm_docs_1.embedding FROM orm_docs AS orm_docs_1 "
            "WHERE orm_docs_1.embedding IS NOT NULL"
        )

    def test_zero_vector_is_rejected_for_cosine_only(self) -> None:
        zero = [0.0, 0.0, 0.0]
        with pytest.raises(InvalidVectorQueryError, match="zero vector"):
            cosine_distance(docs.c.embedding, zero)
        with pytest.raises(InvalidVectorQueryError, match="zero vector"):
            approx_cosine_distance(docs.c.embedding, zero, num_leaves_to_search=1)
        euclidean_distance(docs.c.embedding, zero)
        dot_product(docs.c.embedding, zero)
        approx_euclidean_distance(docs.c.embedding, zero, num_leaves_to_search=1)

    @pytest.mark.parametrize(
        "other",
        [docs.c.wide, bindparam("q", type_=Vector(3, "FLOAT64")), bindparam("q", type_=Vector(2))],
    )
    def test_two_vectors_must_match(self, other) -> None:
        with pytest.raises(InvalidVectorQueryError, match="both must match"):
            cosine_distance(docs.c.embedding, other)

    def test_dimension_mismatch_is_rejected_when_the_function_is_built(self) -> None:
        with pytest.raises(InvalidVectorQueryError, match="3 dimensions with a value of 2"):
            approx_cosine_distance(docs.c.embedding, [1.0, 0.0], num_leaves_to_search=1)

    def test_str_renders_for_debugging(self) -> None:
        text = str(approx_cosine_distance(docs.c.embedding, QUERY, num_leaves_to_search=2))

        assert text == (
            """APPROX_COSINE_DISTANCE(docs.embedding, :param_1, """
            """options => JSON '{"num_leaves_to_search": 2}')"""
        )

    def test_other_dialects_cannot_compile_them(self) -> None:
        with pytest.raises(exc.CompileError, match="COSINE_DISTANCE is a Spanner function"):
            select(cosine_distance(docs.c.embedding, QUERY)).compile(dialect=postgresql.dialect())

    def test_vector_columns_support_null_checks_without_warnings(self) -> None:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            condition = docs.c.embedding.is_not(None) & docs.c.wide.is_(None)

        assert sql(select(docs.c.id).where(condition)) == (
            "SELECT docs.id FROM docs WHERE docs.embedding IS NOT NULL AND docs.wide IS NULL"
        )

    def test_literal_binds_render_typed_arrays(self) -> None:
        statement = select(docs.c.id).order_by(cosine_distance(docs.c.wide, [1, 2])).limit(1)

        assert sql(statement, compile_kwargs={"literal_binds": True}) == (
            "SELECT docs.id FROM docs ORDER BY "
            "COSINE_DISTANCE(docs.wide, ARRAY<FLOAT64>[1.0, 2.0]) LIMIT 1"
        )


def vector_index(*expressions, **options) -> Index:
    table = options.pop("table", docs)
    index = Index(options.pop("name", "docs_by_embedding"), *expressions, **options)
    index._set_parent(table)
    return index


class TestVectorIndexDDL:
    def test_all_options_and_storing(self) -> None:
        index = vector_index(
            "required",
            spanner_vector=True,
            spanner_distance_type="EUCLIDEAN",
            spanner_tree_depth=3,
            spanner_num_leaves=1000,
            spanner_num_branches=100,
            spanner_storing=["title", docs.c.rank],
        )

        assert ddl(CreateIndex(index)) == (
            "CREATE VECTOR INDEX docs_by_embedding ON docs (required) STORING (title, rank) "
            "OPTIONS (distance_type = 'EUCLIDEAN', tree_depth = 3, num_leaves = 1000, "
            "num_branches = 100)"
        )
        assert ddl(DropIndex(index)) == "DROP INDEX docs_by_embedding"

    def test_nullable_column_is_filtered_and_distance_type_is_upper_cased(self) -> None:
        index = vector_index(
            docs.c.embedding,
            spanner_vector=True,
            spanner_distance_type="cosine",
            spanner_tree_depth=2,
            spanner_num_leaves=20,
        )

        assert ddl(CreateIndex(index, if_not_exists=True)) == (
            "CREATE VECTOR INDEX IF NOT EXISTS docs_by_embedding ON docs (embedding) "
            "WHERE embedding IS NOT NULL "
            "OPTIONS (distance_type = 'COSINE', tree_depth = 2, num_leaves = 20)"
        )

    @pytest.mark.parametrize("column", ["wide", "decorated", "variant"])
    def test_float64_decorated_and_variant_vectors(self, column) -> None:
        index = vector_index(column, spanner_vector=True, spanner_distance_type="DOT_PRODUCT")

        assert ddl(CreateIndex(index)) == (
            f"CREATE VECTOR INDEX docs_by_embedding ON docs ({column}) "
            f"WHERE {column} IS NOT NULL OPTIONS (distance_type = 'DOT_PRODUCT')"
        )

    def test_reserved_identifiers_are_quoted(self) -> None:
        index = vector_index(
            "select",
            table=reserved,
            name="where",
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_storing=["group"],
        )

        assert ddl(CreateIndex(index)) == (
            "CREATE VECTOR INDEX `where` ON `order` (`select`) STORING (`group`) "
            "OPTIONS (distance_type = 'COSINE')"
        )

    def test_metadata_declaration(self) -> None:
        local = MetaData()
        table = Table(
            "items",
            local,
            Column("id", BigInteger, primary_key=True),
            Column("embedding", Vector(4), nullable=False),
            Index(
                "items_by_embedding",
                "embedding",
                spanner_vector=True,
                spanner_distance_type="COSINE",
            ),
        )

        (index,) = table.indexes
        assert ddl(CreateIndex(index)) == (
            "CREATE VECTOR INDEX items_by_embedding ON items (embedding) "
            "OPTIONS (distance_type = 'COSINE')"
        )

    @pytest.mark.parametrize(
        ("expressions", "options", "message"),
        [
            (("required",), {"unique": True}, "cannot be UNIQUE"),
            (("required",), {"spanner_null_filtered": True}, "cannot be NULL_FILTERED"),
            (("required",), {"spanner_interleave_in": "parents"}, "cannot be interleaved"),
            (("required", "embedding"), {}, "key column 'embedding' cannot be"),
            (("required", "tags"), {}, "key column 'tags' cannot be"),
            (("required", "meta"), {}, "key column 'meta' cannot be"),
            ((docs.c.required, docs.c.title.desc()), {}, "plain columns"),
            ((docs.c.title.desc(),), {}, "plain columns"),
            (("plain",), {}, "must be a Vector"),
            (("title",), {}, "must be a Vector"),
            (("title", "required"), {}, "first column 'title' must be a Vector"),
            (("required",), {"spanner_distance_type": None}, "spanner_distance_type is required"),
            (("required",), {"spanner_distance_type": "MANHATTAN"}, "must be one of"),
            (("required",), {"spanner_distance_type": 1}, "must be one of"),
            (("required",), {"spanner_tree_depth": 4}, "spanner_tree_depth must be 2 or 3"),
            (("required",), {"spanner_tree_depth": True}, "spanner_tree_depth must be 2 or 3"),
            (("required",), {"spanner_tree_depth": "2"}, "spanner_tree_depth must be 2 or 3"),
            (("required",), {"spanner_tree_depth": 2.0}, "spanner_tree_depth must be 2 or 3"),
            (("required",), {"spanner_num_leaves": 0}, "spanner_num_leaves must be a positive"),
            (("required",), {"spanner_num_leaves": -3}, "spanner_num_leaves must be a positive"),
            (("required",), {"spanner_num_leaves": True}, "spanner_num_leaves must be a positive"),
            (("required",), {"spanner_num_leaves": "5"}, "spanner_num_leaves must be a positive"),
            (
                ("required",),
                {"spanner_tree_depth": 3, "spanner_num_branches": 0},
                "spanner_num_branches must be a positive",
            ),
            (("required",), {"spanner_num_branches": 10}, "needs spanner_tree_depth=3"),
            (
                ("required",),
                {"spanner_tree_depth": 2, "spanner_num_branches": 10},
                "needs spanner_tree_depth=3",
            ),
            (
                ("required",),
                {"spanner_tree_depth": 3, "spanner_num_leaves": 10, "spanner_num_branches": 10},
                r"spanner_num_branches \(10\) must be fewer than spanner_num_leaves \(10\)",
            ),
            (
                ("required",),
                {"spanner_tree_depth": 3, "spanner_num_leaves": 10, "spanner_num_branches": 20},
                "must be fewer than spanner_num_leaves",
            ),
            (("required",), {"spanner_num_leaves": 2**63}, "at most 9223372036854775807"),
            (
                ("required",),
                {"spanner_tree_depth": 3, "spanner_num_branches": 2**63},
                "spanner_num_branches must be a positive int of at most",
            ),
            (("required",), {"spanner_disable_search": "true"}, "must be a bool"),
            (("required",), {"spanner_disable_search": 1}, "must be a bool"),
            (("required",), {"spanner_null_filtered_columns": "title"}, "must be a list"),
            (
                ("required",),
                {"spanner_null_filtered_columns": ["title"]},
                "names 'title', which is neither an indexed nor a STORING column",
            ),
            (
                ("required", "title"),
                {"spanner_null_filtered_columns": ["rank"], "spanner_storing": ["meta"]},
                "names 'rank'",
            ),
        ],
    )
    def test_invalid_vector_indexes(self, expressions, options, message) -> None:
        options = {"spanner_vector": True, "spanner_distance_type": "COSINE", **options}
        index = vector_index(*expressions, **options)

        with pytest.raises(exc.CompileError, match=message):
            ddl(CreateIndex(index))

    def test_extra_key_columns_follow_the_embedding(self) -> None:
        index = vector_index(
            "required",
            "title",
            docs.c.rank,
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_storing=["meta"],
        )

        assert ddl(CreateIndex(index)) == (
            "CREATE VECTOR INDEX docs_by_embedding ON docs (required, title, rank) "
            "STORING (meta) OPTIONS (distance_type = 'COSINE')"
        )

    def test_null_filtered_columns_follow_the_embedding_predicate(self) -> None:
        index = vector_index(
            "embedding",
            "title",
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_storing=["rank"],
            spanner_null_filtered_columns=["title", docs.c.rank, "embedding"],
        )

        assert ddl(CreateIndex(index)) == (
            "CREATE VECTOR INDEX docs_by_embedding ON docs (embedding, title) STORING (rank) "
            "WHERE embedding IS NOT NULL AND title IS NOT NULL AND rank IS NOT NULL "
            "OPTIONS (distance_type = 'COSINE')"
        )

    def test_null_filtered_columns_on_a_required_embedding(self) -> None:
        index = vector_index(
            "select",
            table=reserved,
            name="where",
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_storing=["group"],
            spanner_null_filtered_columns=("group",),
        )

        assert ddl(CreateIndex(index)) == (
            "CREATE VECTOR INDEX `where` ON `order` (`select`) STORING (`group`) "
            "WHERE `group` IS NOT NULL OPTIONS (distance_type = 'COSINE')"
        )

    @pytest.mark.parametrize(("value", "rendered"), [(True, "true"), (False, "false")])
    def test_disable_search(self, value, rendered) -> None:
        index = vector_index(
            "required",
            spanner_vector=True,
            spanner_distance_type="DOT_PRODUCT",
            spanner_tree_depth=3,
            spanner_num_leaves=10,
            spanner_num_branches=9,
            spanner_disable_search=value,
        )

        assert ddl(CreateIndex(index)) == (
            "CREATE VECTOR INDEX docs_by_embedding ON docs (required) "
            "OPTIONS (distance_type = 'DOT_PRODUCT', tree_depth = 3, num_leaves = 10, "
            f"num_branches = 9, disable_search = {rendered})"
        )

    def test_num_branches_without_num_leaves(self) -> None:
        index = vector_index(
            "required",
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_tree_depth=3,
            spanner_num_branches=50,
        )

        assert ddl(CreateIndex(index)).endswith("tree_depth = 3, num_branches = 50)")

    @pytest.mark.parametrize(
        ("options", "names"),
        [
            ({"spanner_disable_search": False}, "spanner_disable_search"),
            ({"spanner_null_filtered_columns": ["title"]}, "spanner_null_filtered_columns"),
        ],
    )
    def test_new_vector_options_need_spanner_vector(self, options, names) -> None:
        index = vector_index("title", **options)

        with pytest.raises(exc.CompileError, match=f"{names} apply to vector"):
            ddl(CreateIndex(index))

    def test_vector_options_need_spanner_vector(self) -> None:
        index = vector_index("title", spanner_distance_type="COSINE", spanner_num_leaves=3)

        with pytest.raises(
            exc.CompileError, match="spanner_distance_type, spanner_num_leaves apply to vector"
        ):
            ddl(CreateIndex(index))


@pytest.mark.parametrize(("postgresql", "expected"), [(False, "FLOAT64"), (True, "FLOAT32")])
def test_real_binds_as_its_column_type(postgresql: bool, expected: str) -> None:
    assert spanner_param_type(REAL(), postgresql).code.name == expected


def test_an_untyped_first_column_is_left_for_spanner_to_check() -> None:
    """``op.create_index`` of a migration names its columns without types."""
    from sqlalchemy import Column, Index, MetaData, Table
    from sqlalchemy.types import NullType

    table = Table("docs", MetaData(), Column("embedding", NullType()))
    index = Index("docs_ix", table.c.embedding, spanner_vector=True, spanner_distance_type="COSINE")
    assert ddl(CreateIndex(index)).startswith("CREATE VECTOR INDEX docs_ix ON docs (embedding)")
