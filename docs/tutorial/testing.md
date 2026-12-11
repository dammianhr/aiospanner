---
title: "Test Cloud Spanner code with the emulator and pytest"
description: "Give every pytest test a fresh database on the Spanner emulator and run each test on both the native and the threaded backend."
---

# Test with the emulator

This page sets up pytest so that every test gets a fresh, empty database on the Spanner emulator, and runs each test on both backends:

```python title="docs_src/tutorial/testing/test_singers.py" hl_lines="12 27-36 55-59"
--8<-- "tutorial/testing/test_singers.py"
```

## Install and enable the plugin { #install-and-enable-the-plugin }

The fixtures come from a pytest plugin in `aiospanner.testing`. Install the `testing` extra, which adds `pytest` and `pytest-asyncio`:

```bash
pip install "aiospanner[testing]"
```

The plugin has no entry point, so installing it does not activate it. Enable it in the `conftest.py` at the root of your tests:

```python title="docs_src/tutorial/testing/conftest.py"
--8<-- "tutorial/testing/conftest.py"
```

pytest accepts `pytest_plugins` only in a top-level `conftest.py`, not in one deeper in the test tree.

## Configure pytest-asyncio { #configure-pytest-asyncio }

The plugin's fixtures are async and run on pytest-asyncio's session event loop. Add this to your `pyproject.toml`:

```toml
[tool.pytest.ini_options]
asyncio_mode = "auto"
asyncio_default_fixture_loop_scope = "session"
asyncio_default_test_loop_scope = "session"
```

- `asyncio_mode = "auto"` runs every `async def` test and fixture without a marker.
- The two loop scope settings run your fixtures and tests on the same session event loop as the plugin's fixtures.

The loop scope matters as soon as a fixture shares an engine between tests. An engine's Spanner client belongs to the event loop that opened it, and an asyncio client cannot move to another loop. With function-scoped loops, a test that uses a session-scoped engine fails with:

```text
RuntimeError: Task <Task pending ...> got Future <Task pending ...> attached to a different loop
```

## Run the tests { #run-the-tests }

Start the emulator as in [First steps](first-steps.md) and run pytest with `SPANNER_EMULATOR_HOST` set:

```bash
SPANNER_EMULATOR_HOST=localhost:9010 pytest docs_src/tutorial/testing -v
```

```text
docs_src/tutorial/testing/test_singers.py::test_add_singer[native] PASSED [ 20%]
docs_src/tutorial/testing/test_singers.py::test_add_singer[threaded] PASSED [ 40%]
docs_src/tutorial/testing/test_singers.py::test_starts_empty[native] PASSED [ 60%]
docs_src/tutorial/testing/test_singers.py::test_starts_empty[threaded] PASSED [ 80%]
docs_src/tutorial/testing/test_singers.py::test_schema_from_ddl PASSED   [100%]

============================== 5 passed in 0.48s ===============================
```

The tests do not need the `tutorial` database or `DATABASE_URL`: each one creates its own database.

## Mark emulator tests { #mark-emulator-tests }

```python title="docs_src/tutorial/testing/test_singers.py"
--8<-- "tutorial/testing/test_singers.py:12:12"
```

The plugin registers two markers and skips tests based on them:

| Marker | The test runs when | Otherwise |
|---|---|---|
| `integration` | `SPANNER_EMULATOR_HOST` is set | Skipped: `SPANNER_EMULATOR_HOST is not set` |
| `cloud` | pytest runs with `--run-cloud` | Skipped: `needs --run-cloud and a real Spanner instance` |

Without the emulator, the same command skips every test instead of failing:

```bash
pytest docs_src/tutorial/testing -q
```

```text
sssss                                                                    [100%]
=========================== short test summary info ============================
SKIPPED [5] docs_src/tutorial/testing/test_singers.py: SPANNER_EMULATOR_HOST is not set
5 skipped in 0.25s
```

`pytestmark = pytest.mark.integration` marks every test in the module. Use `@pytest.mark.integration` on single tests instead.

Mark tests that need a real Spanner instance, such as ones that check recall of a vector index, with `cloud`. They run only when you pass `--run-cloud`, which the plugin adds to pytest, and they use whatever database your test code connects to: the plugin creates databases only on the emulator.

!!! warning
    Tests marked `cloud` run against a real instance and can cost money or change data. Run them only against a database meant for tests.

## Get a fresh database per test { #get-a-fresh-database-per-test }

The plugin has three fixtures:

| Fixture | Scope | Gives you |
|---|---|---|
| `spanner_database_path` | Test | The path of a new, empty emulator database for this test |
| `spanner_pg_database_path` | Test | The same, for a [PostgreSQL-dialect](../advanced/postgresql.md) database |
| `spanner_database_factory` | Session | A `DatabaseFactory`: `await factory(ddl=(), dialect="googlesql")` creates a database, optionally with a schema, and returns its path; `await factory.drop(path)` drops it |

The path fixtures return an `aiospanner.DatabasePath`, as does the factory. Its string form is `projects/<project>/instances/<instance>/databases/<database>`, so it goes straight into an engine URL. The databases from the two path fixtures are dropped when their test ends; databases from `spanner_database_factory` are dropped when the test session ends.

### Run every test on both backends { #run-every-test-on-both-backends }

```python title="docs_src/tutorial/testing/test_singers.py"
--8<-- "tutorial/testing/test_singers.py:27:36"
```

The `engine` fixture builds an engine on the database from `spanner_database_path`, creates the tables and disposes the engine after the test. `params=["native", "threaded"]` runs each test that uses it twice, once per backend, through the `?backend=` URL option. [Backends](../advanced/backends.md) explains the difference.

Because every test gets its own database, tests do not see each other's rows:

```python title="docs_src/tutorial/testing/test_singers.py"
--8<-- "tutorial/testing/test_singers.py:39:51"
```

### Create a database with a schema { #create-a-database-with-a-schema }

`spanner_database_factory` takes DDL statements and applies them when it creates the database:

```python title="docs_src/tutorial/testing/test_singers.py"
--8<-- "tutorial/testing/test_singers.py:54:67"
```

Use it for a schema written in DDL rather than SQLAlchemy models, or for several databases in one test.

The emulator allows 100 databases per instance, one of several [differences from Cloud Spanner](../advanced/limitations.md#where-the-emulator-differs-from-cloud-spanner). If a fixture of yours creates a database for every test, drop it in the fixture's teardown with `await spanner_database_factory.drop(path)`, or a suite of more than about 100 such tests fails with `429 Too many databases for instance`.

## Create databases outside pytest { #create-databases-outside-pytest }

The functions behind the fixtures are in `aiospanner.testing`: `create_database(ddl=(), database=None, dialect="googlesql")` and `drop_database(path)`. [First steps](first-steps.md#create-the-tutorial-database) uses `create_database` to make the tutorial database. Both work only with the emulator and raise `ConfigurationError` when `SPANNER_EMULATOR_HOST` is not set. See the [testing reference](../reference/testing.md) for every parameter.

## Recap { #recap }

- Install the `testing` extra and enable the plugin with `pytest_plugins = ["aiospanner.testing.pytest_plugin"]` in the top-level `conftest.py`.
- Set pytest-asyncio's fixture and test loop scopes to `session`.
- Mark emulator tests `integration` and real-instance tests `cloud`; they skip without the emulator or `--run-cloud`.
- `spanner_database_path` gives each test an empty database; `spanner_database_factory` creates databases with a schema.
- Parametrize an engine fixture with `["native", "threaded"]` to test both backends.

That is the end of the tutorial. Before you deploy, read [Connect to Cloud Spanner](../advanced/cloud.md). The [Advanced User Guide](../advanced/index.md) continues with backends, engine options, request priority, the async DB-API and the limits of the dialect.
