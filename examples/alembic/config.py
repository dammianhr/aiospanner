"""The settings of the Alembic example: what the environment can override in ``alembic.ini``.

Environment:
    DATABASE_URL: ``spanner+aiospanner:///projects/<p>/instances/<i>/databases/<d>``. It
        replaces ``sqlalchemy.url`` of ``alembic.ini``; empty or unset leaves the ini file
        in charge. Add ``?dialect=postgresql`` for a PostgreSQL-dialect database and
        ``&backend=threaded`` for the thread-pool backend.
"""

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


class Settings(BaseModel):
    """What the environment can override: the URL of ``alembic.ini``."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    database_url: str | None = Field(None, validation_alias="DATABASE_URL")

    @field_validator("database_url", mode="before")
    @classmethod
    def _check_url(cls, value: object) -> object:
        """Leave an empty value unset and reject a URL that is not a Spanner one."""
        if not value:
            return None
        try:
            url = make_url(str(value))
        except ArgumentError:
            raise ValueError("must be a database URL: spanner+aiospanner:///projects/...") from None
        if url.get_backend_name() != "spanner" or not url.database:
            raise ValueError(f"must be a spanner+aiospanner URL with a database, not {value!r}")
        return str(value)
