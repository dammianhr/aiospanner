# Security policy

## Supported versions

aiospanner is experimental: its version is `0.x`. Security fixes go into the next release only; older releases are not patched.

| Version | Supported |
|---|---|
| Latest release on PyPI | Yes |
| Any earlier release | No |

## Report a vulnerability

Do not open a public issue, pull request or discussion for a vulnerability.

Report it privately through GitHub: open the repository's **Security** tab and choose **Report a vulnerability**. See [Privately reporting a security vulnerability](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability).

Include:

- The aiospanner version or commit, the Python, SQLAlchemy and `google-cloud-spanner` versions, and the backend (`native` or `threaded`).
- The smallest code that shows the problem, and what an attacker controls in it.
- What happens and what you expected, for example the SQL the dialect rendered.

Test against the [Spanner emulator](https://cloud.google.com/spanner/docs/emulator), never against a database you do not own.

The maintainers aim to acknowledge a report within 7 days and to agree on a disclosure date with you once a fix is ready. Reporters are credited in the advisory unless they ask not to be.

## Scope

In scope: code in this repository, in particular

- SQL generation: string, bytes and JSON literals, identifier quoting, parameter names, hints and DDL.
- The DB-API: statement classification and routing, and the read-only and autocommit modes.
- Connection handling: credentials, the `SPANNER_EMULATOR_HOST` checks and the backend registry.
- The test helpers in `aiospanner.testing`.
- The CI, release and docs workflows.

Out of scope, report them upstream instead:

- Bugs in [`google-cloud-spanner`](https://github.com/googleapis/google-cloud-python), [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy/security) or the Spanner service.
- The Spanner emulator, which is a test tool without authentication.
- Applications that pass untrusted input to the raw SQL APIs listed below.

## Using aiospanner safely

### Values and identifiers

The dialect binds every value as a query parameter: `@name` on GoogleSQL databases and `$1`, `$2`... on PostgreSQL-dialect ones. Offline SQL and `literal_binds` render literals with the escapes of the database's dialect, and identifiers are quoted when needed (backticks on GoogleSQL, double quotes on PostgreSQL), so a value or a name cannot end its own quotes.

These APIs take SQL as written. Never build their text from untrusted input with f-strings, `%` or `+`; pass values as parameters instead:

- `sqlalchemy.text()`, `literal_column()` and `Select.with_hint()`.
- `aiospanner.sqlalchemy.statement_hint()`.
- `Database.execute()`, `Database.stream()`, `Database.execute_partitioned_dml()` and `Database.update_ddl()`.
- `execute_sql()`, `execute_update()` and `batch_update()` of the transactions that `Database.transaction()`, `Database.run_in_transaction()` and `Database.snapshot()` give you.
- `cursor.execute()` and `cursor.executemany()` of the DB-API.

```python
# Wrong: the value becomes part of the SQL.
await db.execute(f"SELECT * FROM singers WHERE name = '{name}'")

# Right: the value travels as a parameter.
await db.execute("SELECT * FROM singers WHERE name = @name", {"name": name})
```

Parameters cannot hold table or column names. When a name comes from a user, check it against a fixed list of allowed names before you use it.

### Access control

Spanner authorizes requests with [IAM](https://cloud.google.com/spanner/docs/iam) and, if you set `database_role`, [fine-grained access control](https://cloud.google.com/spanner/docs/fgac-about). Grant the service account or role only what the application needs; a role that only reads cannot write, whatever the client does.

`read_only=True` picks a Spanner read-only transaction, which takes no locks. aiospanner rejects DML and DDL on such a connection to catch mistakes, but this is not an access control: the same credentials can still write through another connection.

### Credentials

aiospanner uses [Application Default Credentials](https://cloud.google.com/docs/authentication/application-default-credentials) unless you pass `credentials`. It does not log credentials, and `repr()` of a `DatabaseConfig` leaves out `credentials` and `client_options`.

- The connection URL has no place for secrets. Pass credentials in `connect_args={"credentials": ...}`, not in the URL or its query string.
- Prefer attached service accounts or Workload Identity Federation over service account key files.

### The emulator

When `SPANNER_EMULATOR_HOST` or `emulator_host` is set, aiospanner connects with anonymous credentials, so your real credentials are never sent to the emulator. It refuses to open a connection when the variable and the configuration disagree, because `google-cloud-spanner` reads the variable itself and would send the requests somewhere else.

The emulator has no authentication and keeps data in memory. `docker/compose.yml` publishes its ports on `127.0.0.1` only; keep it that way, and never load real data into it.

`create_database()` and `drop_database()` in `aiospanner.testing` always use anonymous credentials, so they cannot change a Cloud Spanner database. Tests marked `cloud` run only with `--run-cloud`.

## Release integrity

- Packages are published from GitHub Actions with [trusted publishing](https://docs.pypi.org/trusted-publishers/); no API token is stored. Pushes to `develop` go to TestPyPI. A push to `main` goes to PyPI only when its version has a dated changelog section and no tag, and after a maintainer approves the `pypi` environment; the workflow then creates the tag and the release.
- Workflows pin every action to a commit SHA, run with read-only `contents` permission and do not keep the checkout token.
- Only three jobs get `id-token: write`: the two publish jobs, for trusted publishing, and the docs Deploy job, which also gets `pages: write` and runs only on `main`, after a release, when the repository variable `PAGES_DEPLOY` is `true`.
- One job gets `contents: write`: the one that creates the tag and the release, after the upload to PyPI. The tag ruleset keeps tags from being moved or deleted.
- `uv.lock` pins the development and CI environment.
