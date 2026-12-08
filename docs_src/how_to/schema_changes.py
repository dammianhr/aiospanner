import asyncio
import os

from sqlalchemy import String, insert, inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Album(Base):
    __tablename__ = "albums"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    title: Mapped[str] = mapped_column(String(200))
    label: Mapped[str | None] = mapped_column(String(100))  # added after the table existed


def column_names(sync_conn: Connection) -> set[str]:
    return {column["name"] for column in inspect(sync_conn).get_columns("albums")}


async def main() -> None:
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        # The table as an earlier version of the app created it, without `label`.
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS albums"
                    " (id INT64 NOT NULL, title STRING(200) NOT NULL) PRIMARY KEY (id)"
                )
            )

        # create_all skips a table that exists, so it never adds the new column.
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with engine.connect() as conn:
            columns = await conn.run_sync(column_names)

        if "label" not in columns:
            # Both statements are collected and applied as one schema change at commit.
            async with engine.begin() as conn:
                await conn.execute(text("ALTER TABLE albums ADD COLUMN label STRING(100)"))
                await conn.execute(text("CREATE INDEX albums_by_label ON albums (label)"))

        async with engine.connect() as conn:
            print(sorted(await conn.run_sync(column_names)))

        async with engine.begin() as conn:
            await conn.execute(
                insert(Album).prefix_with("OR UPDATE"),
                [{"id": 1, "title": "Time Out", "label": "Columbia"}],
            )
        async with engine.connect() as conn:
            print((await conn.execute(select(Album.title, Album.label))).all())
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
