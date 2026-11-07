import base64
import datetime as dt
import decimal
import uuid
from types import SimpleNamespace

import pytest
from google.api_core import exceptions as gexc
from google.cloud.spanner_v1 import JsonObject, TypeCode, param_types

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
)
from aiospanner.errors import backoff_delay, retry_delay_for, translate_error
from aiospanner.limits import MAX_MUTATIONS_PER_COMMIT, BatchLimits, estimate_size, plan_batches
from aiospanner.params import (
    infer_param_type,
    normalize_row,
    normalize_value,
    prepare_params,
    to_spanner_value,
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

    def test_config_rejects_bad_workers(self) -> None:
        with pytest.raises(ConfigurationError, match="max_workers"):
            DatabaseConfig(DatabasePath("p", "i", "d"), max_workers=0)

    def test_config_reads_emulator_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SPANNER_EMULATOR_HOST", "localhost:1234")
        config = DatabaseConfig.from_path("projects/p/instances/i/databases/d", backend="threaded")
        assert config.emulator_host == "localhost:1234"
        assert config.backend == "threaded"


class TestParams:
    @pytest.mark.parametrize(
        ("value", "code"),
        [
            (True, TypeCode.BOOL),
            (1, TypeCode.INT64),
            (1.5, TypeCode.FLOAT64),
            ("x", TypeCode.STRING),
            (b"x", TypeCode.BYTES),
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

    def test_normalize_bytes_json_and_arrays(self) -> None:
        bytes_type = param_types.BYTES
        assert normalize_value(base64.b64encode(b"hi"), bytes_type) == b"hi"
        assert normalize_value(JsonObject({"a": 1}), param_types.JSON) == {"a": 1}
        array_of_bytes = param_types.Array(param_types.BYTES)
        assert normalize_value([base64.b64encode(b"a"), None], array_of_bytes) == [b"a", None]
        assert normalize_row((1, None), [param_types.INT64, None]) == (1, None)
        assert normalize_value((1.0, 2.0), param_types.Array(param_types.FLOAT32)) == [1.0, 2.0]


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
        with pytest.raises(ValueError, match="positive"):
            BatchLimits(max_rows=0)
        with pytest.raises(ValueError, match="negative"):
            BatchLimits(index_mutations_per_row=-1)

    def test_estimate_size(self) -> None:
        assert estimate_size(None) == 1
        assert estimate_size("ñ") == 2
        assert estimate_size(b"abc") == 8
        assert estimate_size([1.0, 2.0]) == 18
        assert estimate_size({"a": 1}) == len('{"a": 1}')


class TestErrors:
    @pytest.mark.parametrize(
        ("exc", "expected"),
        [
            (gexc.Aborted("x"), TransactionAbortedError),
            (gexc.AlreadyExists("x"), IntegrityError),
            (gexc.FailedPrecondition("Foreign key constraint violated"), IntegrityError),
            (gexc.FailedPrecondition("something else"), ProgrammingError),
            (gexc.InvalidArgument("x"), ProgrammingError),
            (gexc.NotFound("x"), ProgrammingError),
            (gexc.OutOfRange("x"), DataError),
            (gexc.MethodNotImplemented("x"), NotSupportedError),
            (gexc.ServiceUnavailable("x"), OperationalError),
            (gexc.DeadlineExceeded("x"), OperationalError),
        ],
    )
    def test_translate(self, exc: Exception, expected: type) -> None:
        assert isinstance(translate_error(exc), expected)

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

    def test_backoff_is_bounded(self) -> None:
        assert all(0 <= backoff_delay(n, base=0.1, cap=1.0) <= 1.0 for n in range(20))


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
