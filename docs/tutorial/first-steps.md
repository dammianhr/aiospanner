---
description: "Start the Cloud Spanner emulator and run your first async SQLAlchemy query against it from Python."
---

# First steps

By the end of this page the Spanner emulator runs on your machine, it holds a `tutorial` database, and a SQLAlchemy engine runs a query against it:

```python title="docs_src/tutorial/first_steps.py" hl_lines="9 11-13"
--8<-- "tutorial/first_steps.py"
```

## Start the emulator { #start-the-emulator }

The [Spanner emulator](https://cloud.google.com/spanner/docs/emulator) is a local, in-memory Spanner that needs no Google Cloud project. Start it with Docker:

```bash
docker run -d -p 127.0.0.1:9010:9010 -p 127.0.0.1:9020:9020 gcr.io/cloud-spanner-emulator/emulator
```

From a checkout of aiospanner, this starts the emulator version the tests use instead:

```bash
docker compose -f docker/compose.yml up -d
```

Port 9010 serves gRPC, which aiospanner uses. Tell aiospanner where the emulator is in every terminal where you run the examples:

```bash
export SPANNER_EMULATOR_HOST=localhost:9010
```

With `SPANNER_EMULATOR_HOST` set, the client connects to the emulator without credentials. Without it, the client connects to Cloud Spanner.

!!! warning "Never point the tutorial at a real database"
    The tutorial scripts delete every row of the tables they use, and the data API chapter deletes whole tables' worth of rows with partitioned DML. Run them only against the emulator.

## Create the tutorial database { #create-the-tutorial-database }

The emulator starts empty. This script creates the `tutorial` database in the instance `aiospanner-test` of the project `aiospanner-test`, creating the instance first if needed:

```python title="docs_src/tutorial/create_database.py" hl_lines="10"
--8<-- "tutorial/create_database.py"
```

Run it once:

```bash
python docs_src/tutorial/create_database.py
```

```text
Created projects/aiospanner-test/instances/aiospanner-test/databases/tutorial
```

Running it again is harmless. The emulator raises `google.api_core.exceptions.AlreadyExists` for a database that exists, and the script catches it:

```text
The tutorial database already exists
```

`create_database` comes from `aiospanner.testing`, the helpers for the emulator. It works only with the emulator: without `SPANNER_EMULATOR_HOST` it raises `aiospanner.ConfigurationError: SPANNER_EMULATOR_HOST is not set`.

!!! note "The emulator keeps data in memory"
    Stopping or restarting the emulator container deletes every database. If a script fails with `404 Instance not found` or `404 Database not found`, run `create_database.py` again.

## Point the scripts at the database { #point-the-scripts-at-the-database }

Every script in the tutorial reads its database URL from `DATABASE_URL`:

```bash
export DATABASE_URL=spanner+aiospanner:///projects/aiospanner-test/instances/aiospanner-test/databases/tutorial
```

The URL has three parts:

- `spanner+aiospanner://` selects the aiospanner dialect for SQLAlchemy.
- The host is empty, so three slashes follow the scheme. The client finds Spanner itself: the emulator from `SPANNER_EMULATOR_HOST`, or Cloud Spanner.
- The path is the full resource name of the database: `projects/<project>/instances/<instance>/databases/<database>`.

The URL also takes a few query options, such as `?backend=threaded` to run the synchronous Spanner client in a thread pool instead of the asyncio client. [Backends](../advanced/backends.md) explains the choice; the tutorial works on both.

## Run a first query { #run-a-first-query }

Run the script from the top of this page:

```bash
python docs_src/tutorial/first_steps.py
```

```text
Hello from Spanner
```

What each part does:

```python title="docs_src/tutorial/first_steps.py" hl_lines="2 4-5 8"
--8<-- "tutorial/first_steps.py:8:15"
```

- `create_async_engine` builds an engine from the URL. It does not connect yet; the first statement does.
- `engine.connect()` checks out a connection, and `conn.execute()` runs the query. The connection is in a read-write transaction, which it rolls back when the block ends because nothing committed. [Read-only and stale reads](reads.md) shows how to read without one.
- `engine.dispose()` closes the Spanner client. Call it before your program exits, in a `finally` block so it runs on errors too.

## When it does not work { #when-it-does-not-work }

| What you see | Cause | What to do |
|---|---|---|
| `OperationalError` ... `503 failed to connect to all addresses` after about 30 seconds | The emulator is not running, or `SPANNER_EMULATOR_HOST` names the wrong port | Start the emulator and check `SPANNER_EMULATOR_HOST=localhost:9010` |
| `ProgrammingError` ... `404 Database not found` | The database does not exist, or the emulator restarted | Run `create_database.py` |
| `ConfigurationError: SPANNER_EMULATOR_HOST is not set` | The variable is not exported in this terminal | `export SPANNER_EMULATOR_HOST=localhost:9010` |
| `KeyError: 'DATABASE_URL'` | The variable is not exported in this terminal | Export `DATABASE_URL` as shown above |

To connect to Cloud Spanner instead of the emulator, see [Connect to Cloud Spanner](../advanced/cloud.md).

## Recap { #recap }

- The emulator runs Spanner locally; `SPANNER_EMULATOR_HOST=localhost:9010` sends the client to it.
- `aiospanner.testing.create_database` creates databases on the emulator only.
- Engine URLs are `spanner+aiospanner:///projects/<project>/instances/<instance>/databases/<database>`.
- Dispose the engine in a `finally` block.

Next: [Models and tables](models.md).
