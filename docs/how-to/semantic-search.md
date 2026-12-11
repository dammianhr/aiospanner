---
title: "Semantic search and RAG retrieval on Cloud Spanner with Python"
description: "Store text embeddings in Cloud Spanner and retrieve the closest chunks for a question, filtered by tenant, from async Python: the retrieval step of a RAG app."
---

# Semantic search and RAG retrieval

Retrieval-augmented generation (RAG) and semantic search share one step: embed a question, find the stored chunks of text whose embeddings are closest to it, and hand those chunks to the next stage, a page of results or the prompt of a language model. This recipe stores chunks with their embeddings in Cloud Spanner and retrieves the closest ones for one tenant, with `Vector` and `cosine_distance` from SQLAlchemy.

```python title="docs_src/how_to/semantic_search.py" hl_lines="26 44-46 67-75"
--8<-- "how_to/semantic_search.py"
```

The script needs the emulator and `DATABASE_URL` from [First steps](../tutorial/first-steps.md). It replaces the embedding model with `embed()`, which hashes words into buckets, so it runs without an API key and gives the same vectors every time. Its vectors capture shared words, not meaning: swap in your model before you judge the results.

## Run it { #run-it }

```bash
python docs_src/how_to/semantic_search.py
```

```text
acme: Reset your password from the account settings page
globex: Password resets are handled by your administrator
```

The same question gets the closest chunk of each tenant, because the query filters on `tenant`.

## Store the chunks with their embeddings { #store-the-chunks-with-their-embeddings }

A chunk is a row: the text, the columns you filter on, and the embedding in a `Vector(n)` column. `n` is the number of dimensions your embedding model returns, and a vector of another length fails when SQLAlchemy sends it. [Vector search](../tutorial/vector-search.md) describes the column type and how it binds lists and numpy arrays.

Compute the embedding in Python and set it when you add the row, as the script does. Embedding is a network call to your model provider, so the script computes every embedding before it opens the transaction.

## Retrieve the closest chunks { #retrieve-the-closest-chunks }

`retrieve()` orders the rows by `cosine_distance` between the stored embedding and the embedding of the question, and keeps the first `k`. A smaller distance means a closer chunk, so the order is ascending. Pass the chunks to your prompt or your results page.

Cosine distance is a common choice for text embeddings. If your model documents another measure, `euclidean_distance` and `dot_product` are in the same module; a dot product sorts descending.

## Filter by tenant or by metadata { #filter-by-tenant-or-by-metadata }

The `where(Chunk.tenant == tenant)` clause runs in the same statement as the distance, so one table serves every tenant and a query for one tenant returns only that tenant's chunks. Any column of the table can take part in the filter in the same way.

## Search a large table { #search-a-large-table }

This query is an exact K-nearest neighbors (KNN) search: it compares the question with every row that passes the filter. That is right for small tables and for filters that leave few rows. For a large table, create a vector index and run an approximate nearest neighbors (ANN) search instead, which trades a little recall for speed:

- [Vector indexes](../tutorial/vector-indexes.md) creates the index and runs the ANN query.
- [Measure vector recall](vector-recall.md) compares ANN with exact results to choose its settings.
- [Connect to Cloud Spanner](../advanced/cloud.md#run-vector-indexes-and-approximate-searches) lists the instance edition that vector indexes need.
