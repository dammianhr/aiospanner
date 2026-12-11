---
description: "How Python and SQLAlchemy types become Cloud Spanner column types, on GoogleSQL and PostgreSQL-dialect databases."
---

# Type mapping

How Python and SQLAlchemy types become Spanner column types, and how values travel in both directions. This is the one place that lists the mapping for both dialects: GoogleSQL, the default, and [PostgreSQL-dialect databases](../advanced/postgresql.md).

## Column types { #column-types }

`metadata.create_all()` renders each type as in the table below. The Python annotation on the left is what SQLAlchemy's `Mapped[...]` and SQLModel infer.

| Python annotation or SQLAlchemy type | GoogleSQL | PostgreSQL dialect |
|---|---|---|
| `int`, `Integer`, `BigInteger`, `SmallInteger` | `INT64` | `bigint` |
| `float`, `Float`, `Double` | `FLOAT64` | `double precision` |
| `REAL` | `FLOAT64` | `real` |
| `decimal.Decimal`, `Numeric` | `NUMERIC` | `numeric` |
| `str` with `String(n)` | `STRING(n)` | `character varying(n)` |
| `str`, `String` without a length | `STRING(MAX)` | `character varying` |
| `Text` | `STRING(MAX)` | `text` |
| `bytes`, `LargeBinary` | `BYTES(MAX)` | `bytea` |
| `LargeBinary(n)` | `BYTES(n)` | `bytea` |
| `bool`, `Boolean` | `BOOL` | `boolean` |
| `datetime.date`, `Date` | `DATE` | `date` |
| `datetime.datetime`, `DateTime` | `TIMESTAMP` | `timestamptz` |
| `uuid.UUID`, `Uuid` | `UUID` | `uuid` |
| `JSON` | `JSON` | `jsonb` |
| `ARRAY(T)` | `ARRAY<T>` | `T[]` |
| `Enum` | `STRING(N)`, N the length of the longest value | `character varying(N)` |
| `Vector(n)` from `aiospanner.sqlalchemy` | `ARRAY<FLOAT32>(vector_length=>n)` | `real[] vector length n` |

Notes:

- **Numeric precision.** `Numeric(p, s)` renders `NUMERIC` and `numeric`: Spanner takes no precision or scale. A `numeric` in a PostgreSQL-dialect database holds 38 digits with a scale of at most 9; pass a larger value as a `str`.
- **Integers on PostgreSQL.** Spanner rejects `integer` and `smallint`, so every integer type is `bigint`.
- **Long strings on PostgreSQL.** A `String(n)` with `n` above 2,621,440 renders `text`.
- **Arrays.** The element type follows the same table: `ARRAY(String)` is `ARRAY<STRING(MAX)>` and `character varying[]`.

## Exact Spanner types { #exact-spanner-types }

`aiospanner.sqlalchemy` has upper-case types named after Spanner's: `INT64`, `FLOAT32`, `FLOAT64`, `NUMERIC`, `STRING`, `BYTES`, `BOOL`, `DATE`, `TIMESTAMP`, `JSON`, `UUID` and `ARRAY`. Use them when no generic type gives the column you need, or to make the type explicit in the model. `FLOAT32` is the main case: no generic SQLAlchemy type produces it. It renders `FLOAT32` on GoogleSQL and `real` on PostgreSQL.

```python
from aiospanner.sqlalchemy import FLOAT32

rating: Mapped[float] = mapped_column(FLOAT32)
```

## Values read back { #values-read-back }

Values come back as plain Python:

| Spanner type | Python value |
|---|---|
| `INT64` | `int` |
| `FLOAT32`, `FLOAT64` | `float` |
| `NUMERIC` | `decimal.Decimal` |
| `STRING` | `str` |
| `BYTES` | `bytes` |
| `BOOL` | `bool` |
| `DATE` | `datetime.date` |
| `TIMESTAMP` | `datetime.datetime` in UTC |
| `JSON` | `dict`, `list` or a scalar |
| `ARRAY<T>` | `list` of the element type |

Spanner timestamps are absolute. A naive `datetime` is stored as UTC, and a `DateTime` column without `timezone=True` loads as a naive UTC `datetime`. `aiospanner.sqlalchemy.TIMESTAMP` loads aware UTC values.

## Value conversion { #value-conversion }

aiospanner sends every value with the type of its column, so a value that Spanner would reject often needs no change:

- A list of Python floats fits a `Vector` or `ARRAY(FLOAT32)` column, and a `dict` fits a `JSON` column.
- An `int` for a `Float` or `FLOAT32` column is sent as a float.
- A `float` for a `Numeric` column is sent as a `Decimal`, rounded half away from zero to 9 decimal places from the float's shortest decimal representation. That can differ from `CAST(x AS NUMERIC)` in the last digit. Pass a `Decimal` to get exact values, or an error instead of rounding.

The same rules apply to the data API when you declare a parameter type, and to mutations when you pass `column_types`: an `int` declared `FLOAT64` or `FLOAT32` is sent as a float, and a `float` declared `NUMERIC` is rounded as above. Arrays convert their elements the same way. See [Data API in depth](../advanced/data-api.md#declare-parameter-types) and, for mutations, [Declare column types](../advanced/data-api.md#declare-column-types).

On PostgreSQL-dialect databases, a `Decimal` is sent as `PG_NUMERIC` and a `dict` as `PG_JSONB`. A `float` bound to a `numeric` parameter keeps all its digits instead of being rounded to scale 9.

## Types Spanner does not have { #types-spanner-does-not-have }

- **`Time`.** Spanner has no time-of-day type, so a `Time` column fails with `CompileError` when you create the table. Store the time in a `TIMESTAMP`, or as a `STRING` or `INT64`.
- **`Interval`.** Spanner has no interval type. SQLAlchemy stores an `Interval` as a timestamp that is the offset from 1970-01-01, so the column is a `TIMESTAMP` that holds no calendar date.

See [Limits and unsupported features](../advanced/limitations.md) for the rest.
