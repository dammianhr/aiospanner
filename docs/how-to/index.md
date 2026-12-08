# How-to recipes

Each recipe solves one task from start to finish. They assume you know the basics from the [tutorial](../tutorial/index.md).

- [Use aiospanner in other async applications](async-workloads.md): create and dispose the engine in Starlette, Litestar and aiohttp apps, a queue worker, a script, and processes that start their own event loop.
- [Measure vector recall](vector-recall.md): compare approximate and exact nearest neighbor searches to choose `num_leaves_to_search`.
- [Migrate from sqlalchemy-spanner](migrate-sqlalchemy-spanner.md): move a synchronous sqlalchemy-spanner application to the asyncio dialect.
