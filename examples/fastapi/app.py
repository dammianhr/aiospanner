"""A small FastAPI app on the aiospanner SQLAlchemy dialect.

Environment:
    DATABASE_PATH: ``projects/<p>/instances/<i>/databases/<d>``, an existing database.
    AIOSPANNER_BACKEND: ``native`` (default) or ``threaded``.
    SPANNER_EMULATOR_HOST: set it to use the emulator instead of Cloud Spanner.
"""

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import BigInteger, String, Uuid, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner.sqlalchemy import Vector, cosine_distance, run_transaction


class Base(DeclarativeBase):
    pass


class Item(Base):
    __tablename__ = "items"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    embedding: Mapped[list[float]] = mapped_column(Vector(3))


class Counter(Base):
    __tablename__ = "counters"

    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[int] = mapped_column(BigInteger)


class ItemIn(BaseModel):
    name: str
    embedding: list[float]


class ItemOut(ItemIn):
    id: uuid.UUID


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    backend = os.environ.get("AIOSPANNER_BACKEND", "native")
    engine = create_async_engine(
        f"spanner+aiospanner:///{os.environ['DATABASE_PATH']}?backend={backend}"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    app.state.engine = engine
    app.state.sessions = async_sessionmaker(engine, expire_on_commit=False)
    yield
    await engine.dispose()


app = FastAPI(lifespan=lifespan)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with app.state.sessions() as session:
        yield session


Session = Annotated[AsyncSession, Depends(get_session)]


@app.get("/health")
async def health(session: Session) -> dict[str, int]:
    return {"select_1": (await session.execute(select(1))).scalar_one()}


@app.post("/items", status_code=201)
async def create_item(body: ItemIn, session: Session) -> ItemOut:
    item = Item(name=body.name, embedding=body.embedding)
    session.add(item)
    await session.commit()
    return ItemOut(id=item.id, name=item.name, embedding=item.embedding)


@app.get("/items/{item_id}")
async def read_item(item_id: uuid.UUID, session: Session) -> ItemOut:
    item = await session.get(Item, item_id)
    if item is None:
        raise HTTPException(404, "item not found")
    return ItemOut(id=item.id, name=item.name, embedding=item.embedding)


@app.get("/search")
async def search(
    session: Session,
    q: Annotated[list[float], Query(min_length=3, max_length=3)],
    k: Annotated[int, Query(ge=1, le=100)] = 2,
):
    distance = cosine_distance(Item.embedding, q).label("distance")
    rows = (await session.execute(select(Item.name, distance).order_by(distance).limit(k))).all()
    return [{"name": name, "distance": round(dist, 4)} for name, dist in rows]


@app.post("/counters/{name}/incr")
async def increment(name: str) -> dict[str, int]:
    """Read-modify-write that Spanner may abort; run_transaction retries the whole unit."""

    async def unit(session: AsyncSession) -> int:
        counter = await session.get(Counter, name)
        if counter is None:
            session.add(Counter(name=name, value=1))
            return 1
        value = counter.value + 1
        await session.execute(update(Counter).where(Counter.name == name).values(value=value))
        return value

    return {"value": await run_transaction(app.state.sessions, unit)}


@app.get("/counters/{name}")
async def read_counter(name: str, session: Session) -> dict[str, int]:
    counter = await session.get(Counter, name)
    if counter is None:
        raise HTTPException(404, "counter not found")
    return {"value": counter.value}
