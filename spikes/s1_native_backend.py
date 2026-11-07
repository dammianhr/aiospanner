"""Spike 1: validate the native AsyncClient against the Spanner emulator.

Throwaway code. Each check prints OK/FAIL with details so the findings can be
recorded in docs/decisions/0001-architecture.md.
"""

from __future__ import annotations

import asyncio
import os
import traceback
import uuid

os.environ.setdefault("SPANNER_EMULATOR_HOST", "localhost:19010")

from google.api_core import exceptions as gexc  # noqa: E402
from google.cloud.spanner_v1 import AsyncClient, JsonObject, param_types  # noqa: E402
from google.cloud.spanner_v1._async.database_sessions_manager import (  # noqa: E402
    TransactionType,
)

PROJECT = "spike-project"
INSTANCE = "spike-instance"
DATABASE = f"db{uuid.uuid4().hex[:8]}"

RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'OK' if ok else 'FAIL'}] {name}: {detail}")


async def check(name: str, coro):
    try:
        value = await coro
        record(name, True, repr(value)[:300])
        return value
    except Exception as exc:  # noqa: BLE001 - spike: report every failure
        record(name, False, f"{type(exc).__name__}: {str(exc)[:300]}")
        return None


async def main() -> None:
    client = AsyncClient(project=PROJECT)
    config_name = f"projects/{PROJECT}/instanceConfigs/emulator-config"
    instance = client.instance(INSTANCE, configuration_name=config_name, node_count=1)
    if not await instance.exists():
        op = await instance.create()
        await op.result()

    ddl = [
        """CREATE TABLE items (
            id INT64 NOT NULL,
            uid UUID,
            name STRING(MAX),
            price NUMERIC,
            meta JSON,
            active BOOL,
            created_at TIMESTAMP OPTIONS (allow_commit_timestamp = true),
            embedding ARRAY<FLOAT32>(vector_length=>3),
            embedding64 ARRAY<FLOAT64>(vector_length=>3),
        ) PRIMARY KEY (id)""",
    ]
    database = await instance.database(DATABASE, ddl_statements=ddl)
    await check("create database with UUID/JSON/NUMERIC/FLOAT32 vector columns",
                _create(database))

    # DDL variants through update_ddl.
    await check("update_ddl: secondary index STORING",
                _ddl(database, "CREATE INDEX items_by_name ON items(name) STORING (price)"))
    await check("update_ddl: NULL_FILTERED index",
                _ddl(database, "CREATE NULL_FILTERED INDEX items_nf ON items(name)"))
    await check("update_ddl: bit_reversed_positive sequence",
                _ddl(database, "CREATE SEQUENCE seq_items OPTIONS (sequence_kind = 'bit_reversed_positive')"))
    await check("update_ddl: CREATE VECTOR INDEX",
                _ddl(database, "CREATE VECTOR INDEX items_vec ON items(embedding) "
                               "WHERE embedding IS NOT NULL OPTIONS (distance_type = 'COSINE')"))
    await check("update_ddl: interleaved child table + row deletion policy",
                _ddl(database, """CREATE TABLE item_events (
                        id INT64 NOT NULL, event_id INT64 NOT NULL, at TIMESTAMP NOT NULL
                    ) PRIMARY KEY (id, event_id),
                    INTERLEAVE IN PARENT items ON DELETE CASCADE,
                    ROW DELETION POLICY (OLDER_THAN(at, INTERVAL 30 DAY))"""))

    # run_in_transaction with typed params and THEN RETURN through execute_sql.
    async def insert_returning(txn):
        rows = await txn.execute_sql(
            "INSERT INTO items (id, uid, name, price, meta, active, created_at, embedding) "
            "VALUES (@id, @uid, @name, @price, @meta, @active, PENDING_COMMIT_TIMESTAMP(), @emb) "
            "THEN RETURN id, uid, name",
            params={"id": 1, "uid": uuid.uuid4(), "name": "a", "price": __import__("decimal").Decimal("1.50"),
                    "meta": JsonObject({"k": 1}), "active": True, "emb": [1.0, 0.0, 0.0]},
            param_types={"id": param_types.INT64, "uid": param_types.UUID, "name": param_types.STRING,
                         "price": param_types.NUMERIC, "meta": param_types.JSON, "active": param_types.BOOL,
                         "emb": param_types.Array(param_types.FLOAT32)},
        )
        return [list(r) async for r in rows]

    await check("run_in_transaction + INSERT THEN RETURN via execute_sql",
                database.run_in_transaction(insert_returning))

    # Interactive transaction through the public sessions manager.
    async def interactive():
        sm = database.sessions_manager
        session = await sm.get_session(TransactionType.READ_WRITE)
        try:
            txn = session.transaction()
            n = await txn.execute_update(
                "INSERT INTO items (id, name, embedding) VALUES (@id, @name, @emb)",
                params={"id": 2, "name": "b", "emb": [0.0, 1.0, 0.0]},
                param_types={"id": param_types.INT64, "name": param_types.STRING,
                             "emb": param_types.Array(param_types.FLOAT32)},
            )
            rows = await txn.execute_sql("SELECT COUNT(*) FROM items")
            count = [r async for r in rows]
            batch = await txn.batch_update([
                ("INSERT INTO items (id, name) VALUES (@id, @n)", {"id": 3, "n": "c"},
                 {"id": param_types.INT64, "n": param_types.STRING}),
                ("INSERT INTO items (id, name) VALUES (@id, @n)", {"id": 4, "n": "d"},
                 {"id": param_types.INT64, "n": param_types.STRING}),
            ])
            await txn.commit()
            return {"update_count": n, "read_your_writes": count, "batch": batch}
        finally:
            await sm.put_session(session)

    await check("interactive txn: execute_update, read-your-writes, batch_update, commit",
                interactive())

    # Snapshot read: Python types returned and metadata.
    async def read_types():
        async with database.snapshot() as snap:
            rs = await snap.execute_sql(
                "SELECT id, uid, price, meta, active, created_at, embedding FROM items WHERE id = 1")
            rows = [r async for r in rs]
            fields = [(f.name, f.type_.code.name) for f in rs.fields]
            return {"fields": fields, "types": [type(v).__name__ for v in rows[0]], "row": rows[0]}

    await check("snapshot query: field metadata and Python types", read_types())

    # Mutations: batch insert_or_update and mutation groups (BatchWrite).
    async def mutations():
        async with database.batch() as batch:
            batch.insert_or_update("items", columns=("id", "name"),
                                   values=[(10 + i, f"m{i}") for i in range(5)])
        async with database.mutation_groups() as groups:
            for i in range(3):
                g = groups.group()
                g.insert_or_update("items", columns=("id", "name"), values=[(100 + i, f"g{i}")])
            responses = await groups.batch_write()
            out = [r async for r in responses] if hasattr(responses, "__aiter__") else list(responses)
        return {"groups_responses": len(out)}

    await check("batch insert_or_update + mutation_groups.batch_write", mutations())

    await check("execute_partitioned_dml",
                database.execute_partitioned_dml("UPDATE items SET active = FALSE WHERE active IS NULL"))

    # KNN with a typed vector parameter.
    async def knn():
        async with database.snapshot() as snap:
            rs = await snap.execute_sql(
                "SELECT id, COSINE_DISTANCE(embedding, @q) AS d FROM items "
                "WHERE embedding IS NOT NULL ORDER BY d LIMIT 5",
                params={"q": [1.0, 0.1, 0.0]},
                param_types={"q": param_types.Array(param_types.FLOAT32)})
            return [list(r) async for r in rs]

    await check("KNN COSINE_DISTANCE with ARRAY<FLOAT32> param", knn())

    async def ann():
        async with database.snapshot() as snap:
            rs = await snap.execute_sql(
                "SELECT id FROM items WHERE embedding IS NOT NULL "
                "ORDER BY APPROX_COSINE_DISTANCE(embedding, @q, options => JSON '{\"num_leaves_to_search\": 1}') LIMIT 5",
                params={"q": [1.0, 0.1, 0.0]},
                param_types={"q": param_types.Array(param_types.FLOAT32)})
            return [list(r) async for r in rs]

    await check("ANN APPROX_COSINE_DISTANCE on the emulator", ann())

    # Abort behaviour: two interleaved read-write transactions on the same row.
    async def aborts():
        sm = database.sessions_manager
        s1 = await sm.get_session(TransactionType.READ_WRITE)
        s2 = await sm.get_session(TransactionType.READ_WRITE)
        t1, t2 = s1.transaction(), s2.transaction()
        outcome = {}
        try:
            await t1.execute_update("UPDATE items SET name = 'x1' WHERE id = 1")
            try:
                await t2.execute_update("UPDATE items SET name = 'x2' WHERE id = 1")
                outcome["t2_update"] = "ok"
            except Exception as exc:  # noqa: BLE001
                outcome["t2_update"] = type(exc).__name__
            try:
                await t1.commit()
                outcome["t1_commit"] = "ok"
            except Exception as exc:  # noqa: BLE001
                outcome["t1_commit"] = type(exc).__name__
            try:
                await t2.commit()
                outcome["t2_commit"] = "ok"
            except Exception as exc:  # noqa: BLE001
                outcome["t2_commit"] = type(exc).__name__
        finally:
            await sm.put_session(s1)
            await sm.put_session(s2)
        outcome["aborted_cls"] = gexc.Aborted.__mro__[1].__name__
        return outcome

    await check("abort behaviour with two concurrent read-write transactions", aborts())

    # DDL in a read-write transaction must fail: confirm the error type.
    async def ddl_in_txn(txn):
        await txn.execute_update("CREATE TABLE nope (id INT64) PRIMARY KEY (id)")

    await check("DDL through execute_update (expected to fail)", database.run_in_transaction(ddl_in_txn))

    await database.drop()
    print("\nSUMMARY")
    for name, ok, _ in RESULTS:
        print(f"  {'OK  ' if ok else 'FAIL'} {name}")


async def _create(database):
    if not await database.exists():
        op = await database.create()
        await op.result()
    return database.name


async def _ddl(database, stmt: str):
    op = await database.update_ddl([stmt])
    await op.result()
    return "applied"


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
