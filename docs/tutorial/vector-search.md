---
title: "Vector search on Cloud Spanner with Python"
description: "Store embeddings in a Vector column and find the nearest neighbors with exact KNN search on Cloud Spanner, using cosine, Euclidean and dot-product distance from SQLAlchemy."
---

# Vector search

This page stores a mood vector for each song and finds the songs closest to a query vector with an exact K-nearest neighbors (KNN) search:

```python title="docs_src/tutorial/vector_search.py" hl_lines="23 49-52 64-76 82-87"
--8<-- "tutorial/vector_search.py"
```

The vectors have three dimensions, roughly energy, sadness and warmth, so they fit on a line. Real embeddings from a model have hundreds. The script needs the emulator and `DATABASE_URL` from [First steps](first-steps.md).

## Run it { #run-it }

```bash
python docs_src/tutorial/vector_search.py
```

```text
Cosine distance:
  Pata Pata: 0.013
  Feeling Good: 0.029
  Sinnerman: 0.223
Unfiltered first row: ('La Vie en rose', None)
Euclidean: ['Pata Pata', 'Feeling Good', 'Sinnerman']
Dot product: ['Pata Pata', 'Feeling Good', 'Sinnerman']
Closest to [0.0, 1.0, 0.0]: Strange Fruit
Closest to [0.9, 0.5, 0.0]: Sinnerman
Error: COSINE_DISTANCE compares a vector of 3 dimensions with a value of 2
```

## Declare a vector column { #declare-a-vector-column }

```python title="docs_src/tutorial/vector_search.py" hl_lines="7"
--8<-- "tutorial/vector_search.py:17:23"
```

`Vector(3)` from `aiospanner.sqlalchemy` is the column type `ARRAY<FLOAT32>(vector_length=>3)`. Values bind from lists, tuples or numpy arrays, load as `list[float]`, and must have exactly as many elements as the column has dimensions. A vector of another length fails when SQLAlchemy sends it, with `sqlalchemy.exc.StatementError: (builtins.ValueError) expected a vector of 3 dimensions, got 2`.

`Vector(3, "FLOAT64")` gives `ARRAY<FLOAT64>`. Spanner recommends `FLOAT32` for columns with a vector index, which [Vector indexes](vector-indexes.md) adds.

## Find the nearest rows { #find-the-nearest-rows }

Order by a distance function and take a `LIMIT`. Label the distance to select it and sort by it:

```python title="docs_src/tutorial/vector_search.py"
--8<-- "tutorial/vector_search.py:46:56"
```

The query vector is sent as a query parameter with the type of the column, `ARRAY<FLOAT32>` here. Spanner computes the distance to every row it reads, so the result is exact; on large tables, an approximate search over a vector index is faster.

`aiospanner.sqlalchemy` has one function per Spanner distance:

| Function | Spanner function | Closest first |
|---|---|---|
| `cosine_distance` | `COSINE_DISTANCE` | Ascending |
| `euclidean_distance` | `EUCLIDEAN_DISTANCE` | Ascending |
| `dot_product` | `DOT_PRODUCT` | Descending: a larger product means closer vectors |

Every function returns a `FLOAT64`.

```python title="docs_src/tutorial/vector_search.py"
--8<-- "tutorial/vector_search.py:63:76"
```

The functions compile for the Spanner dialect only; other dialects raise `CompileError`. `str(statement)` still prints the SQL for debugging.

## Leave out rows without a vector { #leave-out-rows-without-a-vector }

`La Vie en rose` has no mood vector. Its distance is `NULL`, and Spanner sorts `NULL` first in ascending order, so a query without a filter returns it first:

```python title="docs_src/tutorial/vector_search.py"
--8<-- "tutorial/vector_search.py:58:61"
```

```text
Unfiltered first row: ('La Vie en rose', None)
```

On a nullable vector column, always add `.where(Song.mood.is_not(None))`.

## Reuse a statement with different vectors { #reuse-a-statement-with-different-vectors }

To build a statement once and run it with different vectors, pass a `bindparam`. It takes the type of the vector column:

```python title="docs_src/tutorial/vector_search.py"
--8<-- "tutorial/vector_search.py:82:91"
```

## Query with numpy arrays { #query-with-numpy-arrays }

With the `numpy` extra installed, numpy arrays work as stored values and as query vectors:

```python title="docs_src/tutorial/vector_search_numpy.py" hl_lines="33 38-39 43"
--8<-- "tutorial/vector_search_numpy.py"
```

```bash
python docs_src/tutorial/vector_search_numpy.py
```

```text
Strange Fruit list [0.1, 0.95, 0.2]
```

Vectors load back as `list[float]`, not as numpy arrays. Wrap them with `numpy.array()` if you need arrays.

## Invalid arguments { #invalid-arguments }

Building a distance function checks its arguments and raises `aiospanner.InvalidVectorQueryError`, a subclass of `ValueError`, before anything reaches Spanner:

```python title="docs_src/tutorial/vector_search.py"
--8<-- "tutorial/vector_search.py:93:96"
```

```text
Error: COSINE_DISTANCE compares a vector of 3 dimensions with a value of 2
```

It is raised when:

- Neither argument is a `Vector` (or float `ARRAY`) column or expression. To compare two parameters, declare one with `bindparam("a", type_=Vector(3))`.
- The value is not a vector: a string, bytes, a dict, `None`, a numpy scalar or an empty sequence, or it holds an element that is `None`, not a number, NaN or infinite. Valid elements are sent as `float`, so `int` and `Decimal` elements work too.
- The value's length differs from the column's dimensions.
- The value is all zeros in `cosine_distance`: the cosine distance to a zero vector is undefined.
- Both arguments are `Vector` expressions with different dimensions or element types.

## Recap { #recap }

- `Vector(n)` declares an embedding column, `ARRAY<FLOAT32>(vector_length=>n)`.
- Order by `cosine_distance` or `euclidean_distance` ascending, or `dot_product` descending, and add a `LIMIT`.
- Filter out `NULL` vectors: they sort first.
- Query vectors can be lists, tuples, numpy arrays or a `bindparam`; invalid ones raise `InvalidVectorQueryError` before the query runs.

Next: [Vector indexes](vector-indexes.md).
