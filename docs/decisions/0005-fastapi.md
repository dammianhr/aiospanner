---
description: "ADR-0005: why aiospanner ships a small FastAPI integration made of a lifespan, session dependencies and error handlers."
---

# ADR-0005: A small FastAPI integration: lifespan, dependencies and error handlers

## Status

Accepted

## Date

2026-12-09

## Context

[ADR-0001](0001-architecture.md) deferred the FastAPI integration until there was a pattern worth packaging. `examples/fastapi` is that pattern, and it was copied in full by every app that wanted it: the lifespan that opens a `Database` and an `AsyncEngine` over one Spanner client, the dependencies that give each request a session, and the exception handlers that turn database errors into HTTP status codes. The example's tests cover each part on both backends, and cloud tests run it on Cloud Spanner.

What is the same in every app belongs in the library. What differs does not: settings, tables, routes and the response bodies of the app's own errors.

## Decision

1. **A subpackage, `aiospanner.fastapi`, behind the `fastapi` extra.** It imports FastAPI when it loads and raises an `ImportError` that names the extra when FastAPI is missing. No other module imports it, so the core still imports without the extra, as with `aiospanner.alembic`.
2. **Three parts, each usable alone.**
    - `spanner_resources(app, path, ...)` is an async context manager that opens a `Database`, creates an `AsyncEngine` that uses the backend of that `Database`, and stores a `SpannerResources` (`database`, `engine`, `sessions`, `readers`) on `app.state`. It disposes the engine before it closes the database, whatever fails. `spanner_lifespan(path, ...)` wraps it as a lifespan for an app that opens nothing else.
    - `Session`, `Reader`, `Spanner` and `Resources` are `Annotated[..., Depends(...)]` aliases. `Session` is a read-write `AsyncSession` for the request, `Reader` a read-only one, `Spanner` the `Database` of the data API, and `Resources` everything, for code that needs the session factories, such as `run_transaction`.
    - `register_error_handlers(app)` registers handlers for `DBAPIError`, `aiospanner.Error` and the pool's `TimeoutError`. `map_database_error(error)` is the same decision as a pure function that returns a `DatabaseHttpError`.
3. **The error mapping.** `IntegrityError` is 409, `DataError` 422 and `OperationalError` 503 with `Retry-After` taken from the abort delay. A data API mutation of a row that does not exist (Spanner's `NotFound`, other than a missing database, instance or session) is 404. A missing database or instance and a denied permission are 500. A `ProgrammingError` is 500 by default and logged at ERROR: Spanner reports a mistake in a statement, a missing table or column and a value it rejected as the same `InvalidArgument`, and the library cannot tell which, so a deploy that skipped a migration must not look like a client error. An app whose statements are fixed passes `programming_error_status=400` to `register_error_handlers`, as `examples/fastapi` does. The pool timeout is 503. The 503 of an `OperationalError` is logged at WARNING, and at ERROR when the cause is `Unauthenticated`, because retrying does not fix it. The response never carries Spanner's message, which names tables and columns; the logged cases carry the traceback on the `aiospanner.fastapi` logger. A handler for a narrower class that the app registers wins, because FastAPI picks the most specific class.
4. **One database by default, more by name.** The resources live under `app.state.spanner`, and `spanner_lifespan` also yields them as lifespan state so that a mounted sub-app finds them. `state_name` gives each of several databases its own attribute, and `spanner_dependencies(state_name)` builds the dependencies for it. Reusing a name raises a `ValueError`. There is no registry and no global.
5. **What it leaves out.** Settings from the environment, creating tables, routes, middleware and health checks stay in the app. The package reads no environment variable, so it adds no dependency such as `pydantic-settings`. The `connect_args` of the engine are refused, because the engine receives the backend of the `Database`: Spanner options go through `database_options`.
6. **Supported combinations.** Both backends and both dialects, tested on the emulator, and on Cloud Spanner through the example.
7. **Stability.** Everything exported from `aiospanner.fastapi` is public. While the version is `0.x` the status codes and the names can change between minor releases, as the rest of the API can; the changelog says when they do.

## Consequences

- An app gets the pattern in a few lines instead of copying about a hundred. `examples/fastapi` imports the package, and its tests cover both the package and the app.
- The mapping of errors to status codes is now a contract. An app that needs another status for one error registers its own handler for that class.
- The default of 500 for a `ProgrammingError` costs an app with fixed statements one argument to get its 400, and keeps a schema that drifted from the code visible in the 5xx metrics.
- A second database is explicit and costs one `state_name`. An app with several databases that wants fewer lines writes its own wrapper over `spanner_dependencies`.
- Each ASGI worker process opens its own client, because the resources are created in the lifespan. aiospanner keeps one Spanner client per event loop, and creating them in the lifespan keeps their life on the loop of the server.

## Alternatives considered

- **Keep only the example.** Costs nothing to maintain, but every app copies and drifts from the mapping, and the example's tests do not cover the copies.
- **A settings class and routes.** `pydantic-settings` would come back as a dependency and the package would decide how an app is configured. The example keeps its own small settings class.
- **Middleware that opens a session.** A middleware cannot give a route a typed session and runs for routes that do not need one. A dependency does both.
- **A registry of named databases.** More surface than one `state_name` and a dependency factory, for a case most apps do not have.
