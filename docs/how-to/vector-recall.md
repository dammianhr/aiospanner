---
title: "Measure the recall of Spanner vector search"
description: "Measure the recall of an approximate nearest neighbor (ANN) search on Cloud Spanner by comparing each ANN query with the exact KNN result."
---

# Measure vector recall

An approximate nearest neighbor (ANN) search reads a vector index and can miss some of the true nearest neighbors. Recall is the share of the true neighbors it finds. This recipe measures recall by running each query twice, once as an exact K-nearest neighbors (KNN) search and once as an ANN search, and comparing the results, so you can pick the smallest `num_leaves_to_search` that is good enough for your application.

Before you start:

- Measure on Cloud Spanner, with your own data and real queries. The emulator accepts vector indexes and ANN queries, so the script below runs there, but its numbers say nothing about the recall you will get.
- Vector indexes need an Enterprise or Enterprise Plus edition instance; see [Connect to Cloud Spanner](../advanced/cloud.md#run-vector-indexes-and-approximate-searches).
- The tutorial's [vector index chapter](../tutorial/vector-indexes.md) explains the index options and the shape Spanner requires for an ANN query.

## Compare an approximate search with the exact one { #compare-an-approximate-search-with-the-exact-one }

How many true neighbors an ANN search returns depends on `spanner_num_leaves` in the index and `num_leaves_to_search` in the query: searching more leaves finds more neighbors and costs more. Searching at least as many leaves as the index has searches every leaf. Spanner's [vector index best practices](https://cloud.google.com/spanner/docs/vector-index-best-practices) give starting values.

The script seeds a table with random vectors, creates the index after loading the rows, because Spanner trains the index from the rows present when it is created, and prints the mean recall over a sample of queries for several values of `num_leaves_to_search`:

```python title="docs_src/how_to/vector_recall.py" hl_lines="41-52"
--8<-- "how_to/vector_recall.py"
```

On the emulator it prints:

```text
num_leaves_to_search=1: recall 1.00
num_leaves_to_search=5: recall 1.00
num_leaves_to_search=20: recall 1.00
```

Recall is 1.00 at every setting there, which says nothing about Cloud Spanner. On Cloud Spanner, the numbers depend on the data and the trained index, and recall grows with `num_leaves_to_search` until it reaches 1.00 when every leaf is searched.

How the script works:

- `embedding` is `NOT NULL`, so the index has no `WHERE embedding IS NOT NULL` filter and the queries need no `.where(Doc.embedding.is_not(None))`. On a nullable column, add that filter to both searches.
- The exact search reads every row. Both searches run on a read-only connection, so they take no locks.
- `docs_by_embedding.create(checkfirst=True)` skips the index when it already exists, so the script can run again.

## Tune with your own data { #tune-with-your-own-data }

1. Replace the random vectors with a sample of your embeddings, and the random queries with real queries from your application.
2. Run the comparison on a Cloud Spanner instance with the index built from your data.
3. Raise `num_leaves_to_search` until recall is good enough for your use. When even searching every leaf is too slow, change the index instead: more `spanner_num_leaves`, or `spanner_tree_depth=3` for large tables.

`pct_leaves_to_search`, a percentage of leaves, replaces `num_leaves_to_search` on Cloud Spanner for indexes that support it. The emulator rejects it, so keep `num_leaves_to_search` in code you also run there.

## Related { #related }

- [Vector search](../tutorial/vector-search.md)
- [Vector indexes](../tutorial/vector-indexes.md)
- [Vector index options](../reference/schema-options.md#vector-index-options)
- [Connect to Cloud Spanner](../advanced/cloud.md#run-vector-indexes-and-approximate-searches)
