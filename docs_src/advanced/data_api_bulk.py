import asyncio
import os

from sqlalchemy.engine import make_url

from aiospanner import BatchLimits, Database, IntegrityError, Mutation


async def main() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    # The Database takes the resource name and the backend kind from the engine URL.
    async with Database.from_path(url.database, backend=url.query.get("backend", "native")) as db:
        await db.update_ddl(
            [
                "CREATE TABLE IF NOT EXISTS tracks ("
                " id INT64 NOT NULL, title STRING(200) NOT NULL, plays INT64 NOT NULL"
                ") PRIMARY KEY (id)",
                "CREATE INDEX IF NOT EXISTS tracks_by_title ON tracks (title)",
            ]
        )
        await db.execute_partitioned_dml("DELETE FROM tracks WHERE TRUE")

        columns = ["id", "title", "plays"]
        rows = [(number, f"Track {number:04}", 0) for number in range(1, 5001)]
        limits = BatchLimits(index_mutations_per_row=1, max_rows=2000)
        result = await db.insert("tracks", columns, rows, limits=limits, concurrency=2)
        print(result.rows, result.commits)

        # Track 5000 exists, so the third commit fails after two were applied.
        more = [(5001, "Track 5001", 0), (5002, "Track 5002", 0), (5000, "Track 5000", 0)]
        try:
            await db.insert("tracks", columns, more, limits=BatchLimits(max_rows=1))
        except IntegrityError as error:
            partial = error.partial_result
            if partial is not None:
                print(f"{partial.rows} rows were written in {partial.commits} commits")

        deleted = await db.delete("tracks", [(5001,), (5002,)])
        print(deleted.rows)

        updated = await db.execute_partitioned_dml(
            "UPDATE tracks SET plays = 1 WHERE id <= @last", {"last": 100}
        )
        print(updated)

        groups = [
            [Mutation.insert_or_update("tracks", columns, [(6001, "Bonus 1", 0)])],
            [Mutation.insert_or_update("tracks", columns, [(6002, "Bonus 2", 0)])],
        ]
        results = await db.batch_write(groups)
        print(sorted(index for result in results for index in result.indexes))


if __name__ == "__main__":
    asyncio.run(main())
