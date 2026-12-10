"""The settings of the FastAPI example, read from the environment when the app starts.

Environment:
    DATABASE_URL: ``spanner+aiospanner:///projects/<p>/instances/<i>/databases/<d>``, an
        existing GoogleSQL database. Required. ``?backend=threaded`` selects the thread-pool
        backend; the default is ``native``.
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

import os
from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseModel):
    """Configuration read from the environment when the app starts.

    Each field names its environment variable in ``validation_alias``, so the errors
    name the variable too.
    """

    model_config = ConfigDict(frozen=True, extra="ignore")

    database_url: str = Field(validation_alias="DATABASE_URL")
    create_schema: bool = Field(True, validation_alias="APP_CREATE_SCHEMA")
    page_size_max: int = Field(100, ge=1, le=10_000, validation_alias="APP_PAGE_SIZE_MAX")
    # Rows of one commit: the batch route writes them atomically.
    batch_max_items: int = Field(1000, ge=1, le=20_000, validation_alias="APP_BATCH_MAX_ITEMS")
    transaction_timeout: float = Field(
        30.0, gt=0, allow_inf_nan=False, validation_alias="APP_TRANSACTION_TIMEOUT"
    )

    @field_validator("database_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        """Accept a Spanner URL with a database, a known backend and the GoogleSQL dialect."""
        try:
            url = make_url(value)
        except ArgumentError:
            raise ValueError("must be a database URL: spanner+aiospanner:///projects/...") from None
        if url.get_backend_name() != "spanner" or not url.database:
            raise ValueError(f"must be a spanner+aiospanner URL with a database, not {value!r}")
        if url.query.get("backend", "native") not in {"native", "threaded"}:
            raise ValueError("backend must be native or threaded")
        if url.query.get("dialect", "googlesql") != "googlesql":
            raise ValueError("this example is written for GoogleSQL databases")
        return value

    @property
    def database_path(self) -> str:
        """``projects/<p>/instances/<i>/databases/<d>``, from the URL."""
        return str(make_url(self.database_url).database)

    @property
    def backend(self) -> Literal["native", "threaded"]:
        """``native`` unless the URL says ``?backend=threaded``."""
        return (
            "threaded"
            if make_url(self.database_url).query.get("backend") == "threaded"
            else "native"
        )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Read and validate the settings.

        Raises:
            pydantic.ValidationError: A ``ValueError`` if DATABASE_URL is missing or a
                value is invalid. The message names the variable, so the app fails at
                startup instead of on a request.
        """
        return cls.model_validate(os.environ if env is None else env)
