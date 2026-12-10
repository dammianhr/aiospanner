# Alembic example

An Alembic project for a Cloud Spanner database, on the aiospanner dialect. It uses Alembic's async `env.py` template, so the same files work on the native and the threaded backend and on GoogleSQL and PostgreSQL-dialect databases. The [Migrations with Alembic](https://dammianhr.github.io/aiospanner/advanced/alembic/) page explains each part.

| File | What it shows |
|---|---|
| `alembic.ini` | the URL of the database and the script location; `%(here)s` makes it work from any directory |
| `env.py` | Alembic's async template: an `AsyncEngine` and `connection.run_sync`, `compare_type` and `compare_server_default` for autogenerate, `--sql` offline mode, and `DATABASE_URL` as an override of the ini file |
| `config.py` | the `Settings` that reads and checks `DATABASE_URL` with pydantic |
| `models.py` | the `MetaData` that autogenerate compares with the database: an interleaved table and an index |
| `script.py.mako` | the template of a new migration |
| `versions/0001_create_singers_and_albums.py` | `create_table` with `spanner_interleave_in`, and an index |
| `versions/0002_add_singer_country.py` | a data migration: add a nullable column, fill it, make it `NOT NULL`. The last step runs in `autocommit_block()` because Spanner cannot apply DDL after DML in one transaction |
| `run.py` | upgrades, adds a row between two revisions, checks that the migrations match `models.py` and downgrades, on both backends and both dialects |

## Run it against the emulator

`run.py` creates a database on the emulator for each backend and dialect and drops it at the end.

```bash
pip install "aiospanner[alembic]" pydantic
docker compose -f docker/compose.yml up -d
SPANNER_EMULATOR_HOST=localhost:9010 python examples/alembic/run.py
```

## Use it on your own database

Run the commands from this directory, with the database in `DATABASE_URL` (or in `sqlalchemy.url` of `alembic.ini`):

```bash
export DATABASE_URL="spanner+aiospanner:///projects/<p>/instances/<i>/databases/<d>"
alembic upgrade head
alembic downgrade base
alembic upgrade head --sql      # print the DDL instead of running it
alembic revision --autogenerate -m "describe the change"
```

Add `?dialect=postgresql` to the URL for a PostgreSQL-dialect database and `&backend=threaded` for the thread-pool backend. Authenticate with Application Default Credentials, or set `SPANNER_EMULATOR_HOST` to use the emulator.
