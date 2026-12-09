import base64
import datetime as dt
import decimal
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core import exceptions as gexc
from google.auth import exceptions as auth_exc
from google.cloud.spanner_v1 import JsonObject, RequestOptions, TypeCode, param_types
from google.cloud.spanner_v1._helpers import _make_value_pb
from google.protobuf.struct_pb2 import ListValue
from google.rpc.status_pb2 import Status

from aiospanner import (
    ConfigurationError,
    DatabaseConfig,
    DatabasePath,
    DataError,
    IntegrityError,
    Mutation,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    ReadOptions,
    TransactionAbortedError,
    TransactionOptions,
)
from aiospanner.backends import _common
from aiospanner.errors import _backoff_delay, retry_delay_for, translate_error
from aiospanner.limits import (
    MAX_COMMIT_BYTES,
    MAX_MUTATIONS_PER_COMMIT,
    BatchLimits,
    estimate_size,
    plan_batches,
)
from aiospanner.params import (
    infer_param_type,
    prepare_params,
    row_normalizer,
    to_spanner_value,
    value_normalizer,
)


class TestDatabasePath:
    def test_parse_round_trip(self) -> None:
        path = DatabasePath.parse("/projects/p/instances/i/databases/d")
        assert path == DatabasePath("p", "i", "d")
        assert str(path) == "projects/p/instances/i/databases/d"

    @pytest.mark.parametrize(
        "value", ["", "projects/p/instances/i", "projects/p/databases/d", "p/i/d"]
    )
    def test_parse_rejects_invalid(self, value: str) -> None:
        with pytest.raises(ConfigurationError, match="invalid Spanner database path"):
            DatabasePath.parse(value)

    def test_config_rejects_unknown_backend(self) -> None:
        with pytest.raises(ConfigurationError, match="unknown backend"):
            DatabaseConfig.from_path("projects/p/instances/i/databases/d", backend="sync")

    def test_config_dialect_defaults_to_googlesql(self) -> None:
        assert DatabaseConfig(DatabasePath("p", "i", "d")).dialect == "googlesql"
        config = DatabaseConfig.from_path(
            "projects/p/instances/i/databases/d", dialect="postgresql"
        )
        assert config.dialect == "postgresql"

    def test_config_rejects_unknown_dialect(self) -> None:
        with pytest.raises(ConfigurationError, match="unknown dialect"):
            DatabaseConfig.from_path("projects/p/instances/i/databases/d", dialect="mysql")

    def test_config_rejects_bad_workers(self) -> None:
        with pytest.raises(ConfigurationError, match="max_workers"):
            DatabaseConfig(DatabasePath("p", "i", "d"), max_workers=0)

    def test_config_repr_leaves_out_credentials_and_client_options(self) -> None:
        config = DatabaseConfig(
            DatabasePath("p", "i", "d"),
            credentials="secret-credentials",
            client_options={"client_options": {"api_key": "secret-key"}},
        )
        text = repr(config)
        assert "secret" not in text
        assert "credentials=" not in text
        assert "client_options=" not in text
        assert "database='d'" in text

    def test_config_reads_emulator_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPANNER_EMULATOR_HOST", "localhost:1234")
        config = DatabaseConfig.from_path("projects/p/instances/i/databases/d", backend="threaded")
        assert config.emulator_host == "localhost:1234"
        assert config.backend == "threaded"

    def test_config_empty_emulator_env_counts_as_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SPANNER_EMULATOR_HOST", "")
        config = DatabaseConfig.from_path("projects/p/instances/i/databases/d")
        assert config.emulator_host is None


class TestParams:
    @pytest.mark.parametrize(
        ("value", "code"),
        [
            (True, TypeCode.BOOL),
            (1, TypeCode.INT64),
            (1.5, TypeCode.FLOAT64),
            ("x", TypeCode.STRING),
            (b"x", TypeCode.BYTES),
            (bytearray(b"x"), TypeCode.BYTES),
            (memoryview(b"x"), TypeCode.BYTES),
            (decimal.Decimal("1.5"), TypeCode.NUMERIC),
            (dt.datetime(2026, 1, 1, tzinfo=dt.UTC), TypeCode.TIMESTAMP),
            (dt.date(2026, 1, 1), TypeCode.DATE),
            (uuid.uuid4(), TypeCode.UUID),
            ({"a": 1}, TypeCode.JSON),
        ],
    )
    def test_infer_scalar_types(self, value: object, code: TypeCode) -> None:
        inferred = infer_param_type(value)
        assert inferred is not None
        assert inferred.code == code

    def test_infer_arrays(self) -> None:
        inferred = infer_param_type([None, 1, 2])
        assert inferred is not None
        assert inferred.code == TypeCode.ARRAY
        assert inferred.array_element_type.code == TypeCode.INT64
        assert infer_param_type([]) is None
        assert infer_param_type([None]) is None
        assert infer_param_type(None) is None

    def test_numpy_float32_array_is_float32(self) -> None:
        np = pytest.importorskip("numpy")
        inferred = infer_param_type(np.array([1.0, 2.0], dtype=np.float32))
        assert inferred is not None
        assert inferred.array_element_type.code == TypeCode.FLOAT32
        assert to_spanner_value(np.array([1.0, 2.0], dtype=np.float32)) == [1.0, 2.0]
        assert to_spanner_value(np.float32(1.5)) == 1.5

    def test_bytes_are_base64_encoded(self) -> None:
        assert to_spanner_value(b"\x00\xff") == base64.b64encode(b"\x00\xff")

    def test_json_values_become_json_objects(self) -> None:
        converted = to_spanner_value({"a": [1, 2]})
        assert isinstance(converted, JsonObject)
        assert to_spanner_value([1, 2], param_types.JSON).serialize() == "[1,2]"
        assert to_spanner_value('{"a": 1}', param_types.JSON) == '{"a": 1}'

    def test_json_object_holding_an_array_is_kept(self) -> None:
        value = JsonObject([1, 2, "x"])
        assert to_spanner_value(value).serialize() == '[1,2,"x"]'
        assert to_spanner_value(value, param_types.JSON).serialize() == '[1,2,"x"]'

    def test_naive_datetimes_become_utc(self) -> None:
        converted = to_spanner_value(dt.datetime(2026, 1, 1, 12))
        assert converted.tzinfo is dt.UTC

    def test_prepare_params_prefers_declared_types(self) -> None:
        values, types = prepare_params({"a": None, "b": 1}, {"a": param_types.STRING})
        assert values == {"a": None, "b": 1}
        assert types is not None
        assert types["a"].code == TypeCode.STRING
        assert types["b"].code == TypeCode.INT64
        assert prepare_params(None) == (None, None)

    @pytest.mark.parametrize("declared", [param_types.FLOAT64, param_types.FLOAT32])
    def test_int_under_a_float_type_becomes_a_float(self, declared) -> None:
        converted = to_spanner_value(3, declared)
        assert converted == 3.0
        assert type(converted) is float

    @pytest.mark.parametrize("element", [param_types.FLOAT64, param_types.FLOAT32])
    def test_ints_in_a_float_array_become_floats(self, element) -> None:
        converted = to_spanner_value((1, 2.5, None), param_types.Array(element))
        assert converted == [1.0, 2.5, None]
        assert [type(item) for item in converted] == [float, float, type(None)]

    def test_numpy_ints_under_float_types_become_floats(self) -> None:
        np = pytest.importorskip("numpy")
        scalar = to_spanner_value(np.int64(4), param_types.FLOAT64)
        assert scalar == 4.0
        assert type(scalar) is float
        array = to_spanner_value(np.array([1, 2]), param_types.Array(param_types.FLOAT32))
        assert [type(item) for item in array] == [float, float]

    def test_float_under_numeric_becomes_its_shortest_decimal(self) -> None:
        assert to_spanner_value(0.1, param_types.NUMERIC) == decimal.Decimal("0.1")
        assert to_spanner_value(-2.5, param_types.NUMERIC) == decimal.Decimal("-2.5")

    def test_float_under_numeric_rounds_half_away_from_zero_to_nine_places(self) -> None:
        assert to_spanner_value(1 / 3, param_types.NUMERIC) == decimal.Decimal("0.333333333")
        assert to_spanner_value(-2.0000000005, param_types.NUMERIC) == decimal.Decimal(
            "-2.000000001"
        )

    def test_float_under_numeric_rounds_from_its_shortest_representation(self) -> None:
        # CAST(1.5e-9 AS NUMERIC) rounds the binary value, just below 1.5e-9, down.
        assert to_spanner_value(1.5e-9, param_types.NUMERIC) == decimal.Decimal("0.000000002")
        assert to_spanner_value(1e28, param_types.NUMERIC) == decimal.Decimal("1E+28")

    @pytest.mark.parametrize("trap_inexact", [False, True])
    def test_numeric_rounding_ignores_the_callers_decimal_context(self, trap_inexact) -> None:
        with decimal.localcontext() as context:
            context.prec = 10
            context.traps[decimal.Inexact] = trap_inexact
            converted = to_spanner_value(12345.6789012345, param_types.NUMERIC)
        assert converted == decimal.Decimal("12345.678901235")

    @pytest.mark.parametrize("value", [float("nan"), float("inf")])
    def test_non_finite_float_under_numeric_is_left_for_spanner_to_reject(self, value) -> None:
        converted = to_spanner_value(value, param_types.NUMERIC)
        assert type(converted) is float

    def test_floats_in_a_numeric_array_become_decimals(self) -> None:
        converted = to_spanner_value(
            [0.25, decimal.Decimal("1.5"), 3, None], param_types.Array(param_types.NUMERIC)
        )
        assert converted == [decimal.Decimal("0.25"), decimal.Decimal("1.5"), 3, None]
        assert type(converted[0]) is decimal.Decimal

    @pytest.mark.parametrize(
        ("value", "declared", "expected_type"),
        [
            (True, param_types.FLOAT64, bool),  # bool is an int subclass, not a number here
            (3, param_types.INT64, int),
            (3, param_types.NUMERIC, int),  # the client sends ints as strings: NUMERIC parses them
            (3, None, int),
            (2.5, param_types.FLOAT64, float),
            (2.5, None, float),
        ],
    )
    def test_other_numbers_are_unchanged(self, value, declared, expected_type) -> None:
        converted = to_spanner_value(value, declared)
        assert converted == value
        assert type(converted) is expected_type

    def test_plain_float_array_is_copied_without_conversion(self) -> None:
        embedding = [0.5, 1.5]
        converted = to_spanner_value(embedding, param_types.Array(param_types.FLOAT32))
        assert converted == embedding
        assert converted is not embedding

    def test_normalize_bytes_json_and_arrays(self) -> None:
        assert value_normalizer(param_types.BYTES)(base64.b64encode(b"hi")) == b"hi"
        assert value_normalizer(param_types.JSON)(JsonObject({"a": 1})) == {"a": 1}
        array_of_bytes = value_normalizer(param_types.Array(param_types.BYTES))
        assert array_of_bytes([base64.b64encode(b"a"), None]) == [b"a", None]
        array_of_floats = value_normalizer(param_types.Array(param_types.FLOAT32))
        assert array_of_floats((1.0, 2.0)) == [1.0, 2.0]

    def test_normalize_struct_fields(self) -> None:
        field = param_types.StructField
        inner = param_types.Struct([field("j", param_types.JSON)])
        struct = param_types.Struct(
            [
                field("b", param_types.BYTES),
                field("n", param_types.INT64),
                field("inner", inner),
                field("list", param_types.Array(param_types.BYTES)),
            ]
        )
        normalize = value_normalizer(struct)
        row = [base64.b64encode(b"x"), 1, [JsonObject({"k": 1})], [base64.b64encode(b"y")]]
        assert normalize(row) == [b"x", 1, [{"k": 1}], [b"y"]]
        assert normalize([None, None, None, None]) == [None, None, None, None]
        assert normalize(None) is None
        plain = param_types.Struct([field("n", param_types.INT64), field("s", param_types.STRING)])
        assert value_normalizer(plain) is None

    @pytest.mark.parametrize(
        "spanner_type",
        [param_types.BYTES, param_types.JSON, param_types.Array(param_types.JSON)],
    )
    def test_normalizers_keep_null(self, spanner_type) -> None:
        assert value_normalizer(spanner_type)(None) is None

    @pytest.mark.parametrize(
        "spanner_type",
        [None, param_types.INT64, param_types.STRING, param_types.TIMESTAMP, param_types.UUID],
    )
    def test_plain_types_need_no_normalizer(self, spanner_type) -> None:
        assert value_normalizer(spanner_type) is None

    def test_array_of_plain_values_is_not_copied_when_already_a_list(self) -> None:
        values = [1.0, 2.0]
        assert value_normalizer(param_types.Array(param_types.FLOAT64))(values) is values

    def test_rows_without_converted_columns_use_tuple_directly(self) -> None:
        # The fast path matters: reading a Spanner type costs more than the conversion.
        assert row_normalizer([param_types.INT64, param_types.STRING, None]) is tuple
        assert row_normalizer([]) is tuple

    def test_row_normalizer_converts_only_the_columns_that_need_it(self) -> None:
        normalize = row_normalizer([param_types.INT64, param_types.BYTES, param_types.JSON])
        row = [7, base64.b64encode(b"hi"), JsonObject([1, 2])]
        assert normalize(row) == (7, b"hi", [1, 2])
        assert normalize([None, None, None]) == (None, None, None)

    def test_array_of_plain_values_is_copied_without_converting_elements(self) -> None:
        vector = [0.5] * 768
        sent = to_spanner_value(vector, param_types.Array(param_types.FLOAT32))
        assert sent == vector
        assert sent is not vector
        assert to_spanner_value((1, None, 3)) == [1, None, 3]
        assert to_spanner_value(["a", uuid.UUID(int=1), decimal.Decimal("1.5")]) == [
            "a",
            uuid.UUID(int=1),
            decimal.Decimal("1.5"),
        ]

    def test_array_elements_that_need_conversion_are_still_converted(self) -> None:
        naive = dt.datetime(2026, 1, 1, 12)
        assert to_spanner_value([naive]) == [naive.replace(tzinfo=dt.UTC)]
        assert to_spanner_value([b"a", None]) == [base64.b64encode(b"a"), None]
        json_array = to_spanner_value([1, "x"], param_types.Array(param_types.JSON))
        assert isinstance(json_array[0], JsonObject)

    def test_array_of_numpy_scalars_is_converted_element_by_element(self) -> None:
        np = pytest.importorskip("numpy")
        # The client cannot send numpy scalars. Only exact built-in types take
        # the fast path, so a list of them keeps the per-element conversion.
        sent = to_spanner_value([np.float32(1.5), np.int64(2)])
        assert [type(item) for item in sent] == [float, int]
        typed = to_spanner_value([np.float32(1.5)], param_types.Array(param_types.FLOAT32))
        assert [type(item) for item in typed] == [float]


class TestPostgresqlParams:
    def test_googlesql_inference_is_unchanged(self) -> None:
        assert infer_param_type(decimal.Decimal("1.5")) == param_types.NUMERIC
        assert infer_param_type({"a": 1}) == param_types.JSON

    def test_postgresql_annotates_numeric_and_json(self) -> None:
        assert infer_param_type(decimal.Decimal("1.5"), "postgresql") == param_types.PG_NUMERIC
        assert infer_param_type({"a": 1}, "postgresql") == param_types.PG_JSONB
        assert infer_param_type(1, "postgresql") == param_types.INT64
        assert infer_param_type("x", "postgresql") == param_types.STRING

    def test_postgresql_annotates_array_elements(self) -> None:
        assert infer_param_type([decimal.Decimal(1)], "postgresql") == param_types.Array(
            param_types.PG_NUMERIC
        )

    def test_prepare_params_uses_the_dialect_for_inferred_types(self) -> None:
        values, types = prepare_params({"p1": {"a": 1}, "p2": 3}, None, "postgresql")
        assert types == {"p1": param_types.PG_JSONB, "p2": param_types.INT64}
        assert isinstance(values["p1"], JsonObject)

    def test_declared_types_win_over_the_dialect(self) -> None:
        _, types = prepare_params({"p1": {"a": 1}}, {"p1": param_types.JSON}, "postgresql")
        assert types == {"p1": param_types.JSON}

    def test_pg_numeric_floats_are_not_rounded(self) -> None:
        assert to_spanner_value(0.1234567891, param_types.NUMERIC) == decimal.Decimal("0.123456789")
        exact = to_spanner_value(0.1234567891, param_types.PG_NUMERIC)
        assert exact == decimal.Decimal("0.1234567891")

    def test_pg_numeric_array_elements_are_not_rounded(self) -> None:
        sent = to_spanner_value([0.1234567891], param_types.Array(param_types.PG_NUMERIC))
        assert sent == [decimal.Decimal("0.1234567891")]


class TestLimits:
    def test_splits_by_mutation_count(self) -> None:
        rows = [(i, "x") for i in range(10)]
        limits = BatchLimits(max_mutations=6)
        batches = list(plan_batches(rows, 2, limits))
        assert [len(b) for b in batches] == [3, 3, 3, 1]

    def test_index_mutations_count_per_row(self) -> None:
        rows = [(i,) for i in range(6)]
        limits = BatchLimits(max_mutations=4, index_mutations_per_row=1)
        assert [len(b) for b in plan_batches(rows, 1, limits)] == [2, 2, 2]

    def test_splits_by_size_and_rows(self) -> None:
        rows = [("a" * 100,) for _ in range(5)]
        assert [len(b) for b in plan_batches(rows, 1, BatchLimits(max_bytes=250))] == [2, 2, 1]
        assert [len(b) for b in plan_batches(rows, 1, BatchLimits(max_rows=4))] == [4, 1]

    def test_rejects_rows_that_never_fit(self) -> None:
        with pytest.raises(ValueError, match="mutations"):
            list(plan_batches([(1, 2, 3)], 3, BatchLimits(max_mutations=2)))
        with pytest.raises(ValueError, match="bytes"):
            list(plan_batches([("x" * 50,)], 1, BatchLimits(max_bytes=10)))

    def test_limit_validation(self) -> None:
        with pytest.raises(ValueError, match="cannot exceed"):
            BatchLimits(max_mutations=MAX_MUTATIONS_PER_COMMIT + 1)
        with pytest.raises(ValueError, match="max_bytes cannot exceed"):
            BatchLimits(max_bytes=MAX_COMMIT_BYTES + 1)
        assert BatchLimits(max_bytes=MAX_COMMIT_BYTES).max_bytes == MAX_COMMIT_BYTES
        with pytest.raises(ValueError, match="positive"):
            BatchLimits(max_rows=0)
        with pytest.raises(ValueError, match="negative"):
            BatchLimits(index_mutations_per_row=-1)

    def test_estimate_size(self) -> None:
        assert estimate_size(None) == 4
        assert estimate_size(1.0) == 11
        assert estimate_size("ñ") == 6
        assert estimate_size(12345) == 9  # INT64 travels as text
        assert estimate_size([1.0] * 768) == 11 * 768 + 6

    @pytest.mark.parametrize(
        "value",
        [
            None,
            True,
            1.5,
            0,
            -(2**63),
            "ñandú",
            "x" * 300,
            b"abc",
            b"x" * 1000,
            dt.date(2026, 1, 2),
            dt.datetime(2026, 1, 2, 3, 4, 5, 123456, tzinfo=dt.UTC),
            dt.datetime(2026, 1, 2),
            decimal.Decimal("-123.456789"),
            uuid.UUID(int=7),
            {"a": [1, 2, "ñ"]},
            float("inf"),
            float("-inf"),
            float("nan"),
            [1.0] * 768,
            [1.0, float("-inf"), float("nan")],
            [1, 2, 3],
            ["a", None, "bc"],
            [],
        ],
        ids=repr,
    )
    def test_estimate_size_covers_the_encoded_value(self, value: Any) -> None:
        encoded = ListValue(values=[_make_value_pb(to_spanner_value(value))]).ByteSize()
        assert encoded <= estimate_size(value) <= encoded + 4

    @pytest.mark.parametrize(
        "value", [JsonObject([1, 2, "x" * 100]), JsonObject({"k": "v"}), JsonObject(None)], ids=repr
    )
    def test_estimate_size_of_a_json_object(self, value: JsonObject) -> None:
        encoded = ListValue(values=[_make_value_pb(value)]).ByteSize()
        assert encoded <= estimate_size(value) <= encoded + 4

    def test_estimate_size_of_a_numpy_embedding(self) -> None:
        np = pytest.importorskip("numpy")
        for array in (np.ones(768, dtype=np.float32), np.array([1.0, np.inf])):
            encoded = ListValue(values=[_make_value_pb(to_spanner_value(array))]).ByteSize()
            assert encoded <= estimate_size(array) <= encoded + 4


class TestErrors:
    @pytest.mark.parametrize(
        ("exc", "expected"),
        [
            (gexc.Aborted("x"), TransactionAbortedError),
            (gexc.AlreadyExists("x"), IntegrityError),
            (gexc.FailedPrecondition("Foreign key constraint violated"), IntegrityError),
            (gexc.FailedPrecondition("something else"), ProgrammingError),
            # A schema change that names an existing object is a mistake in the DDL, not data.
            (gexc.FailedPrecondition("Duplicate name in schema: singers."), ProgrammingError),
            (gexc.FailedPrecondition("Duplicate index name in schema: ix"), ProgrammingError),
            (
                gexc.FailedPrecondition("Unique index violation on index ix at key [1]"),
                IntegrityError,
            ),
            (gexc.InvalidArgument("x"), ProgrammingError),
            (gexc.NotFound("x"), ProgrammingError),
            (gexc.OutOfRange("x"), DataError),
            (gexc.OutOfRange("Check constraint `t`.`ck` is violated"), IntegrityError),
            (
                gexc.FailedPrecondition("Cannot specify a null value for column: t.c"),
                IntegrityError,
            ),
            (
                gexc.FailedPrecondition("does not specify a non-null value for NOT NULL column"),
                IntegrityError,
            ),
            (gexc.FailedPrecondition("name must not be NULL in table pets."), IntegrityError),
            (gexc.FailedPrecondition("New value exceeds the maximum size limit"), DataError),
            (gexc.MethodNotImplemented("x"), NotSupportedError),
            (gexc.ServiceUnavailable("x"), OperationalError),
            (gexc.DeadlineExceeded("x"), OperationalError),
            (gexc.PermissionDenied("x"), ProgrammingError),
            (gexc.Unauthenticated("x"), OperationalError),
            (auth_exc.DefaultCredentialsError("x"), OperationalError),
            (auth_exc.RefreshError("x"), OperationalError),
            (auth_exc.TransportError("x"), OperationalError),
            # Also a ValueError or a TypeError: must not fall into the ProgrammingError branch.
            (auth_exc.MalformedError("x"), OperationalError),
            (auth_exc.InvalidType("x"), OperationalError),
        ],
    )
    def test_translate(self, exc: Exception, expected: type) -> None:
        assert isinstance(translate_error(exc), expected)

    @pytest.mark.parametrize(
        ("exc", "hint"),
        [
            (
                auth_exc.DefaultCredentialsError("boom"),
                "set up Application Default Credentials or pass credentials in the configuration",
            ),
            (
                auth_exc.InvalidType("boom"),
                "set up Application Default Credentials or pass credentials in the configuration",
            ),
            (
                auth_exc.RefreshError("boom"),
                "the credentials could not be refreshed; they may be expired or revoked",
            ),
            (
                auth_exc.ReauthFailError("boom"),
                "the credentials could not be refreshed; they may be expired or revoked",
            ),
            (auth_exc.TransportError("boom"), "could not reach the credentials endpoint"),
            (auth_exc.TimeoutError("boom"), "could not reach the credentials endpoint"),
            (auth_exc.MutualTLSChannelError("boom"), None),
        ],
    )
    def test_translate_auth_error_keeps_message_and_adds_a_hint_per_class(
        self, exc: Exception, hint: str | None
    ) -> None:
        translated = translate_error(exc)
        assert isinstance(translated, OperationalError)
        assert "boom" in str(translated)
        assert str(translated) == (f"{exc} ({hint})" if hint else str(exc))

    def test_refresh_error_caused_by_transport_error_gets_the_endpoint_hint(self) -> None:
        try:
            try:
                raise auth_exc.TransportError("metadata server unreachable")
            except auth_exc.TransportError as cause:
                raise auth_exc.RefreshError("refresh failed") from cause
        except auth_exc.RefreshError as exc:
            translated = translate_error(exc)
        assert isinstance(translated, OperationalError)
        assert str(translated) == "refresh failed (could not reach the credentials endpoint)"

    def test_retry_delay_from_details(self) -> None:
        detail = SimpleNamespace(retry_delay=SimpleNamespace(seconds=1, nanos=500_000_000))
        exc = gexc.Aborted("x", details=[detail])
        assert retry_delay_for(exc) == 1.5
        translated = translate_error(exc)
        assert isinstance(translated, TransactionAbortedError)
        assert translated.retry_delay == 1.5

    def test_retry_delay_from_trailing_metadata(self) -> None:
        from google.protobuf.duration_pb2 import Duration
        from google.rpc.error_details_pb2 import RetryInfo

        payload = RetryInfo(retry_delay=Duration(seconds=2)).SerializeToString()
        call = SimpleNamespace(trailing_metadata=lambda: [("google.rpc.retryinfo-bin", payload)])
        exc = gexc.Aborted("x", errors=[call])
        assert retry_delay_for(exc) == 2.0
        assert retry_delay_for(gexc.Aborted("x")) is None

    def test_translate_keeps_an_aiospanner_error_as_it_is(self) -> None:
        error = IntegrityError("already translated")
        assert translate_error(error) is error

    @pytest.mark.parametrize(
        ("exc", "expected"),
        [
            (gexc.InternalServerError("x"), "InternalError"),
            (gexc.Unknown("x"), "DatabaseError"),  # a client error with no closer class
            (
                gexc.RetryError("Deadline of 30.0s exceeded", cause=gexc.ServiceUnavailable("x")),
                "OperationalError",
            ),
            (ValueError("x"), "ProgrammingError"),
            (RuntimeError("x"), "InterfaceError"),
        ],
    )
    def test_translate_fallbacks(self, exc: Exception, expected: str) -> None:
        assert type(translate_error(exc)).__name__ == expected

    @pytest.mark.parametrize(
        ("code", "message", "expected"),
        [
            (9, "Duplicate name in schema: ix.", "ProgrammingError"),  # FAILED_PRECONDITION
            (9, "Unique index violation on index ix", "IntegrityError"),
            (6, "Index ix already exists", "IntegrityError"),  # ALREADY_EXISTS
            (5, "Table t not found", "ProgrammingError"),  # NOT_FOUND
            (3, "Syntax error", "ProgrammingError"),  # INVALID_ARGUMENT
            (2, "unknown", "DatabaseError"),  # UNKNOWN has no closer class
            (99, "not a gRPC code", "DatabaseError"),
        ],
    )
    def test_failed_schema_update_is_translated_by_its_status_code(
        self, code: int, message: str, expected: str
    ) -> None:
        # The failed operation of a schema update has no code of its own: the
        # google.rpc.Status in ``errors`` is the only place that says what failed.
        status = Status(code=code, message=message)
        error = gexc.GoogleAPICallError(message, errors=(status,))
        assert error.code is None
        assert type(translate_error(error)).__name__ == expected

    @pytest.mark.parametrize("value", ["1.0000000001", "NaN", "Infinity", "-Infinity"])
    def test_a_decimal_that_numeric_cannot_hold_is_a_data_error(self, value: str) -> None:
        with pytest.raises(DataError):
            to_spanner_value(decimal.Decimal(value), param_types.NUMERIC)
        with pytest.raises(DataError):
            to_spanner_value([decimal.Decimal(value)], param_types.Array(param_types.NUMERIC))
        with pytest.raises(DataError):  # an inferred type reaches the same check
            to_spanner_value(decimal.Decimal(value))

    def test_trailing_zeros_past_the_numeric_scale_are_dropped(self) -> None:
        assert to_spanner_value(decimal.Decimal("1.5000000000"), param_types.NUMERIC) == (
            decimal.Decimal("1.5")
        )
        assert to_spanner_value(decimal.Decimal("1.123456789"), param_types.NUMERIC) == (
            decimal.Decimal("1.123456789")
        )

    @pytest.mark.parametrize(
        ("value", "text"),
        [
            ("100.0000000000", "100.000000000"),
            ("12345678901234567890123456789.1234567890", "12345678901234567890123456789.123456789"),
            ("0E-12", "0E-9"),
        ],
    )
    def test_dropping_trailing_zeros_keeps_every_digit_and_positional_notation(
        self, value: str, text: str
    ) -> None:
        result = to_spanner_value(decimal.Decimal(value), param_types.NUMERIC)
        assert result == decimal.Decimal(value)
        assert result.as_tuple().exponent == -9
        assert "E+" not in str(result)

    def test_failed_schema_update_without_a_status_stays_a_database_error(self) -> None:
        assert type(translate_error(gexc.GoogleAPICallError("boom"))).__name__ == "DatabaseError"

    def test_retry_delay_ignores_malformed_metadata(self) -> None:
        def broken() -> list:
            return [("only-one-item",)]  # dict() cannot build a mapping from this

        calls = [SimpleNamespace(trailing_metadata=broken), SimpleNamespace(trailing_metadata=None)]
        assert retry_delay_for(gexc.Aborted("x", errors=calls)) is None

    def test_backoff_is_bounded(self) -> None:
        assert all(0 <= _backoff_delay(n, base=0.1, cap=1.0) <= 1.0 for n in range(20))


class TestOptions:
    def test_read_options_allow_one_staleness(self) -> None:
        with pytest.raises(ValueError, match="only one staleness"):
            ReadOptions(
                exact_staleness=dt.timedelta(seconds=1), max_staleness=dt.timedelta(seconds=1)
            )
        options = ReadOptions(max_staleness=dt.timedelta(seconds=5))
        assert options.is_bounded
        assert options.snapshot_kwargs() == {"max_staleness": dt.timedelta(seconds=5)}

    def test_mutation_counts(self) -> None:
        assert Mutation.insert("t", ["a", "b"], [(1, 2), (3, 4)]).mutation_count == 4
        assert Mutation.delete("t", [(1,), (2,)]).mutation_count == 2
        assert Mutation.delete("t", all_keys=True).mutation_count == 1
        with pytest.raises(ValueError, match="keys or all_keys"):
            Mutation.delete("t")


class TestBackendHelpers:
    def test_batch_abort_carries_status_for_the_client_retry_loop(self) -> None:
        from google.protobuf.any_pb2 import Any as AnyPb
        from google.protobuf.duration_pb2 import Duration
        from google.rpc.error_details_pb2 import RetryInfo

        detail = AnyPb()
        detail.Pack(RetryInfo(retry_delay=Duration(seconds=3)))
        status = SimpleNamespace(code=10, message="aborted", details=[detail])
        with pytest.raises(gexc.Aborted) as raised:
            _common.raise_batch_status(status, 1, keep_aborted=True)
        # google-cloud-spanner reads the trailing metadata of errors[0] of an
        # Aborted to find the retry delay; without errors it fails with IndexError.
        assert retry_delay_for(raised.value) == 3.0
        assert dict(raised.value.errors[0].trailing_metadata())

    def test_batch_abort_without_retry_info_has_no_delay(self) -> None:
        with pytest.raises(gexc.Aborted) as raised:
            _common.raise_batch_status(
                SimpleNamespace(code=10, message="aborted"), 0, keep_aborted=True
            )
        assert raised.value.errors[0].trailing_metadata() == ()
        assert retry_delay_for(raised.value) is None

    def test_batch_abort_is_translated_outside_the_client_retry_loop(self) -> None:
        with pytest.raises(TransactionAbortedError, match="statement 1 failed"):
            _common.raise_batch_status(SimpleNamespace(code=10, message="aborted"), 1)

    def test_batch_status_ok_does_not_raise(self) -> None:
        _common.raise_batch_status(SimpleNamespace(code=0, message=""), 3)

    def test_run_in_transaction_kwargs_carry_commit_priority(self) -> None:
        kwargs = _common.run_in_transaction_kwargs(
            TransactionOptions(priority="high", transaction_tag="tag")
        )
        assert kwargs["commit_request_options"].priority == RequestOptions.Priority.PRIORITY_HIGH
        assert kwargs["transaction_tag"] == "tag"
        assert "commit_request_options" not in _common.run_in_transaction_kwargs(
            TransactionOptions(transaction_tag="tag")
        )

    def test_transaction_options_reach_every_client_call(self) -> None:
        options = TransactionOptions(
            priority="low",
            transaction_tag="tag",
            max_commit_delay=dt.timedelta(milliseconds=20),
            exclude_txn_from_change_streams=True,
            isolation_level="repeatable_read",
        )
        for kwargs in (_common.batch_kwargs(options), _common.run_in_transaction_kwargs(options)):
            assert kwargs["max_commit_delay"] == dt.timedelta(milliseconds=20)
            assert kwargs["exclude_txn_from_change_streams"] is True
            assert kwargs["isolation_level"].name == "REPEATABLE_READ"
        # A blind write has no transaction object, so its tag travels in the request.
        assert _common.batch_kwargs(options)["request_options"].transaction_tag == "tag"
        assert _common.batch_kwargs(options)["request_options"].priority.name == "PRIORITY_LOW"
        assert _common.run_in_transaction_kwargs(options)["transaction_tag"] == "tag"
        assert _common.batch_kwargs(None) == {}
        assert _common.batch_kwargs(TransactionOptions()) == {}

    def test_statement_request_options_carry_priority_and_tag(self) -> None:
        options = _common.statement_request_options(TransactionOptions(priority="low"), "tag")
        assert options.priority == RequestOptions.Priority.PRIORITY_LOW
        assert options.request_tag == "tag"
        assert _common.statement_request_options(None) is None
        assert _common.statement_request_options(TransactionOptions()) is None

    def test_close_transport_closes_an_existing_transport(self) -> None:
        closed: list[bool] = []
        transport = SimpleNamespace(close=lambda: closed.append(True))
        database = SimpleNamespace(_spanner_api=SimpleNamespace(transport=transport))
        _common.close_transport(database)
        assert closed == [True]

    def test_close_transport_ignores_a_database_that_never_connected(self) -> None:
        assert _common.close_transport(SimpleNamespace(_spanner_api=None)) is None
