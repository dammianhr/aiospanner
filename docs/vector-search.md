# Vector search

Spanner finds the rows whose embeddings are closest to a query vector in two ways. An exact K-nearest neighbors (KNN) search computes the distance to every row it reads. An approximate nearest neighbors (ANN) search reads a vector index instead: it is faster on large tables and can miss some true neighbors. This page shows how to declare vector columns and indexes, and how to write both searches with `aiospanner.sqlalchemy`.

The examples assume this model, an engine and a session factory. The vectors have three dimensions so that they fit on a line; real embeddings have hundreds.

```python
import uuid

from sqlalchemy import Index, String, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import Vector


class Base(DeclarativeBase):
    pass


class Doc(Base):
    __tablename__ = "docs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(200))
    embedding: Mapped[list[float] | None] = mapped_column(Vector(3))

    __table_args__ = (
        Index(
            "docs_by_embedding",
            "embedding",
            spanner_vector=True,
            spanner_distance_type="COSINE",
            spanner_tree_depth=2,
            spanner_num_leaves=1000,
            spanner_storing=["title"],
        ),
    )


url = "spanner+aiospanner:///projects/my-project/instances/my-instance/databases/my-database"
engine = create_async_engine(url)
sessions = async_sessionmaker(engine, expire_on_commit=False)
```

## Declare a vector column

`Vector(3)` is the column type `ARRAY<FLOAT32>(vector_length=>3)`. Pass `Vector(3, "FLOAT64")` for `ARRAY<FLOAT64>`; Spanner recommends `FLOAT32` for columns with a vector index. Values bind from lists, tuples or numpy arrays, load as `list[float]`, and must have exactly as many elements as the column has dimensions.

`Base.metadata.create_all` creates the table and its vector index:

```sql
CREATE TABLE docs (
    id UUID NOT NULL,
    title STRING(200) NOT NULL,
    embedding ARRAY<FLOAT32>(vector_length=>3)
) PRIMARY KEY (id)

CREATE VECTOR INDEX docs_by_embedding ON docs (embedding) STORING (title)
WHERE embedding IS NOT NULL
OPTIONS (distance_type = 'COSINE', tree_depth = 2, num_leaves = 1000)
```

## Create a vector index

An `Index` with `spanner_vector=True` renders `CREATE VECTOR INDEX`, so `create_all`, `Index.create` and `Index.drop` handle it like any other index. Its options:

| Option | Value | Rendered as |
|---|---|---|
| `spanner_vector` | `True` | `CREATE VECTOR INDEX` |
| `spanner_distance_type` | Required: `"COSINE"`, `"EUCLIDEAN"` or `"DOT_PRODUCT"`, in any case | `distance_type = 'COSINE'` |
| `spanner_tree_depth` | `2` or `3` | `tree_depth = 2` |
| `spanner_num_leaves` | A positive `int` | `num_leaves = 1000` |
| `spanner_num_branches` | A positive `int` fewer than `spanner_num_leaves`; only with `spanner_tree_depth=3` | `num_branches = 100` |
| `spanner_disable_search` | `True` or `False` | `disable_search = true` |
| `spanner_storing` | Column names or columns to store in the index | `STORING (title)` |
| `spanner_null_filtered_columns` | Names or columns of key or `STORING` columns whose `NULL` rows the index leaves out | `AND title IS NOT NULL` |

Spanner requires a vector index on a nullable embedding column to leave out `NULL` vectors, so the dialect adds `WHERE embedding IS NOT NULL`. An embedding declared `nullable=False` gets no such predicate.

Spanner trains the index tree from the rows in the table when it creates the index. On a real instance, load the data first and create the index afterwards: build the `Index` after loading, or leave it out of the table you pass to `create_all`, and call `Index.create`. An index created on an empty table works, but searches it with a tree trained on no data.

### Extra key columns

The embedding is the first column of the index. Further columns become extra key columns, which an ANN search can filter on. For a model with a nullable `category` column, `category: Mapped[str | None] = mapped_column(String(20))`:

```python
Index(
    "docs_by_embedding_and_category",
    "embedding",
    "category",
    spanner_vector=True,
    spanner_distance_type="COSINE",
    spanner_storing=["title"],
    spanner_null_filtered_columns=["category"],
)
```

```sql
CREATE VECTOR INDEX docs_by_embedding_and_category ON docs (embedding, category) STORING (title)
WHERE embedding IS NOT NULL AND category IS NOT NULL
OPTIONS (distance_type = 'COSINE')
```

Extra key columns are plain columns without `desc()`, and cannot be arrays, vectors or `JSON`.

### Leave out rows with NULL values

`spanner_null_filtered_columns` adds `AND column IS NOT NULL` after the embedding's own predicate, for each key or `STORING` column it names. The index then holds only rows where those columns have a value, and an ANN search that uses it must filter the same columns with `.where(column.is_not(None))`.

A three-level tree also takes the number of branches:

```python
Index(
    "docs_by_embedding",
    "embedding",
    spanner_vector=True,
    spanner_distance_type="EUCLIDEAN",
    spanner_tree_depth=3,
    spanner_num_branches=100,
    spanner_num_leaves=10000,
)
```

Compiling an invalid vector index raises `sqlalchemy.exc.CompileError` before anything reaches Spanner. A vector index:

- Takes plain columns, without `desc()` or another ordering. The first must be a `Vector`. A `TypeDecorator` over `Vector`, or a type with a `Vector` variant for the `spanner` dialect, also works; a plain `ARRAY` of floats does not, because Spanner needs the vector length. Extra key columns cannot be arrays, vectors or `JSON`.
- Names in `spanner_null_filtered_columns` only key or `STORING` columns.
- Cannot be `unique=True`, `spanner_null_filtered=True` or `spanner_interleave_in`.
- Needs `spanner_vector=True` for any of `spanner_distance_type`, `spanner_tree_depth`, `spanner_num_leaves`, `spanner_num_branches`, `spanner_disable_search` and `spanner_null_filtered_columns`. On a regular index they raise `CompileError`.

!!! note "Instance edition"
    On Cloud Spanner, vector indexes and ANN searches need an Enterprise or Enterprise Plus edition instance; see [Find approximate nearest neighbors](https://cloud.google.com/spanner/docs/find-approximate-nearest-neighbors). The emulator accepts them, so tests can run locally.

### Reflect vector indexes

`Inspector.get_indexes()` lists only regular indexes. The dialect's `get_vector_indexes` returns the vector indexes of a table:

```python
def vector_indexes(sync_conn):
    return sync_conn.dialect.get_vector_indexes(sync_conn, "docs")


async with engine.connect() as conn:
    indexes = await conn.run_sync(vector_indexes)
# [{'name': 'docs_by_embedding', 'column_names': ['embedding'], 'storing': ['title']}]
```

`has_index` finds vector indexes, so `Index.create(checkfirst=True)` skips one that already exists.

## Find exact nearest neighbors

Order by a distance function and take a `LIMIT`. The query vector can be a list, a tuple or a numpy array; it is sent as a query parameter with the type of the column, `ARRAY<FLOAT32>` here.

```python
from aiospanner.sqlalchemy import cosine_distance

query = [1.0, 0.05, 0.0]

async with sessions() as session:
    nearest = await session.scalars(
        select(Doc)
        .where(Doc.embedding.is_not(None))
        .order_by(cosine_distance(Doc.embedding, query))
        .limit(5)
    )
```

Filter out rows without a vector: their distance is `NULL`, and Spanner sorts `NULL` first in ascending order.

| Function | Spanner function | Closest first |
|---|---|---|
| `cosine_distance` | `COSINE_DISTANCE` | Ascending |
| `euclidean_distance` | `EUCLIDEAN_DISTANCE` | Ascending |
| `dot_product` | `DOT_PRODUCT` | Descending: a larger product means closer vectors |

Every function returns a `FLOAT64`. Label it to select the distance and sort by it:

```python
from aiospanner.sqlalchemy import euclidean_distance

distance = euclidean_distance(Doc.embedding, query).label("distance")
statement = (
    select(Doc.title, distance).where(Doc.embedding.is_not(None)).order_by(distance).limit(5)
)

async with engine.connect() as conn:
    for row in await conn.execute(statement):
        print(row.title, row.distance)
```

A numpy array works as the query vector, with numpy installed:

```python
import numpy

from aiospanner.sqlalchemy import dot_product

statement = (
    select(Doc.title)
    .where(Doc.embedding.is_not(None))
    .order_by(dot_product(Doc.embedding, numpy.array([0.0, 1.0, 0.0])).desc())
    .limit(5)
)
```

To build a statement once and run it with different vectors, pass a `bindparam`. It takes the type of the vector column:

```python
from sqlalchemy import bindparam

nearest = (
    select(Doc.title)
    .where(Doc.embedding.is_not(None))
    .order_by(cosine_distance(Doc.embedding, bindparam("query")))
    .limit(5)
)

async with engine.connect() as conn:
    titles = (await conn.scalars(nearest, {"query": [0.0, 1.0, 0.0]})).all()
```

The functions compile for the Spanner dialect only; other dialects raise `CompileError`. `str(statement)` still prints the SQL for debugging.

### Invalid arguments

Building a distance function checks its arguments and raises `aiospanner.InvalidVectorQueryError`, a `ValueError`, before anything reaches Spanner:

- Neither argument is a `Vector` (or float `ARRAY`) column or expression. To compare two parameters, declare one with `bindparam("a", type_=Vector(3))`.
- The value is not a vector: a string, bytes, a dict, `None`, a numpy scalar or an empty sequence, or it holds an element that is `None`, not a number, NaN or infinite. Valid elements are sent as `float`, so `int` and `Decimal` elements work too.
- The value's length differs from the column's dimensions.
- The value is all zeros in `cosine_distance` or `approx_cosine_distance`: the cosine distance to a zero vector is undefined.
- Both arguments are `Vector` expressions with different dimensions or element types.
- In the approximate functions: neither argument references a column, or the search options are not exactly one of a positive `int` `num_leaves_to_search` (at most the largest `INT64`) and a `pct_leaves_to_search` above 0.0 and at most 100.0.

## Find approximate nearest neighbors

The approximate functions read the vector index. Name the index with `force_index`:

```python
from aiospanner.sqlalchemy import approx_cosine_distance, force_index

statement = force_index(
    select(Doc.title)
    .where(Doc.embedding.is_not(None))
    .order_by(approx_cosine_distance(Doc.embedding, query, num_leaves_to_search=10))
    .limit(5),
    Doc.__table__,
    "docs_by_embedding",
)

async with engine.connect() as conn:
    titles = (await conn.scalars(statement)).all()
```

It renders:

```sql
SELECT docs.title
FROM docs@{FORCE_INDEX=docs_by_embedding}
WHERE docs.embedding IS NOT NULL
ORDER BY APPROX_COSINE_DISTANCE(docs.embedding, @param_1, options => JSON '{"num_leaves_to_search": 10}')
LIMIT @param_2
```

Spanner accepts an ANN query only in this shape:

- Spanner requires one search option: pass exactly one of `num_leaves_to_search` (how many leaves to search) and `pct_leaves_to_search` (the percentage of leaves, such as `10.0`). `pct_leaves_to_search` renders as `JSON '{"pct_leaves_to_search": 10.0}'`; vector indexes created before November 2025 may not support it, and the emulator rejects it, so test it on a real instance.
- One argument references a column of the indexed table; the function cannot compare two parameters.
- The function matches the index's `distance_type`: `approx_cosine_distance` for `COSINE`, `approx_euclidean_distance` for `EUCLIDEAN`, `approx_dot_product` for `DOT_PRODUCT`. Order by `approx_dot_product` descending.
- The distance is the only `ORDER BY` key, it is not wrapped in another expression such as `1 - distance`, and the query has a `LIMIT`. A label is allowed, so you can select the distance too:

    ```python
    distance = approx_cosine_distance(Doc.embedding, query, num_leaves_to_search=10).label("distance")
    statement = force_index(
        select(Doc, distance).where(Doc.embedding.is_not(None)).order_by(distance).limit(5),
        Doc.__table__,
        "docs_by_embedding",
    )

    async with sessions() as session:
        for doc, distance in await session.execute(statement):
            ...
    ```

- On a nullable column the query filters `NULL` vectors with `.where(Doc.embedding.is_not(None))`, because the index leaves them out.

Passing no search option, or both, fails when you build the function. A query that breaks any other rule builds and compiles; Spanner rejects it when it runs, and it raises `sqlalchemy.exc.ProgrammingError`. The emulator enforces the same rules (see [ADR-0001](decisions/0001-architecture.md)), so a test against it catches a wrong shape.

## Tune recall

How many true neighbors an ANN search returns depends on `spanner_num_leaves` in the index and `num_leaves_to_search` (or `pct_leaves_to_search`) in the query: searching more leaves finds more neighbors and costs more. Searching at least as many leaves as the index has, or `pct_leaves_to_search=100.0`, searches every leaf. Spanner's [vector index best practices](https://cloud.google.com/spanner/docs/vector-index-best-practices) give starting values. The emulator does not show real recall, so measure it on your data in Cloud Spanner by comparing an ANN search with the exact KNN search for the same query:

```python
async def recall(conn, query, k=10, leaves=10) -> float:
    exact = (
        select(Doc.id)
        .where(Doc.embedding.is_not(None))
        .order_by(cosine_distance(Doc.embedding, query))
        .limit(k)
    )
    approx = force_index(
        select(Doc.id)
        .where(Doc.embedding.is_not(None))
        .order_by(approx_cosine_distance(Doc.embedding, query, num_leaves_to_search=leaves))
        .limit(k),
        Doc.__table__,
        "docs_by_embedding",
    )
    expected = set((await conn.scalars(exact)).all())
    found = set((await conn.scalars(approx)).all())
    return len(expected & found) / len(expected)
```

Run it over a sample of real queries and raise `num_leaves_to_search` until recall is good enough for your use. The exact search reads every row, so run it on a [read-only connection](transactions.md#read-without-taking-locks).
