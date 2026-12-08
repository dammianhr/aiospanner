# Transactions with SQLAlchemy

Spanner treats transactions differently from most databases, and the differences decide how you open connections. This page shows which kind of connection to use for each job, how to retry aborted transactions, how schema changes run and how to size the pool.

The examples assume this model, an engine and a session factory:

```python
import uuid

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str]


url = "spanner+aiospanner:///projects/my-project/instances/my-instance/databases/my-database"
engine = create_async_engine(url)
sessions = async_sessionmaker(engine, expire_on_commit=False)
```

## Choose the kind of connection

| You want to | Use | What Spanner does |
|---|---|---|
| Read and write in one unit of work | The default connection | A read-write transaction. Reads take shared locks until commit or rollback. |
| Only read | `read_only=True` | A read-only snapshot. No locks, and every read sees the same timestamp. |
| Run independent statements | `isolation_level="AUTOCOMMIT"` | Each query is a single read without locks; each DML statement is its own transaction. |

A plain `engine.connect()` or a session gives you the first row, even if you only run `SELECT`. Spanner recommends read-only transactions for work that only reads, because they take no locks and can run on any replica; see [Transactions](https://cloud.google.com/spanner/docs/transactions) in the Spanner documentation. Pick the second or third row for those cases.

## Read without taking locks

Derive a read-only engine once and use it wherever you only read. It shares the pool of the original engine.

```python
reads = engine.execution_options(read_only=True)

async with reads.connect() as conn:
    total = await conn.scalar(select(func.count()).select_from(Singer))
```

For a session, bind the factory to that engine:

```python
read_sessions = async_sessionmaker(reads, expire_on_commit=False)
```

DML and DDL on a read-only connection raise `ProgrammingError`.

## Read slightly stale data

Spanner can serve a read that tolerates slightly old data from the nearest replica. Pass `staleness` with one of `exact_staleness`, `read_timestamp`, `max_staleness` or `min_read_timestamp`:

```python
import datetime as dt

stale = engine.execution_options(
    read_only=True, staleness={"exact_staleness": dt.timedelta(seconds=10)}
)
```

`max_staleness` and `min_read_timestamp` let Spanner choose the timestamp. Spanner allows them only for single reads, so use them with `isolation_level="AUTOCOMMIT"`. With `read_only=True` they raise `ProgrammingError`. See [Timestamp bounds](https://cloud.google.com/spanner/docs/timestamp-bounds).

## Run statements without a transaction

```python
auto = engine.execution_options(isolation_level="AUTOCOMMIT")

async with auto.connect() as conn:
    await conn.execute(insert(Singer).values(id=uuid.uuid4(), name="Grace"))
```

Each DML statement commits on its own and is retried if Spanner aborts it. A long `UPDATE` or `DELETE` over a whole table can exceed the limit of 80,000 mutations per commit. Run it as partitioned DML instead:

```python
bulk = engine.execution_options(
    isolation_level="AUTOCOMMIT", autocommit_dml_mode="partitioned_non_atomic"
)

async with bulk.connect() as conn:
    await conn.execute(update(Singer).values(name=func.upper(Singer.name)))
```

Partitioned DML is not atomic and can apply a statement to a row more than once, so the statement must give the same result when repeated. See [Partitioned DML](https://cloud.google.com/spanner/docs/dml-partitioned).

## Retry when Spanner aborts a transaction

Spanner aborts a read-write transaction when it conflicts with another one, and expects you to run all of it again. An abort raises `sqlalchemy.exc.OperationalError` wrapping `aiospanner.TransactionAbortedError`. After it, the transaction is unusable: every later statement and the commit raise the same error until you roll back.

`run_transaction` runs a unit of work, commits it and runs it again from the start when Spanner aborts it:

```python
from sqlalchemy.ext.asyncio import AsyncSession

from aiospanner.sqlalchemy import run_transaction


async def rename(session: AsyncSession) -> None:
    singer = (await session.scalars(select(Singer).where(Singer.name == "Ada"))).one()
    singer.name = "Ada Lovelace"


await run_transaction(sessions, rename)
```

Rules for the function you pass:

- It can run more than once. Do not send emails, call other services or change variables outside it.
- It must not commit or roll back. `run_transaction` does both.
- It receives a new session on each attempt, so objects loaded in an aborted attempt are not reused.

Pass an engine instead of a session factory and the function receives an `AsyncConnection`. Retries stop after `timeout` seconds (120 by default) or `max_attempts`, and the last abort is raised.

Each retry tells Spanner which transaction it replaces, and Spanner raises the lock priority of the retry, so a unit of work that lost a conflict is less likely to lose the next one. A session that routes to several engines is the exception: its retries work, without the added priority.

### Write the retry yourself

`is_aborted` returns the abort behind an exception, or `None`. Pass the id of the aborted transaction to the next attempt with the `retry_of` execution option, before its transaction begins:

```python
from aiospanner.sqlalchemy import is_aborted

retry_of = None
while True:
    try:
        async with engine.connect() as connection:
            await connection.execution_options(retry_of=retry_of)
            async with connection.begin():
                await connection.execute(update(Singer).values(name=func.upper(Singer.name)))
        break
    except Exception as error:
        aborted = is_aborted(error)
        if aborted is None:
            raise
        retry_of = aborted.transaction_id
```

This loop has no deadline and no wait between attempts; `run_transaction` has both.

## Change the schema

Spanner cannot apply DDL and DML in one transaction, and a schema change is a long-running operation. The dialect therefore handles DDL in its own way:

- In a transaction, DDL statements are collected and applied together in one operation at commit, or before the next statement that is not DDL.
- DDL cannot follow DML in the same transaction. The DDL statement itself is accepted; the `ProgrammingError` comes when it would be applied, at commit or at the next statement that is not DDL, and the collected DDL is discarded. Commit the DML first.
- A rollback discards the DDL that was not applied yet.
- With `isolation_level="AUTOCOMMIT"`, each DDL statement is applied on its own, which is slower for many statements.

```python
async with engine.begin() as conn:
    await conn.run_sync(Base.metadata.create_all)  # one schema change for every table
```

A `UniqueConstraint` becomes a `UNIQUE NULL_FILTERED` index, because Spanner has no unique constraints. Like a SQL unique constraint, it allows several rows with `NULL`.

## Insert many rows with the ORM

Use keys generated in Python, such as the UUID of the `Singer` model above, for tables you load in bulk. SQLAlchemy can then send the rows in one `INSERT`. With an identity key generated by Spanner, it has to insert the rows one at a time to match each returned key to its object: five rows take five statements instead of one.

Random keys also avoid the hotspots that sequential keys cause in Spanner; see [Schema design best practices](https://cloud.google.com/spanner/docs/schema-design).

Every value is sent with the type of its column, whether SQLAlchemy inserts one row, runs `executemany` or sends several rows in one `INSERT` with `RETURNING`, as `session.add_all()` does. A list of Python floats therefore fits a `Vector` or `ARRAY(FLOAT32)` column, and a `dict` fits a `JSON` column. Numbers of the other kind are converted: an `int` for a `Float` or `FLOAT32` column is sent as a float, and a `float` for a `Numeric` column as a `Decimal` rounded half away from zero to 9 decimal places from the float's shortest decimal representation, which can differ from `CAST(x AS NUMERIC)` in the last digit. Pass a `Decimal` to get exact values, or an error instead of rounding.

To insert or update in one statement, add the GoogleSQL prefix:

```python
async with engine.begin() as conn:
    await conn.execute(insert(Singer).prefix_with("OR UPDATE").values(id=uuid.uuid4(), name="Ada"))
```

For large loads, use the [data API](data-api.md#write-rows-with-mutations): it writes with mutations and splits the rows into commits that fit Spanner's limits.

## Use SQLModel

[SQLModel](https://sqlmodel.tiangolo.com/) models work on the dialect as they are. Use its `AsyncSession`, which adds `exec()`:

```python
from sqlmodel import Field, SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession


class Hero(SQLModel, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    name: str


async with AsyncSession(engine) as session:
    heroes = (await session.exec(select(Hero).order_by(Hero.name))).all()
```

For `run_transaction`, build the factory with `async_sessionmaker(engine, class_=AsyncSession)`.

## Size the connection pool

A pooled connection here is a small object, not a network connection: every connection of an engine shares one Spanner client and its gRPC channel. The pool still limits how many transactions run at once. The SQLAlchemy defaults allow 15 (`pool_size=5` plus `max_overflow=10`), and a request that finds the pool empty waits up to 30 seconds and then fails.

Raise the limits to the concurrency you expect:

```python
engine = create_async_engine(url, pool_size=20, max_overflow=80)
```

Leave `pool_pre_ping` off. It adds a round trip before each checkout and cannot find a broken connection, because there is none to break.

## Tag and prioritize requests

| Option | Where | Effect |
|---|---|---|
| `request_priority` | Connection or engine execution option | `"low"`, `"medium"` or `"high"` for the statements and commits of the connection |
| `transaction_tag` | Connection or engine execution option | Tag of its read-write transactions, shown in lock statistics |
| `request_tag` | Statement execution option | Tag of one statement, shown in query statistics |

```python
batch = engine.execution_options(request_priority="low", transaction_tag="app=nightly-report")

async with batch.connect() as conn:
    count = select(func.count()).select_from(Singer)
    await conn.execute(count.execution_options(request_tag="report=totals"))
```

## Share one client with the data API

An engine and a `Database` can use the same backend, and so the same channel and session:

```python
from aiospanner import Database

async with Database.from_path(
    "projects/my-project/instances/my-instance/databases/my-database"
) as db:
    engine = create_async_engine(url, connect_args={"backend": db.backend})
```

The engine never closes a backend it was given. Dispose the engine before the `Database` closes.

## Name bound parameters

GoogleSQL parameter names hold only ASCII letters, digits and underscores, so the dialect renders a column key or `bindparam()` name such as `"my-col"` as `@my_col`: any other character becomes `_`, and a leading digit gets a `_` before it. The keys you pass in Python do not change. When two names end up alike, SQLAlchemy appends `__<n>` to one of them.

Two cases need names made of letters, digits and underscores only:

- A bound parameter outside `VALUES` in a multi-row `INSERT`, such as one in `RETURNING`. Its escaped name can end up as `<column key>__<n>`, the name SQLAlchemy gives to row `n` of that column, and SQLAlchemy would overwrite its value with the row's. The dialect raises `CompileError` instead.
- A `bindparam(..., literal_execute=True)`: SQLAlchemy fails with `KeyError` when its name needs escaping.

## What the dialect does not support

- Savepoints: Spanner has none, so `begin_nested()` fails with `ProgrammingError`.
- Named schemas: only tables of the default schema are created and reflected.
- `TIME` and `INTERVAL` columns: Spanner has neither, and compiling them raises `CompileError`.
- Comments on tables and columns.
- `ON UPDATE` on foreign keys, and deferrable constraints.
- `NOWAIT`, `SKIP LOCKED` and `OF` on `SELECT ... FOR UPDATE`: they are ignored and a plain `FOR UPDATE` is sent.
