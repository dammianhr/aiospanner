import asyncio
import contextlib
import datetime as dt
import os
import uuid

from sqlalchemy.engine import make_url

from aiospanner import BatchLimits, Database, ReadWriteTransaction

SONGS = ["Feeling Good", "Sinnerman", "Strange Fruit", "Summertime", "Pata Pata"]
START = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


async def rename_song(txn: ReadWriteTransaction) -> int:
    return await txn.execute_update(
        "UPDATE plays SET song = @new WHERE song = @old",
        {"new": "Sinner Man", "old": "Sinnerman"},
    )


async def main() -> None:
    url = make_url(os.environ["DATABASE_URL"])
    db = Database.from_path(url.database, backend=url.query.get("backend", "native"))
    async with db:
        await db.update_ddl(
            [
                """CREATE TABLE IF NOT EXISTS plays (
                    id UUID NOT NULL,
                    song STRING(200) NOT NULL,
                    played_at TIMESTAMP NOT NULL
                ) PRIMARY KEY (id)""",
                "CREATE INDEX IF NOT EXISTS plays_by_song ON plays (song)",
            ]
        )
        await db.execute_partitioned_dml("DELETE FROM plays WHERE TRUE")

        columns = ["id", "song", "played_at"]
        rows = [
            (uuid.uuid4(), SONGS[n % len(SONGS)], START + dt.timedelta(minutes=n))
            for n in range(30_000)
        ]

        try:
            await db.insert("plays", columns, rows, atomic=True)
        except ValueError as error:
            print("atomic=True:", error)

        result = await db.insert(
            "plays", columns, rows, limits=BatchLimits(index_mutations_per_row=1)
        )
        print(f"Inserted {result.rows} rows in {result.commits} commits")

        renamed = await db.run_in_transaction(rename_song)
        print("Renamed plays:", renamed)

        total = await db.execute("SELECT COUNT(*) FROM plays")
        print("Plays:", total.scalar())

        query = "SELECT song, COUNT(*) AS plays FROM plays GROUP BY song ORDER BY song"
        async with contextlib.aclosing(db.stream(query)) as songs:
            async for song, plays in songs:
                print(f"  {song}: {plays}")

        cutoff = START + dt.timedelta(days=7)
        deleted = await db.execute_partitioned_dml(
            "DELETE FROM plays WHERE played_at < @cutoff", {"cutoff": cutoff}
        )
        print("Deleted at least", deleted, "plays older than a week")


if __name__ == "__main__":
    asyncio.run(main())
