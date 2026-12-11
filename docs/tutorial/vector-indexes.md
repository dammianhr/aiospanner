---
title: "Vector indexes and ANN search on Cloud Spanner"
description: "Create vector indexes with SQLAlchemy and run approximate nearest neighbor (ANN) searches on Cloud Spanner from async Python."
---

# Vector indexes

This page creates two vector indexes on the songs from [Vector search](vector-search.md) and runs approximate nearest neighbors (ANN) searches through them:

```python title="docs_src/tutorial/vector_indexes.py" hl_lines="27-46 77-79 86-94"
--8<-- "tutorial/vector_indexes.py"
```

An exact KNN search computes the distance to every row it reads. An ANN search reads a vector index instead: it is faster on large tables and can miss some true neighbors. The script needs the emulator and `DATABASE_URL` from [First steps](first-steps.md).

## Run it { #run-it }

```bash
python docs_src/tutorial/vector_indexes.py
```

```text
CREATE VECTOR INDEX songs_by_mood ON songs (mood) STORING (title) WHERE mood IS NOT NULL OPTIONS (distance_type = 'COSINE', tree_depth = 2, num_leaves = 10)

CREATE VECTOR INDEX songs_by_mood_and_genre ON songs (mood, genre) STORING (title) WHERE mood IS NOT NULL AND genre IS NOT NULL OPTIONS (distance_type = 'COSINE')

Vector index: {'name': 'songs_by_mood', 'column_names': ['mood'], 'storing': ['title']}
Vector index: {'name': 'songs_by_mood_and_genre', 'column_names': ['mood', 'genre'], 'storing': ['title']}
Approximate neighbors:
  Pata Pata: 0.013
  Feeling Good: 0.029
  Sinnerman: 0.223
Jazz only: ['Feeling Good', 'Sinnerman']
Without LIMIT: ProgrammingError
```

!!! note "Instance edition"
    On Cloud Spanner, vector indexes and ANN searches need an Enterprise or Enterprise Plus edition instance; see [Find approximate nearest neighbors](https://cloud.google.com/spanner/docs/find-approximate-nearest-neighbors). The emulator accepts them, so you can develop and test locally.

## Declare a vector index { #declare-a-vector-index }

An `Index` with `spanner_vector=True` renders `CREATE VECTOR INDEX`:

```python title="docs_src/tutorial/vector_indexes.py"
--8<-- "tutorial/vector_indexes.py:28:36"
```

The embedding column comes first. The options this index uses are below; [Schema options](../reference/schema-options.md#vector-index-options) lists all of them, including `spanner_num_branches` and `spanner_disable_search`.

| Option | Value | Rendered as |
|---|---|---|
| `spanner_vector` | `True` | `CREATE VECTOR INDEX` |
| `spanner_distance_type` | Required: `"COSINE"`, `"EUCLIDEAN"` or `"DOT_PRODUCT"`, in any case | `distance_type = 'COSINE'` |
| `spanner_tree_depth` | `2` or `3` | `tree_depth = 2` |
| `spanner_num_leaves` | A positive `int` | `num_leaves = 10` |
| `spanner_storing` | Column names or columns to store in the index | `STORING (title)` |
| `spanner_null_filtered_columns` | Names or columns of key or `STORING` columns whose `NULL` rows the index leaves out | `AND genre IS NOT NULL` |

Spanner requires a vector index on a nullable embedding column to leave out `NULL` vectors, so the dialect adds `WHERE mood IS NOT NULL`. An embedding declared `nullable=False` gets no such predicate.

`spanner_storing` copies columns into the index, so a search that selects only stored columns, here `title`, does not read the table.

### Extra key columns { #extra-key-columns }

Further columns after the embedding become extra key columns, which an ANN search can filter on:

```python title="docs_src/tutorial/vector_indexes.py"
--8<-- "tutorial/vector_indexes.py:37:45"
```

Extra key columns are plain columns without `desc()`, and cannot be arrays, vectors or `JSON`.

### Leave out rows with NULL values { #leave-out-rows-with-null-values }

`spanner_null_filtered_columns` adds `AND column IS NOT NULL` after the embedding's own predicate, for each key or `STORING` column it names. The index then holds only rows where those columns have a value, and an ANN search that uses it must filter the same columns with `.where(column.is_not(None))`.

## Create the index after loading the data { #create-the-index-after-loading-the-data }

```python title="docs_src/tutorial/vector_indexes.py"
--8<-- "tutorial/vector_indexes.py:60:79"
```

Spanner trains the index tree from the rows in the table when it creates the index. An index created on an empty table works, but searches with a tree trained on no data. So the script loads the songs first and creates the indexes afterwards with `Index.create(checkfirst=True)`, in a new transaction because DDL cannot follow DML in one. `checkfirst=True` skips an index that exists, so the script can run again.

Building the `Index` objects inside a function keeps them out of the table until they are needed. An `Index` declared in `__table_args__` is part of the table, and `create_all` creates it with the table, before any data.

`create_all`, `Index.create` and `Index.drop` handle vector indexes like any other index.

## Search through the index { #search-through-the-index }

The approximate functions read the vector index. Name the index with `force_index`:

```python title="docs_src/tutorial/vector_indexes.py"
--8<-- "tutorial/vector_indexes.py:85:94"
```

The `nearest` statement renders this SQL, with line breaks adjusted:

```sql
SELECT songs.title, APPROX_COSINE_DISTANCE(songs.mood, @param_1, options => JSON '{"num_leaves_to_search": 10}') AS distance
FROM songs@{FORCE_INDEX=songs_by_mood}
WHERE songs.mood IS NOT NULL
ORDER BY distance
LIMIT @param_2
```

There is one approximate function per distance type: `approx_cosine_distance`, `approx_euclidean_distance` and `approx_dot_product`, all in `aiospanner.sqlalchemy`.

To filter on an extra key column, force the index that has it, and filter its null-filtered column:

```python title="docs_src/tutorial/vector_indexes.py"
--8<-- "tutorial/vector_indexes.py:95:102"
```

### Rules for the query { #rules-for-the-query }

Spanner accepts an ANN query only in this shape:

- **Exactly one search option.** Pass one of `num_leaves_to_search` (how many leaves to search) and `pct_leaves_to_search` (the percentage of leaves, such as `10.0`). Vector indexes created before November 2025 may not support `pct_leaves_to_search`, and the emulator rejects it, so test it on a real instance.
- **One argument references a column** of the indexed table; the function cannot compare two parameters.
- **The function matches the index's `distance_type`**: `approx_cosine_distance` for `COSINE`, `approx_euclidean_distance` for `EUCLIDEAN`, `approx_dot_product` for `DOT_PRODUCT`. Order by `approx_dot_product` descending.
- **The distance is the only `ORDER BY` key**, it is not wrapped in another expression such as `1 - distance`, and **the query has a `LIMIT`**. A label is allowed, so you can select the distance too.
- **`NULL` vectors are filtered** with `.where(Song.mood.is_not(None))` on a nullable column, because the index leaves them out. The same goes for every column in `spanner_null_filtered_columns`.

Passing no search option, or both, or comparing two parameters, fails with `InvalidVectorQueryError` when you build the function. A query that breaks any other rule builds and compiles; Spanner rejects it when it runs, with `sqlalchemy.exc.ProgrammingError`. The script shows this with a query that has no `LIMIT`:

```python title="docs_src/tutorial/vector_indexes.py"
--8<-- "tutorial/vector_indexes.py:109:117"
```

```text
400 The use of function APPROX_COSINE_DISTANCE is not supported in this query. This function can only be used to sort vectors in a table based solely on their approximate distances to another constant vector with an ORDER BY clause. The ORDER BY must be followed by a mandatory LIMIT clause. Please use COSINE_DISTANCE in all other cases.
```

The emulator enforces these rules too ([ADR-0001](../decisions/0001-architecture.md) records the findings), so a test against it catches a wrong shape.

## List the vector indexes of a table { #list-the-vector-indexes-of-a-table }

`Inspector.get_indexes()` lists only regular indexes. The dialect's `get_vector_indexes` returns the vector indexes of a table:

```python title="docs_src/tutorial/vector_indexes.py"
--8<-- "tutorial/vector_indexes.py:49:50"
```

```python title="docs_src/tutorial/vector_indexes.py"
--8<-- "tutorial/vector_indexes.py:81:83"
```

## When an index is rejected { #when-an-index-is-rejected }

Compiling an invalid vector index raises `sqlalchemy.exc.CompileError` before anything reaches Spanner. A vector index:

- Takes plain columns, without `desc()` or another ordering. The first must be a `Vector`; a plain `ARRAY` of floats does not work, because Spanner needs the vector length.
- Names in `spanner_null_filtered_columns` only key or `STORING` columns.
- Cannot be `unique=True`, `spanner_null_filtered=True` or `spanner_interleave_in`.
- Needs `spanner_vector=True` for any of `spanner_distance_type`, `spanner_tree_depth`, `spanner_num_leaves`, `spanner_num_branches`, `spanner_disable_search` and `spanner_null_filtered_columns`. On a regular index they raise `CompileError`.

## Tune recall { #tune-recall }

How many true neighbors an ANN search returns depends on `spanner_num_leaves` in the index and `num_leaves_to_search` in the query: searching more leaves finds more neighbors and costs more. The emulator does not show real recall. [Measure vector recall](../how-to/vector-recall.md) shows how to measure it on your data in Cloud Spanner.

## Recap { #recap }

- `Index(..., spanner_vector=True, spanner_distance_type=...)` renders `CREATE VECTOR INDEX`; a nullable embedding gets `WHERE ... IS NOT NULL`.
- Load the data first, then create the index with `Index.create(checkfirst=True)`.
- ANN queries use an `approx_*` function with one search option, `force_index`, the distance as the only `ORDER BY` key, and a `LIMIT`.
- `dialect.get_vector_indexes` lists vector indexes; `get_indexes()` does not.
- Vector indexes need an Enterprise edition instance on Cloud Spanner.

Next: [Bulk writes with the data API](data-api.md).
