"""A FastAPI app on the aiospanner SQLAlchemy dialect and data API.

``aiospanner.fastapi`` opens one ``AsyncEngine`` and one ``Database`` over a shared
Spanner client, gives each request an ``AsyncSession`` and maps database errors to HTTP
status codes. The app adds its settings, its tables and its routes: it pages a list with
keyset pagination, and loads rows in bulk with the data API.

Environment:
    DATABASE_PATH: ``projects/<p>/instances/<i>/databases/<d>``, an existing database.
        Required.
    AIOSPANNER_BACKEND: ``native`` (default) or ``threaded``.
    SPANNER_EMULATOR_HOST: set it to use the emulator instead of Cloud Spanner.
    APP_CREATE_SCHEMA: ``true`` (default) creates the tables at startup; ``false``
        leaves the schema to a migration.
    APP_PAGE_SIZE_MAX: largest page ``GET /items`` returns. Default 100.
    APP_BATCH_MAX_ITEMS: most items ``POST /items/batch`` accepts, at most 20000
        (the rows of one commit). Default 1000.
    APP_TRANSACTION_TIMEOUT: seconds a write may take, including the retries of
        ``run_transaction``, before the route answers 503. Default 30.
"""

from __future__ import annotations

import math
import os
import uuid
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, TypeVar

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import BigInteger, String, Uuid, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aiospanner import TransactionOptions

# --8<-- [start:imports]
from aiospanner.fastapi import (
    Reader,
    Resources,
    Session,
    Spanner,
    register_error_handlers,
    spanner_resources,
)

# --8<-- [end:imports]
from aiospanner.sqlalchemy import Vector, cosine_distance, run_transaction

T = TypeVar("T")


def _parse_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = env.get(name)
    if value is None:
        return default
    if value.lower() in {"1", "true", "yes"}:
        return True
    if value.lower() in {"0", "false", "no"}:
        return False
    raise ValueError(f"{name} must be true or false, not {value!r}")


def _parse_int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    value = env.get(name, str(default))
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer, not {value!r}") from None
    if not low <= number <= high:
        raise ValueError(f"{name} must be between {low} and {high}, not {number}")
    return number


def _parse_float(env: Mapping[str, str], name: str, default: float) -> float:
    value = env.get(name, str(default))
    try:
        number = float(value)
    except ValueError:
        raise ValueError(f"{name} must be a number, not {value!r}") from None
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a positive number, not {value!r}")
    return number


# --8<-- [start:settings]
@dataclass(frozen=True)
class Settings:
    """Configuration read from the environment when the app starts."""

    database_path: str
    backend: str = "native"
    create_schema: bool = True
    page_size_max: int = 100
    batch_max_items: int = 1000
    transaction_timeout: float = 30.0

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Read and validate the settings.

        Raises:
            ValueError: If DATABASE_PATH is missing or a value is invalid. The message
                names the variable, so the app fails at startup instead of on a request.
        """
        env = os.environ if env is None else env
        path = env.get("DATABASE_PATH", "")
        if not path:
            raise ValueError("DATABASE_PATH is required: projects/<p>/instances/<i>/databases/<d>")
        backend = env.get("AIOSPANNER_BACKEND", "native")
        if backend not in {"native", "threaded"}:
            raise ValueError(f"AIOSPANNER_BACKEND must be native or threaded, not {backend!r}")
        return cls(
            database_path=path,
            backend=backend,
            create_schema=_parse_bool(env, "APP_CREATE_SCHEMA", True),
            page_size_max=_parse_int(env, "APP_PAGE_SIZE_MAX", 100, 1, 10_000),
            # Rows of one commit: the batch route writes them atomically.
            batch_max_items=_parse_int(env, "APP_BATCH_MAX_ITEMS", 1000, 1, 20_000),
            transaction_timeout=_parse_float(env, "APP_TRANSACTION_TIMEOUT", 30.0),
        )
        # --8<-- [end:settings]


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
    id: uuid.UUID | None = Field(
        default=None,
        description="Chosen by the client so a repeated request is a 409, not a second item.",
    )
    name: str = Field(min_length=1, max_length=100)
    embedding: list[float] = Field(min_length=3, max_length=3)


class ItemOut(BaseModel):
    id: uuid.UUID
    name: str
    embedding: list[float]


class ItemPage(BaseModel):
    items: list[ItemOut]
    next_after: uuid.UUID | None = Field(
        description="Pass it as `after` to read the next page; null on the last page."
    )


class BatchItem(BaseModel):
    id: uuid.UUID = Field(description="Required, so that repeating the request is safe.")
    name: str = Field(min_length=1, max_length=100)
    embedding: list[float] = Field(min_length=3, max_length=3)


class BatchIn(BaseModel):
    items: list[BatchItem] = Field(min_length=1)


class BatchOut(BaseModel):
    rows: int
    commits: int


# --8<-- [start:lifespan]
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings.from_env()
    # One Database and one engine over a shared client; both close when the app stops.
    async with spanner_resources(
        app, settings.database_path, backend=settings.backend
    ) as resources:
        if settings.create_schema:
            async with resources.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        app.state.settings = settings
        yield
        # --8<-- [end:lifespan]


# --8<-- [start:errors]
app = FastAPI(lifespan=lifespan)
# The statements are fixed, so a ProgrammingError is a value of the request that Spanner rejected.
register_error_handlers(app, programming_error_status=400)


class NotFound(Exception):
    """A row that a route needs does not exist."""


def found(row: T | None) -> T:
    """Return ``row``, or raise :class:`NotFound` when it is ``None``."""
    if row is None:
        raise NotFound
    return row


@app.exception_handler(NotFound)
async def not_found_handler(request: Request, error: Exception) -> JSONResponse:
    return JSONResponse({"detail": "not found"}, status_code=404)


# --8<-- [end:errors]


# --8<-- [start:dependencies]
def get_settings() -> Settings:
    settings: Settings = app.state.settings
    return settings


Config = Annotated[Settings, Depends(get_settings)]
# --8<-- [end:dependencies]


def to_out(item: Item) -> ItemOut:
    return ItemOut(id=item.id, name=item.name, embedding=item.embedding)


# --8<-- [start:routes]
@app.get("/health")
async def health(session: Session) -> dict[str, int]:
    return {"select_1": (await session.execute(select(1))).scalar_one()}


@app.post("/items", status_code=201)
async def create_item(body: ItemIn, session: Session) -> ItemOut:
    item = Item(id=body.id or uuid.uuid4(), name=body.name, embedding=body.embedding)
    session.add(item)
    await session.commit()
    return to_out(item)
    # --8<-- [end:routes]


# --8<-- [start:batch]
@app.post("/items/batch", status_code=201)
async def create_items(body: BatchIn, config: Config, db: Spanner) -> BatchOut:
    """Load many items with the data API: one commit of mutations that upsert by id.

    The write is atomic, and repeating it after a timeout or a 503 leaves the same rows,
    because ``insert_or_update`` sets a row to the values sent instead of failing on it.
    """
    if len(body.items) > config.batch_max_items:
        raise HTTPException(413, f"at most {config.batch_max_items} items per request")
    rows = [(item.id, item.name, item.embedding) for item in body.items]
    result = await db.insert_or_update(
        "items",
        ["id", "name", "embedding"],
        rows,
        atomic=True,
        options=TransactionOptions(timeout=config.transaction_timeout),
    )
    return BatchOut(rows=result.rows, commits=result.commits)
    # --8<-- [end:batch]


# --8<-- [start:keyset]
@app.get("/items")
async def list_items(
    session: Reader,
    config: Config,
    after: Annotated[uuid.UUID | None, Query(description="Id of the last item seen.")] = None,
    limit: Annotated[int | None, Query(ge=1, description="Page size; 20 by default.")] = None,
) -> ItemPage:
    """Page by primary key: each page starts after the last id of the previous one.

    ``WHERE id > :after ORDER BY id LIMIT n`` reads only the page, however deep it is;
    ``OFFSET`` would read and discard every earlier row.
    """
    limit = min(20, config.page_size_max) if limit is None else limit
    if limit > config.page_size_max:
        raise HTTPException(422, f"limit must be at most {config.page_size_max}")
    statement = select(Item).order_by(Item.id).limit(limit + 1)  # one extra row: is there more?
    if after is not None:
        statement = statement.where(Item.id > after)
    rows = list((await session.scalars(statement)).all())
    page = rows[:limit]
    return ItemPage(
        items=[to_out(item) for item in page],
        next_after=page[-1].id if len(rows) > limit else None,
    )
    # --8<-- [end:keyset]


@app.get("/items/{item_id}")
async def read_item(item_id: uuid.UUID, session: Session) -> ItemOut:
    return to_out(found(await session.get(Item, item_id)))


@app.delete("/items/{item_id}", status_code=204)
async def delete_item(item_id: uuid.UUID, session: Session) -> Response:
    deleted = await session.execute(delete(Item).where(Item.id == item_id).returning(Item.id))
    found(deleted.scalar_one_or_none())
    await session.commit()
    return Response(status_code=204)


# --8<-- [start:search]
@app.get("/search")
async def search(
    session: Reader,
    q: Annotated[list[float], Query(min_length=3, max_length=3)],
    k: Annotated[int, Query(ge=1, le=100)] = 2,
) -> list[dict[str, object]]:
    distance = cosine_distance(Item.embedding, q).label("distance")
    rows = (await session.execute(select(Item.name, distance).order_by(distance).limit(k))).all()
    return [{"name": name, "distance": round(dist, 4)} for name, dist in rows]
    # --8<-- [end:search]


# --8<-- [start:counter]
@app.post("/counters/{name}/incr")
async def increment(name: str, config: Config, resources: Resources) -> dict[str, int]:
    """Read-modify-write that Spanner may abort; run_transaction retries the whole unit."""

    async def unit(session: AsyncSession) -> int:
        counter = await session.get(Counter, name)
        if counter is None:
            session.add(Counter(name=name, value=1))
            return 1
        value = counter.value + 1
        await session.execute(update(Counter).where(Counter.name == name).values(value=value))
        return value

    value = await run_transaction(resources.sessions, unit, timeout=config.transaction_timeout)
    return {"value": value}
    # --8<-- [end:counter]


@app.get("/counters/{name}")
async def read_counter(name: str, session: Session) -> dict[str, int]:
    return {"value": found(await session.get(Counter, name)).value}
