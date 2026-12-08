import argparse
import asyncio
import os
import sys
import uuid
from collections.abc import Sequence

from sqlalchemy import String, insert, select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Singer(Base):
    __tablename__ = "singers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100))


async def main(argv: Sequence[str] = ()) -> None:
    parser = argparse.ArgumentParser(description="Add singers to the catalog.")
    parser.add_argument("names", nargs="*", default=["Ella Fitzgerald", "Nina Simone"])
    args = parser.parse_args(argv)

    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        # The id is derived from the name, so running the script twice adds nothing new.
        rows = [{"id": uuid.uuid5(uuid.NAMESPACE_URL, name), "name": name} for name in args.names]
        async with engine.begin() as conn:
            await conn.execute(insert(Singer).prefix_with("OR UPDATE"), rows)

        async with engine.connect() as conn:
            print((await conn.scalars(select(Singer.name).order_by(Singer.name))).all())
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
