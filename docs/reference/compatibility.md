---
description: "Which Python, SQLAlchemy, Spanner client and emulator versions aiospanner supports, what it implements and what Cloud Spanner requires."
---

# Versions and compatibility

Which versions of Python, SQLAlchemy, the Spanner client and the emulator aiospanner supports, and what it implements. Check this page before you upgrade a dependency.

aiospanner is experimental. Releases are published on [PyPI](https://pypi.org/project/aiospanner/). While the version is `0.x`, the API can change between minor releases.

## Supported versions { #supported-versions }

| Component | Supported | Notes |
|---|---|---|
| Python | 3.11 to 3.14 | CI runs the tests on 3.11, 3.12, 3.13 and 3.14 |
| SQLAlchemy | `sqlalchemy[asyncio]>=2.1.8,<2.2` | Installed with aiospanner |
| Spanner client | `google-cloud-spanner>=3.71,<4` | Installed with aiospanner |
| Spanner emulator | 1.5.60 | The version the tests run against; see below |
| Alembic, for migrations | `alembic>=1.18,<2` | The `alembic` extra installs it; the tests passed on 1.18.0 and 1.20.1, and CI runs the locked 1.20.1 |
| FastAPI, for `aiospanner.fastapi` and `examples/fastapi` | `fastapi>=0.162,<1` | The `fastapi` extra installs it |
| numpy, for `Vector` | `numpy>=2.0` | The `numpy` extra installs it |
| pytest and pytest-asyncio, for the plugin | `pytest>=9.2`, `pytest-asyncio>=1.4.1` | The `testing` extra installs them |

Newer minor versions of the emulator may work. The pinned image in `docker/compose.yml` is the one the tests and the [Tutorial](../tutorial/index.md) use, so use it when a result surprises you.

## What is implemented { #what-is-implemented }

--8<-- "README.md:status"

## Cloud Spanner requirements { #cloud-spanner-requirements }

- **Databases.** GoogleSQL and [PostgreSQL-dialect databases](../advanced/postgresql.md).
- **Vector search.** Vector indexes and approximate nearest neighbor searches need an Enterprise or Enterprise Plus edition instance. Exact searches work on every edition. See [Connect to Cloud Spanner](../advanced/cloud.md#run-vector-indexes-and-approximate-searches).
- **Spanner Graph.** Needs an Enterprise or Enterprise Plus edition instance and a GoogleSQL database. See [Graph schema](../tutorial/graph-schema.md) and [Limits and unsupported features](../advanced/limitations.md).
- **The emulator.** It differs from Cloud Spanner in places, such as staleness, statement hints and vector indexes. See [Limits and unsupported features](../advanced/limitations.md#where-the-emulator-differs-from-cloud-spanner).
