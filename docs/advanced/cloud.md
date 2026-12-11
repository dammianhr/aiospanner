---
description: "Move from the Spanner emulator to Cloud Spanner: the environment, the resource name, the credentials and the differences that show up on a real instance."
---

# Connect to Cloud Spanner

Code that runs against the emulator runs against Cloud Spanner unchanged; what changes is configuration: the environment, the resource name and the credentials. This page walks through the move and the differences that show up on a real instance.

Before you start, you need a Google Cloud project with a Spanner instance and a database in it. aiospanner does not create instances or databases on Cloud Spanner; `aiospanner.testing` creates them on the emulator only. To create a database, see [Create and manage databases](https://cloud.google.com/spanner/docs/create-manage-databases), or run `gcloud spanner databases create my-database --instance=my-instance`.

## Point the client at Cloud Spanner { #point-the-client-at-cloud-spanner }

1. Unset the emulator variable in the environment that runs your code:

    ```bash
    unset SPANNER_EMULATOR_HOST
    ```

    While `SPANNER_EMULATOR_HOST` or `emulator_host` is set, aiospanner connects with anonymous credentials, so your real credentials are never sent to the emulator. The emulator has no authentication: never load real data into it.

    The Spanner client reads `SPANNER_EMULATOR_HOST` itself and, while it is set, connects to the emulator whatever the configuration says. aiospanner takes the variable as the default `emulator_host`, and raises `ConfigurationError` when the backend opens if the configuration names a different host or the variable is set but empty.

2. Put your resource name in the URL or the path:

    ```python
    path = "projects/my-project/instances/my-instance/databases/my-database"

    engine = create_async_engine(f"spanner+aiospanner:///{path}")
    db = Database.from_path(path)
    ```

3. Remove any `emulator_host` option from the URL, `connect_args` or `from_path`.

## Authenticate { #authenticate }

Without explicit credentials, the client uses [Application Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials):

- On your machine, run `gcloud auth application-default login` once.
- On Google Cloud (Cloud Run, GKE, Compute Engine), the client uses the service account attached to the workload.

Prefer the service account attached to the workload, or Workload Identity Federation outside Google Cloud, over service account key files. To pass credentials yourself, give a `google.auth` credentials object to the API you use; this example impersonates a service account without a key file:

```python
import google.auth
from google.auth import impersonated_credentials

source, _ = google.auth.default()
credentials = impersonated_credentials.Credentials(
    source_credentials=source,
    target_principal="spanner-app@my-project.iam.gserviceaccount.com",
    target_scopes=["https://www.googleapis.com/auth/spanner.data"],
)

engine = create_async_engine(url, connect_args={"credentials": credentials})
db = Database.from_path(path, credentials=credentials)
```

Never put credentials in the engine URL or its query string; the URL has no place for them, and it ends up in logs. `repr()` of a `DatabaseConfig` leaves out `credentials` and `client_options`, so a logged configuration or a traceback does not expose them.

When no credentials are found, `Database.open()`, or the first connection of an engine, raises `OperationalError` with the hint `set up Application Default Credentials or pass credentials in the configuration`. See [Errors](errors.md#operationalerror-not-an-abort) for the other authentication errors.

The identity also needs IAM permission on the database, such as the Cloud Spanner Database User role for reading and writing data; schema changes need more. Missing permission raises `ProgrammingError` with `PERMISSION_DENIED` in the message. See [Access control with IAM](https://cloud.google.com/spanner/docs/iam).

Check the connection at startup, so a configuration mistake fails there and not on the first request:

```python
async with Database.from_path(path) as db:
    await db.ping()
```

## Use a database role { #use-a-database-role }

With [fine-grained access control](https://cloud.google.com/spanner/docs/fgac-about), the identity acts through a database role that has privileges on specific tables and columns. Name the role in the configuration:

```python
engine = create_async_engine(f"spanner+aiospanner:///{path}?database_role=analyst")
db = Database.from_path(path, database_role="analyst")
```

Every request of that engine or `Database` then runs as the role. IAM and database roles are the access control; `read_only=True` is not, because the same credentials can still write through another connection. Give a read-only workload a role or IAM permissions that only read. A query on a table the role cannot read raises `ProgrammingError`. A property graph has no privilege of its own: a graph query needs `SELECT` on the tables the graph uses. Reflection reads `INFORMATION_SCHEMA.PROPERTY_GRAPHS`, which lists a graph only for a role that holds `spanner_info_reader` (`GRANT ROLE spanner_info_reader TO ROLE analyst`); under any other role autogenerate takes an existing graph for a missing one and proposes to create it. To act as two roles, create two engines; they get separate clients, because the role is part of the connection settings.

## Run vector indexes and approximate searches { #run-vector-indexes-and-approximate-searches }

On Cloud Spanner, vector indexes and approximate nearest neighbor searches need an Enterprise or Enterprise Plus edition instance; see [Find approximate nearest neighbors](https://cloud.google.com/spanner/docs/find-approximate-nearest-neighbors). Exact searches with `cosine_distance` and the other distance functions work on every edition.

Two things the emulator cannot tell you:

- **Recall.** How many true neighbors an approximate search returns depends on your data, the index's `num_leaves` and the search's `num_leaves_to_search`. Measure it on Cloud Spanner; [Measure vector recall](../how-to/vector-recall.md) shows how.
- **Index quality.** Spanner trains a vector index from the rows in the table when it creates the index. Load the data first, then create the index.

`pct_leaves_to_search` works on Cloud Spanner, for vector indexes that support it; the emulator rejects it.

## Expect different contention behavior { #expect-different-contention-behavior }

The emulator aborts one of two conflicting transactions at random. Cloud Spanner aborts by lock priority, and a retry run by `run_transaction` or `run_in_transaction` gets a higher priority than a new transaction; see [ADR-0002](../decisions/0002-retry-priority.md). Load-test contention on a real instance, and use [request tags and transaction tags](request-options.md) to find the transactions that conflict in Spanner's lock statistics.

## Related { #related }

- [Test with the emulator](../tutorial/testing.md)
- [Engine and pool options](engine-options.md)
- [Security policy](../security.md)
- [Errors](errors.md)
