"""Alembic migrations on the emulator: both backends, GoogleSQL and PostgreSQL.

Every command runs through Alembic's own API against a project written to a
temporary directory, with the async ``env.py`` that ``alembic init -t async`` makes.
"""

import asyncio
import io
import textwrap
from collections.abc import AsyncIterator
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from aiospanner.sqlalchemy import JSON, Vector
from aiospanner.testing import create_database, drop_database

pytest.importorskip("alembic")

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError

pytestmark = pytest.mark.integration

ENV_PY = """
import asyncio

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

config = context.config
target_metadata = config.attributes.get("target_metadata")


def run_migrations_offline():
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations():
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
"""

SCRIPT_MAKO = '''"""${message}

Revision ID: ${up_revision}
Revises: ${down_revision | comma,n}
"""
from alembic import op
import sqlalchemy as sa
${imports if imports else ""}

revision = ${repr(up_revision)}
down_revision = ${repr(down_revision)}
branch_labels = ${repr(branch_labels)}
depends_on = ${repr(depends_on)}


def upgrade():
    ${upgrades if upgrades else "pass"}


def downgrade():
    ${downgrades if downgrades else "pass"}
'''


class Project:
    """An Alembic project in a temporary directory, bound to one database."""

    def __init__(self, root: Path, url: str) -> None:
        self.root = root
        self.versions = root / "versions"
        self.versions.mkdir(parents=True)
        (root / "env.py").write_text(ENV_PY)
        (root / "script.py.mako").write_text(SCRIPT_MAKO)
        self.config = Config()
        self.config.set_main_option("script_location", str(root))
        self.config.set_main_option("sqlalchemy.url", url)

    def revision(
        self,
        rev: str,
        down: str | tuple[str, ...] | None,
        upgrade: str,
        downgrade: str = "pass",
        imports: str = "",
    ) -> None:
        """Write a revision file."""
        text = (
            f'"""{rev}"""\n'
            "from alembic import op\nimport sqlalchemy as sa\n"
            "from aiospanner.sqlalchemy import Vector\n"
            f"{imports}\n"
            f"revision = {rev!r}\ndown_revision = {down!r}\nbranch_labels = None\ndepends_on = None\n\n\n"
            f"def upgrade():\n{textwrap.indent(textwrap.dedent(upgrade).strip(), '    ')}\n\n\n"
            f"def downgrade():\n{textwrap.indent(textwrap.dedent(downgrade).strip(), '    ')}\n"
        )
        (self.versions / f"{rev}.py").write_text(text)

    async def run(self, fn: Any, *args: Any, **kwargs: Any) -> None:
        """Run an Alembic command in a thread: ``env.py`` starts its own event loop."""
        await asyncio.to_thread(fn, self.config, *args, **kwargs)

    async def upgrade(self, target: str = "head") -> None:
        await self.run(command.upgrade, target)

    async def downgrade(self, target: str) -> None:
        await self.run(command.downgrade, target)


@pytest.fixture(params=["native", "threaded"])
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture(params=["googlesql", "postgresql"])
def dialect(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
async def project(
    backend: str, dialect: str, tmp_path: Path
) -> AsyncIterator[tuple[Project, AsyncEngine]]:
    path = await create_database(dialect=dialect)
    url = f"spanner+aiospanner:///{path}?backend={backend}"
    if dialect == "postgresql":
        url += "&dialect=postgresql"
    engine = create_async_engine(url)
    try:
        yield Project(tmp_path / "migrations", url), engine
    finally:
        await engine.dispose()
        await drop_database(path)


async def tables(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        return set(await conn.run_sync(lambda c: sa.inspect(c).get_table_names()))


async def versions(engine: AsyncEngine) -> set[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(sa.text("SELECT version_num FROM alembic_version"))
        return {row[0] for row in rows}


async def test_upgrade_and_downgrade_end_to_end(project: tuple[Project, AsyncEngine]) -> None:
    proj, engine = project
    proj.revision(
        "0001",
        None,
        """
        op.create_table(
            "singers",
            sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
            sa.Column("name", sa.String(100), nullable=False),
        )
        """,
        'op.drop_table("singers")',
    )
    proj.revision(
        "0002",
        "0001",
        """
        op.create_table(
            "albums",
            sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
            sa.Column("album_id", sa.BigInteger, primary_key=True, autoincrement=False),
            sa.Column("title", sa.String(200)),
            spanner_interleave_in="singers",
            spanner_interleave_on_delete_cascade=True,
        )
        op.create_index("albums_by_title", "albums", ["title"])
        op.add_column("singers", sa.Column("country", sa.String(2)))
        """,
        """
        op.drop_column("singers", "country")
        op.drop_index("albums_by_title", table_name="albums")
        op.drop_table("albums")
        """,
    )
    await proj.upgrade("0001")
    assert await tables(engine) == {"alembic_version", "singers"}
    assert await versions(engine) == {"0001"}

    await proj.upgrade()
    assert await tables(engine) == {"alembic_version", "singers", "albums"}
    assert await versions(engine) == {"0002"}

    await proj.downgrade("0001")
    assert await tables(engine) == {"alembic_version", "singers"}
    assert await versions(engine) == {"0001"}

    await proj.downgrade("base")
    assert await tables(engine) == {"alembic_version"}
    assert await versions(engine) == set()

    # Running it all again from an empty version table works.
    await proj.upgrade()
    assert await versions(engine) == {"0002"}


async def test_branches_and_merges_move_every_head(project: tuple[Project, AsyncEngine]) -> None:
    proj, engine = project
    proj.revision(
        "root",
        None,
        'op.create_table("t", sa.Column("id", sa.BigInteger, primary_key=True))',
        'op.drop_table("t")',
    )
    proj.revision(
        "left",
        "root",
        'op.add_column("t", sa.Column("l", sa.String(10)))',
        'op.drop_column("t", "l")',
    )
    proj.revision(
        "right",
        "root",
        'op.add_column("t", sa.Column("r", sa.String(10)))',
        'op.drop_column("t", "r")',
    )
    proj.revision("merge", ("left", "right"), "pass")
    proj.revision(
        "after",
        "merge",
        'op.add_column("t", sa.Column("z", sa.String(10)))',
        'op.drop_column("t", "z")',
    )

    await proj.upgrade("left")
    assert await versions(engine) == {"left"}
    await proj.upgrade("right")
    assert await versions(engine) == {"left", "right"}  # two branches, two rows
    await proj.upgrade("merge")
    assert await versions(engine) == {"merge"}  # the merge replaces both rows
    await proj.upgrade("head")
    assert await versions(engine) == {"after"}

    await proj.downgrade("merge")
    assert await versions(engine) == {"merge"}
    await proj.downgrade("left")  # unmerge: back to the two branches
    assert await versions(engine) == {"left", "right"}
    async with engine.connect() as conn:
        columns = {c["name"] for c in await conn.run_sync(lambda c: sa.inspect(c).get_columns("t"))}
    assert {"l", "r"} <= columns
    assert "z" not in columns
    await proj.downgrade("base")
    assert await versions(engine) == set()
    assert await tables(engine) == {"alembic_version"}


async def test_data_migration_between_schema_changes(project: tuple[Project, AsyncEngine]) -> None:
    proj, engine = project
    proj.revision(
        "0001",
        None,
        """
        op.create_table(
            "singers",
            sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
            sa.Column("name", sa.String(100), nullable=False),
        )
        op.bulk_insert(
            sa.table("singers", sa.column("id", sa.BigInteger), sa.column("name", sa.String)),
            [{"id": 1, "name": "Ada"}, {"id": 2, "name": "Grace"}],
        )
        """,
        'op.drop_table("singers")',
    )
    # DDL, then DML, then DDL that needs the data: the last step goes in an autocommit block,
    # because Spanner cannot apply DDL in the transaction that wrote.
    proj.revision(
        "0002",
        "0001",
        """
        op.add_column("singers", sa.Column("country", sa.String(2)))
        op.execute("UPDATE singers SET country = 'AR' WHERE id = 1")
        op.execute("UPDATE singers SET country = 'US' WHERE id = 2")
        with op.get_context().autocommit_block():
            op.alter_column(
                "singers", "country", existing_type=sa.String(2), nullable=False
            )
        """,
        """
        with op.get_context().autocommit_block():
            op.alter_column("singers", "country", existing_type=sa.String(2), nullable=True)
        op.drop_column("singers", "country")
        """,
    )
    await proj.upgrade()
    async with engine.connect() as conn:
        rows = (await conn.execute(sa.text("SELECT id, country FROM singers ORDER BY id"))).all()
        assert [tuple(row) for row in rows] == [(1, "AR"), (2, "US")]
        columns = await conn.run_sync(lambda c: sa.inspect(c).get_columns("singers"))
    assert {c["name"]: c["nullable"] for c in columns}["country"] is False
    assert await versions(engine) == {"0002"}

    await proj.downgrade("0001")
    assert await versions(engine) == {"0001"}
    async with engine.connect() as conn:
        rows = (await conn.execute(sa.text("SELECT name FROM singers ORDER BY id"))).all()
    assert [row[0] for row in rows] == ["Ada", "Grace"]


async def test_ddl_after_dml_without_an_autocommit_block_is_a_clear_error(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    proj.revision(
        "0001",
        None,
        """
        op.create_table("t", sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False))
        op.execute("INSERT INTO t (id) VALUES (1)")
        op.add_column("t", sa.Column("x", sa.String(5)))
        """,
    )
    with pytest.raises(Exception, match="DDL and DML in one transaction") as raised:
        await proj.upgrade()
    assert "commit the DML before running DDL" in str(raised.value)
    assert await versions(engine) == set()


async def test_alter_column_in_the_syntax_of_each_dialect(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    proj.revision(
        "0001",
        None,
        """
        op.create_table(
            "t",
            sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
            sa.Column("name", sa.String(50), nullable=False),
            sa.Column("note", sa.String(20)),
            sa.Column("n", sa.BigInteger),
        )
        """,
        'op.drop_table("t")',
    )
    proj.revision(
        "0002",
        "0001",
        """
        # widen, keeping NOT NULL
        op.alter_column(
            "t", "name", existing_type=sa.String(50), existing_nullable=False,
            type_=sa.String(100),
        )
        # NULL to NOT NULL needs no data: the table is empty
        op.alter_column("t", "note", existing_type=sa.String(20), nullable=False)
        # type and nullability together
        op.alter_column(
            "t", "n", existing_type=sa.BigInteger, existing_nullable=True, nullable=False,
            server_default=sa.text("0"),
        )
        """,
        """
        op.alter_column("t", "n", existing_type=sa.BigInteger, nullable=True, server_default=None)
        op.alter_column("t", "note", existing_type=sa.String(20), nullable=True)
        op.alter_column(
            "t", "name", existing_type=sa.String(100), existing_nullable=False,
            type_=sa.String(50),
        )
        """,
    )
    await proj.upgrade()
    async with engine.connect() as conn:
        columns = {
            c["name"]: c for c in await conn.run_sync(lambda c: sa.inspect(c).get_columns("t"))
        }
    assert columns["name"]["type"].length == 100
    assert columns["name"]["nullable"] is False
    assert columns["note"]["nullable"] is False
    assert columns["n"]["nullable"] is False
    assert "0" in str(columns["n"]["default"])

    await proj.downgrade("0001")
    async with engine.connect() as conn:
        columns = {
            c["name"]: c for c in await conn.run_sync(lambda c: sa.inspect(c).get_columns("t"))
        }
    assert columns["name"]["type"].length == 50
    assert columns["note"]["nullable"] is True
    assert columns["n"]["nullable"] is True
    assert columns["n"]["default"] is None


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            'op.alter_column("t", "name", new_column_name="title")',
            "cannot rename column t.name",
        ),
        (
            'op.alter_column("t", "name", comment="x", existing_type=sa.String(5))',
            "no comments",
        ),
        ('op.create_table_comment("t", "x")', "no comments"),
        ('op.create_primary_key("pk_t", "t", ["name"])', "cannot add a primary key"),
        ('op.drop_constraint("PK_t", "t", type_="primary")', "cannot drop the primary key"),
    ],
)
async def test_what_spanner_cannot_do_is_a_clear_error_before_any_ddl(
    project: tuple[Project, AsyncEngine], body: str, message: str
) -> None:
    proj, engine = project
    proj.revision(
        "0001",
        None,
        'op.create_table("t", sa.Column("id", sa.BigInteger, primary_key=True), '
        'sa.Column("name", sa.String(10)))',
    )
    proj.revision("0002", "0001", body)
    with pytest.raises(CommandError, match=f"(?i){message}"):
        await proj.upgrade()
    assert await versions(engine) == {"0001"}  # the failed migration changed nothing


async def test_googlesql_restates_what_a_change_would_drop(
    project: tuple[Project, AsyncEngine], dialect: str
) -> None:
    if dialect != "googlesql":
        pytest.skip("PostgreSQL alters the type and the nullability separately")
    proj, _ = project
    proj.revision(
        "0001",
        None,
        'op.create_table("t", sa.Column("id", sa.BigInteger, primary_key=True), '
        'sa.Column("name", sa.String(10), nullable=False))',
    )
    # Without existing_nullable the statement would silently drop NOT NULL.
    proj.revision(
        "0002",
        "0001",
        'op.alter_column("t", "name", existing_type=sa.String(10), type_=sa.String(20))',
    )
    with pytest.raises(CommandError, match="existing_nullable"):
        await proj.upgrade()
    proj.revision("0002", "0001", 'op.alter_column("t", "name", nullable=True)')
    with pytest.raises(CommandError, match="existing_type"):
        await proj.upgrade()


def schema_metadata() -> sa.MetaData:
    """A schema that uses every kind of column and index the dialect supports."""
    md = sa.MetaData()
    parent = sa.Table(
        "parent",
        md,
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("note", sa.String),
        sa.Column("price", sa.Numeric),
        sa.Column("flag", sa.Boolean, server_default=sa.false()),
        sa.Column(
            "created", sa.DateTime(timezone=True), server_default=sa.func.current_timestamp()
        ),
        sa.Column("day", sa.Date),
        sa.Column("uid", sa.Uuid),
        sa.Column("blob", sa.LargeBinary),
        sa.Column("score", sa.Float),
        sa.Column("embedding", Vector(3)),
        sa.Column("meta", JSON),
        sa.Column("cnt", sa.BigInteger, server_default=sa.text("0")),
        sa.UniqueConstraint("name", name="uq_parent_name"),
        sa.CheckConstraint("id > 0", name="ck_parent_id"),
    )
    sa.Index("parent_by_day", parent.c.day)
    sa.Index("parent_by_note", parent.c.note, spanner_storing=["score"])
    sa.Index(
        "parent_by_embedding",
        parent.c.embedding,
        spanner_vector=True,
        spanner_distance_type="COSINE",
    )
    sa.Table(
        "child",
        md,
        sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("child_id", sa.BigInteger, primary_key=True, autoincrement=False),
        sa.Column("label", sa.String(20)),
        sa.Column("owner", sa.BigInteger),
        sa.Column("at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["owner"], ["parent.id"], name="fk_child_owner"),
        spanner_interleave_in="parent",
        spanner_interleave_on_delete_cascade=True,
        spanner_row_deletion_policy=("at", 30),
    )
    return md


def diff_options() -> dict[str, Any]:
    return {"compare_type": True, "compare_server_default": True}


async def differences(engine: AsyncEngine, md: sa.MetaData) -> list[Any]:
    def compare(conn: sa.Connection) -> list[Any]:
        return compare_metadata(MigrationContext.configure(conn, opts=diff_options()), md)

    async with engine.connect() as conn:
        return await conn.run_sync(compare)


def flatten(diffs: list[Any]) -> list[tuple[Any, ...]]:
    flat: list[tuple[Any, ...]] = []
    for diff in diffs:
        flat.extend(flatten(diff) if isinstance(diff, list) else [diff])
    return flat


async def test_autogenerate_reports_no_differences_for_a_schema_it_created(
    project: tuple[Project, AsyncEngine],
) -> None:
    _, engine = project
    md = schema_metadata()
    async with engine.begin() as conn:
        await conn.run_sync(md.create_all)
    assert await differences(engine, md) == []


async def test_autogenerate_detects_changes_to_columns_and_index_options(
    project: tuple[Project, AsyncEngine],
) -> None:
    _, engine = project
    async with engine.begin() as conn:
        await conn.run_sync(schema_metadata().create_all)

    changed = schema_metadata()
    parent = changed.tables["parent"]
    parent.c.name.type = sa.String(200)  # widened
    parent.c.note.nullable = False
    parent.append_column(sa.Column("extra", sa.String(10)))
    # STORING changes: the index must be replaced
    changed.tables["parent"].indexes.discard(
        next(i for i in parent.indexes if i.name == "parent_by_note")
    )
    sa.Index("parent_by_note", parent.c.note, spanner_storing=["score", "price"])
    sa.Index("parent_by_name", parent.c.name)
    parent.indexes.discard(next(i for i in parent.indexes if i.name == "parent_by_day"))

    kinds = {
        (diff[0], diff[-1] if False else None)
        for diff in flatten(await differences(engine, changed))
    }
    names = {diff[0] for diff in flatten(await differences(engine, changed))}
    assert {"modify_type", "modify_nullable", "add_column", "add_index", "remove_index"} <= names, (
        kinds
    )
    flat = flatten(await differences(engine, changed))
    added = {diff[1].name for diff in flat if diff[0] == "add_index"}
    removed = {diff[1].name for diff in flat if diff[0] == "remove_index"}
    assert added == {"parent_by_note", "parent_by_name"}
    # The replaced index shows as a removal and an addition: the options are compared.
    assert removed == {"parent_by_note", "parent_by_day"}


async def test_autogenerate_proposes_a_missing_vector_index_and_creates_it(
    project: tuple[Project, AsyncEngine],
) -> None:
    _, engine = project
    md = schema_metadata()
    # The database has the table but not its vector index.
    without = sa.MetaData()
    for table in md.tables.values():
        copy = table.to_metadata(without)
        for index in list(copy.indexes):
            if index.name == "parent_by_embedding":
                copy.indexes.discard(index)
    async with engine.begin() as conn:
        await conn.run_sync(without.create_all)
    added = [d for d in flatten(await differences(engine, md)) if d[0] == "add_index"]
    assert [d[1].name for d in added] == ["parent_by_embedding"]


async def test_autogenerated_migration_round_trips(project: tuple[Project, AsyncEngine]) -> None:
    proj, engine = project
    md = schema_metadata()
    proj.config.attributes["target_metadata"] = md
    await proj.run(command.revision, message="init", autogenerate=True, rev_id="0001")
    script = (
        (proj.versions / "0001_init.py").read_text()
        if (proj.versions / "0001_init.py").exists()
        else next(proj.versions.glob("0001*.py")).read_text()
    )
    assert "create_table('parent'" in script
    assert "spanner_interleave_in" in script
    assert "spanner_storing" in script
    assert "from aiospanner.sqlalchemy import Vector" in script
    assert "spanner_vector" in script

    await proj.upgrade()
    assert await differences(engine, md) == []
    # Nothing left to generate.
    await proj.run(command.revision, message="again", autogenerate=True, rev_id="0002")
    again = next(proj.versions.glob("0002*.py")).read_text()
    upgrade_body = again.split("def upgrade()")[1].split("def downgrade()")[0]
    assert "op." not in upgrade_body

    await proj.downgrade("base")
    assert await tables(engine) == {"alembic_version"}


async def test_offline_mode_writes_the_sql(project: tuple[Project, AsyncEngine]) -> None:
    proj, _ = project
    proj.revision(
        "0001",
        None,
        'op.create_table("t", sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False))',
    )
    proj.revision("0002", "0001", 'op.add_column("t", sa.Column("x", sa.String(5)))')
    buffer = io.StringIO()

    def render() -> None:
        with redirect_stdout(buffer):
            command.upgrade(proj.config, "head", sql=True)

    await asyncio.to_thread(render)
    sql = buffer.getvalue()
    assert "CREATE TABLE alembic_version" in sql.replace('"', "").replace("`", "")
    assert "CREATE TABLE" in sql
    assert "ALTER TABLE" in sql
    assert "'0002'" in sql


async def test_a_type_change_keeps_the_default_and_drop_table_if_exists_is_repeatable(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    proj.revision(
        "0001",
        None,
        """
        op.create_table(
            "t",
            sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
            sa.Column("c", sa.String(10), server_default=sa.text("'x'")),
        )
        """,
        'op.drop_table("t", if_exists=True)',
    )
    proj.revision(
        "0002",
        "0001",
        """
        op.alter_column(
            "t", "c", existing_type=sa.String(10), existing_nullable=True,
            existing_server_default=sa.text("'x'"), type_=sa.String(30),
        )
        op.drop_table("gone", if_exists=True)
        """,
    )
    await proj.upgrade()
    async with engine.connect() as conn:
        columns = {
            c["name"]: c for c in await conn.run_sync(lambda c: sa.inspect(c).get_columns("t"))
        }
    assert columns["c"]["type"].length == 30
    assert "x" in str(columns["c"]["default"])


async def test_alter_column_reads_a_string_default_as_the_column_type(
    project: tuple[Project, AsyncEngine],
) -> None:
    proj, engine = project
    proj.revision(
        "0001",
        None,
        """
        op.create_table(
            "t",
            sa.Column("id", sa.BigInteger, primary_key=True, autoincrement=False),
            sa.Column("n", sa.BigInteger),
            sa.Column("d", sa.String(10)),
        )
        """,
        'op.drop_table("t")',
    )
    proj.revision(
        "0002",
        "0001",
        """
        op.alter_column(
            "t", "n", existing_type=sa.BigInteger, existing_nullable=True, server_default="5"
        )
        # A new type and a new default in one operation: the default is set after the type
        # change, which would drop it.
        op.alter_column(
            "t", "d", existing_type=sa.String(10), existing_nullable=True,
            type_=sa.String(30), server_default="y",
        )
        """,
    )
    await proj.upgrade()
    async with engine.begin() as conn:
        await conn.execute(sa.text("INSERT INTO t (id) VALUES (1)"))
        row = (await conn.execute(sa.text("SELECT n, d FROM t WHERE id = 1"))).one()
    assert tuple(row) == (5, "y")
