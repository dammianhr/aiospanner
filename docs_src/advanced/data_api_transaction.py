import asyncio
import os

from sqlalchemy.engine import make_url

from aiospanner import Database, Mutation, Statement, TransactionAbortedError


async def main() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    # The Database takes the resource name and the backend kind from the engine URL.
    async with Database.from_path(url.database, backend=url.query.get("backend", "native")) as db:
        await db.update_ddl(
            [
                "CREATE TABLE IF NOT EXISTS seats ("
                " concert STRING(50) NOT NULL, seat STRING(5) NOT NULL, holder STRING(100)"
                ") PRIMARY KEY (concert, seat)",
                "CREATE TABLE IF NOT EXISTS bookings ("
                " id STRING(20) NOT NULL, holder STRING(100) NOT NULL, seats INT64 NOT NULL"
                ") PRIMARY KEY (id)",
            ]
        )
        await db.delete_all("seats")
        await db.delete_all("bookings")
        seats = [("jazz-night", seat, None) for seat in ("A1", "A2", "A3")]
        await db.insert("seats", ["concert", "seat", "holder"], seats)

        retry_of: bytes | None = None
        while True:
            try:
                async with db.transaction(retry_of=retry_of) as txn:
                    free = await txn.execute_sql(
                        "SELECT seat FROM seats WHERE concert = @concert AND holder IS NULL"
                        " ORDER BY seat LIMIT 2",
                        {"concert": "jazz-night"},
                    )
                    hold = (
                        "UPDATE seats SET holder = @holder"
                        " WHERE concert = @concert AND seat = @seat"
                    )
                    counts = await txn.batch_update(
                        [
                            Statement(hold, {"holder": "Ella", "concert": "jazz-night", "seat": s})
                            for s in free.scalars()
                        ]
                    )
                    booking = ("b-1001", "Ella", sum(counts))
                    txn.buffer([Mutation.insert("bookings", ["id", "holder", "seats"], [booking])])
                break
            except TransactionAbortedError as error:
                retry_of = error.transaction_id

        held = await db.execute("SELECT seat FROM seats WHERE holder = 'Ella' ORDER BY seat")
        print(held.scalars())
        print((await db.execute("SELECT seats FROM bookings WHERE id = 'b-1001'")).scalar())


if __name__ == "__main__":
    asyncio.run(main())
