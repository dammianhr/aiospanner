---
description: "Recipes for aiospanner that each solve one task, from using other async frameworks to changing a schema, migrating libraries and semantic search."
---

# How-to recipes

Each recipe solves one task from start to finish. They assume you know the basics from the [tutorial](../tutorial/index.md).

- [Use aiospanner in other async applications](async-workloads.md): create and dispose the engine in Starlette, Litestar and aiohttp apps, a queue worker, a script, and processes that start their own event loop.
- [Semantic search and RAG retrieval](semantic-search.md): store text embeddings and retrieve the closest chunks for a question, filtered by tenant.
- [Measure vector recall](vector-recall.md): compare approximate and exact nearest neighbor searches to choose `num_leaves_to_search`.
- [Migrate from sqlalchemy-spanner](migrate-sqlalchemy-spanner.md): move a synchronous sqlalchemy-spanner application to the asyncio dialect.
- [Apply schema changes](schema-changes.md): add a column and an index to a table that holds data, with and without SQLAlchemy.
- [Migrate from the google-cloud-spanner client](migrate-google-cloud-spanner.md): replace the calls of the synchronous client with the data API, and see which ones have no counterpart.
- [Troubleshoot an error](troubleshooting.md): find the page that explains the error you see.
