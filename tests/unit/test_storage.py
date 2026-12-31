import asyncio
import os
import shutil
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from appdaemon.models.config.misc import StorageConfig
from appdaemon.storage import Base, Storage, StorageError, StorageShutdownError
from pydantic import SecretStr
from sqlalchemy import String, text
from sqlalchemy.orm import Mapped, mapped_column


class StorageTestItem(Base):
    __tablename__ = "storage_test_item"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String)


async def create_test_schema(storage: Storage) -> None:
    assert storage.engine is not None
    async with storage.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)


@pytest.mark.asyncio
async def test_default_storage_initializes_and_preserves_data(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    await create_test_schema(storage)

    assert storage.storage_dir == tmp_path / ".storage"
    assert storage.storage_dir.is_dir()
    assert storage.database_path == tmp_path / ".storage" / "appdaemon.db"
    assert storage.database_path.is_file()
    if os.name != "nt":
        assert storage.storage_dir.stat().st_mode & 0o777 == 0o700
        assert storage.database_path.stat().st_mode & 0o777 == 0o600

    async with storage.begin() as session:
        session.add(StorageTestItem(name="portable"))

    await storage.dispose()

    reopened = Storage(tmp_path)
    await reopened.initialize()
    await create_test_schema(reopened)
    async with reopened.session() as session:
        result = await session.execute(text("SELECT name FROM storage_test_item"))
        assert result.scalar_one() == "portable"
    await reopened.dispose()


@pytest.mark.asyncio
async def test_relative_and_absolute_database_paths(tmp_path: Path):
    relative = Storage(tmp_path, "sqlite+aiosqlite:///relative.db")
    await relative.initialize()
    assert relative.database_path == tmp_path / ".storage" / "relative.db"
    await relative.dispose()

    absolute_db = tmp_path / "external" / "appdaemon.db"
    absolute = Storage(tmp_path, f"sqlite+aiosqlite:///{absolute_db.as_posix()}")
    await absolute.initialize()
    assert absolute.database_path == absolute_db
    await absolute.dispose()


@pytest.mark.asyncio
async def test_transaction_commit_and_rollback(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    await create_test_schema(storage)

    async with storage.begin() as session:
        session.add(StorageTestItem(name="committed"))

    class RollbackTestError(Exception):
        pass

    with pytest.raises(RollbackTestError):
        async with storage.begin() as session:
            session.add(StorageTestItem(name="rolled back"))
            raise RollbackTestError

    async with storage.session() as session:
        names = (await session.execute(text("SELECT name FROM storage_test_item"))).scalars().all()
    assert names == ["committed"]
    await storage.dispose()


@pytest.mark.asyncio
async def test_disposal_drains_existing_transaction_and_preserves_its_commit(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    await create_test_schema(storage)
    async with storage.begin() as session:
        session.add(StorageTestItem(name="drained"))
        await session.flush()
        retirement = asyncio.create_task(storage.dispose())
        await asyncio.sleep(0)
        assert not retirement.done()
        with pytest.raises(StorageShutdownError):
            async with storage.begin():
                pass
    await asyncio.wait_for(retirement, 4)
    reopened = Storage(tmp_path)
    await reopened.initialize()
    async with reopened.session() as session:
        assert (await session.execute(text("SELECT name FROM storage_test_item"))).scalar_one() == "drained"
    await reopened.dispose()


@pytest.mark.asyncio
async def test_existing_session_cannot_start_a_new_transaction_during_disposal(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    async with storage.session() as session:
        await session.execute(text("SELECT 1"))
        await session.commit()
        retirement = asyncio.create_task(storage.dispose())
        await asyncio.sleep(0)
        with pytest.raises(StorageShutdownError):
            await session.execute(text("SELECT 2"))
        await session.rollback()
    await asyncio.wait_for(retirement, 4)


@pytest.mark.asyncio
async def test_retired_factory_cannot_reopen_after_storage_reinitialization(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    old_factory = storage.session_factory
    assert old_factory is not None
    await storage.dispose()
    await storage.initialize()
    async with old_factory() as old_session:
        with pytest.raises(StorageShutdownError):
            await old_session.execute(text("SELECT 1"))
    async with storage.session() as current:
        assert (await current.execute(text("SELECT 2"))).scalar_one() == 2
    await storage.dispose()


@pytest.mark.asyncio
async def test_concurrent_sessions_are_isolated(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    await create_test_schema(storage)

    async def insert(name: str) -> None:
        async with storage.begin() as session:
            await asyncio.sleep(0.01)
            session.add(StorageTestItem(name=name))

    await asyncio.gather(insert("one"), insert("two"))

    async with storage.session() as session:
        names = (await session.execute(text("SELECT name FROM storage_test_item ORDER BY name"))).scalars().all()
    assert names == ["one", "two"]
    await storage.dispose()


@pytest.mark.asyncio
async def test_foreign_keys_are_enabled(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    async with storage.session() as session:
        result = await session.execute(text("PRAGMA foreign_keys"))
        assert result.scalar_one() == 1
    await storage.dispose()


@pytest.mark.asyncio
async def test_storage_unsupported_engine_is_rejected(tmp_path: Path):
    with pytest.raises(StorageError, match="Unsupported storage database engine"):
        Storage(tmp_path, "postgresql+asyncpg://user:password@localhost/appdaemon")


@pytest.mark.ci
@pytest.mark.asyncio
async def test_migration_without_database_path_raises_storage_error(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    try:
        storage.database_path = None
        with pytest.raises(StorageError, match="SQLite migration requires a database path"):
            storage._run_migrations()
    finally:
        await storage.dispose()


@pytest.mark.asyncio
async def test_unknown_revision_is_rejected(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    await storage.dispose()

    with sqlite3.connect(storage.database_path) as connection:
        connection.execute("UPDATE alembic_version SET version_num='9999_future'")

    reopened = Storage(tmp_path)
    with pytest.raises(StorageError, match="unknown or incompatible"):
        await reopened.initialize()


@pytest.mark.asyncio
async def test_existing_baseline_upgrades_preserving_storage_data(tmp_path: Path):
    migrations = tmp_path / "baseline-migrations"
    versions = migrations / "versions"
    versions.mkdir(parents=True)
    (migrations / "env.py").write_text(
        """
from alembic import context
from appdaemon.storage import metadata
def run_migrations(connection):
    context.configure(connection=connection, target_metadata=metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()
run_migrations(context.config.attributes["connection"])
""",
        encoding="utf-8",
    )
    (versions / "0001_baseline.py").write_text(
        """
revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None
def upgrade():
    import sqlalchemy as sa
    from alembic import op
    op.create_table("review_item", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("name", sa.String(), nullable=False))
def downgrade():
    pass
""",
        encoding="utf-8",
    )
    old = Storage(tmp_path, migration_directory=migrations)
    await old.initialize()
    with sqlite3.connect(old.database_path) as connection:
        connection.execute("INSERT INTO review_item (name) VALUES ('preserved')")
    await old.dispose()

    upgraded = Storage(tmp_path)
    await upgraded.initialize()
    with sqlite3.connect(upgraded.database_path) as connection:
        names = connection.execute("SELECT name FROM review_item").fetchall()
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        auth_tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'auth_%' ORDER BY name"
        ).fetchall()
    assert names == [("preserved",)]
    assert revision == "0004_user_preferences"
    assert len(auth_tables) == 9
    await upgraded.dispose()


@pytest.mark.asyncio
async def test_initial_revision_is_recorded(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    with sqlite3.connect(storage.database_path) as connection:
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    assert revision == "0004_user_preferences"
    await storage.dispose()


@pytest.mark.asyncio
async def test_portability_relocation(tmp_path: Path):
    original = tmp_path / "original"
    relocated = tmp_path / "relocated"
    original.mkdir()

    storage = Storage(original)
    await storage.initialize()
    await create_test_schema(storage)
    async with storage.begin() as session:
        session.add(StorageTestItem(name="survives"))
    await storage.dispose()

    shutil.copytree(original, relocated)
    relocated_storage = Storage(relocated)
    await relocated_storage.initialize()
    async with relocated_storage.session() as session:
        result = await session.execute(text("SELECT name FROM storage_test_item"))
        assert result.scalar_one() == "survives"
    await relocated_storage.dispose()


@pytest.mark.asyncio
async def test_consistent_wal_backup(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    await create_test_schema(storage)

    async with storage.engine.begin() as connection:
        await connection.execute(text("PRAGMA journal_mode=WAL"))
        await connection.execute(text("INSERT INTO storage_test_item (name) VALUES ('wal-data')"))

    storage._create_backup()
    backups = list((tmp_path / ".storage" / "backups").glob("*.db"))
    assert len(backups) == 1

    with sqlite3.connect(backups[0]) as connection:
        name = connection.execute("SELECT name FROM storage_test_item").fetchone()[0]
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    assert name == "wal-data"
    assert integrity == "ok"
    if os.name != "nt":
        assert (tmp_path / ".storage" / "backups").stat().st_mode & 0o777 == 0o700
        assert backups[0].stat().st_mode & 0o777 == 0o600
    await storage.dispose()


def write_test_migrations(directory: Path, revisions: dict[str, str]) -> None:
    versions = directory / "versions"
    versions.mkdir(parents=True)
    (directory / "env.py").write_text(
        """
from alembic import context
from appdaemon.storage import metadata

def run_migrations(connection):
    context.configure(connection=connection, target_metadata=metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()

run_migrations(context.config.attributes["connection"])
""",
        encoding="utf-8",
    )
    for revision, source in revisions.items():
        (versions / f"{revision}.py").write_text(source, encoding="utf-8")


@pytest.mark.asyncio
async def test_multiple_schema_and_data_migrations_preserve_data(tmp_path: Path):
    migrations = tmp_path / "migrations"
    old_revision = """
revision = "0001_test"
down_revision = None
branch_labels = None
depends_on = None

def upgrade():
    from alembic import op
    import sqlalchemy as sa
    op.create_table("review_item", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("name", sa.String(), nullable=False))

def downgrade():
    pass
"""
    write_test_migrations(migrations, {"0001_test": old_revision})

    storage = Storage(tmp_path, migration_directory=migrations)
    await storage.initialize()
    with sqlite3.connect(storage.database_path) as connection:
        connection.execute("INSERT INTO review_item (name) VALUES ('preserved')")
    await storage.dispose()

    next_revision = """
revision = "0002_test"
down_revision = "0001_test"
branch_labels = None
depends_on = None

def upgrade():
    from alembic import op
    import sqlalchemy as sa
    with op.batch_alter_table("review_item") as batch_op:
        batch_op.add_column(sa.Column("age", sa.Integer(), nullable=False, server_default="0"))

def downgrade():
    pass
"""
    data_revision = """
revision = "0003_test"
down_revision = "0002_test"
branch_labels = None
depends_on = None

def upgrade():
    from alembic import op
    op.execute("UPDATE review_item SET age = id * 10")

def downgrade():
    pass
"""
    (migrations / "versions" / "0002_test.py").write_text(next_revision, encoding="utf-8")
    (migrations / "versions" / "0003_test.py").write_text(data_revision, encoding="utf-8")

    upgraded = Storage(tmp_path, migration_directory=migrations)
    await upgraded.initialize()
    with sqlite3.connect(upgraded.database_path) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(review_item)")}
        name, age = connection.execute("SELECT name, age FROM review_item").fetchone()
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]

    assert columns == {"id", "name", "age"}
    assert name == "preserved"
    assert age == 10
    assert revision == "0003_test"

    backup_count = len(list((tmp_path / ".storage" / "backups").glob("*.db")))
    await upgraded.dispose()
    await upgraded.start()
    await upgraded.dispose()
    assert len(list((tmp_path / ".storage" / "backups").glob("*.db"))) == backup_count


@pytest.mark.asyncio
async def test_failed_migration_keeps_database_and_creates_backup(tmp_path: Path):
    migrations = tmp_path / "migrations"
    old_revision = """
revision = "0001_fail"
down_revision = None
branch_labels = None
depends_on = None

def upgrade():
    from alembic import op
    import sqlalchemy as sa
    op.create_table("keep_item", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("name", sa.String(), nullable=False))

def downgrade():
    pass
"""
    write_test_migrations(migrations, {"0001_fail": old_revision})
    storage = Storage(tmp_path, migration_directory=migrations)
    await storage.initialize()
    with sqlite3.connect(storage.database_path) as connection:
        connection.execute("INSERT INTO keep_item (name) VALUES ('original')")
    await storage.dispose()

    failure_revision = """
revision = "0002_fail"
down_revision = "0001_fail"
branch_labels = None
depends_on = None

def upgrade():
    from alembic import op
    op.execute("THIS IS NOT VALID SQL")

def downgrade():
    pass
"""
    (migrations / "versions" / "0002_fail.py").write_text(failure_revision, encoding="utf-8")

    failed = Storage(tmp_path, migration_directory=migrations)
    with pytest.raises(StorageError, match="migration failed"):
        await failed.initialize()

    with sqlite3.connect(failed.database_path) as connection:
        name = connection.execute("SELECT name FROM keep_item").fetchone()[0]
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]

    assert name == "original"
    assert revision == "0001_fail"
    assert integrity == "ok"
    backups = list((tmp_path / ".storage" / "backups").glob("*.db"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT name FROM keep_item").fetchone()[0] == "original"


def test_malformed_and_secret_storage_urls(tmp_path: Path):
    with pytest.raises(StorageError, match="Malformed SQLite storage URL"):
        Storage(tmp_path, "sqlite+aiosqlite://localhost/appdaemon.db")
    with pytest.raises(StorageError, match="Malformed SQLite storage URL"):
        Storage(tmp_path, "sqlite+aiosqlite://relative.db")

    secret = SecretStr("sqlite+aiosqlite:///appdaemon.db")
    config = StorageConfig(url=secret)
    storage = Storage(tmp_path, config.url)
    assert storage.database_path == tmp_path / ".storage" / "appdaemon.db"
    assert "appdaemon.db" not in str(config.model_dump(mode="python"))


def test_separate_processes_initialize_fresh_database_without_conflicts(tmp_path: Path):
    code = textwrap.dedent(
        """
        import asyncio
        import sys
        from appdaemon.storage import Storage

        async def main():
            storage = Storage(sys.argv[1])
            await storage.initialize()
            async with storage.begin() as session:
                await session.execute(__import__("sqlalchemy").text(
                    "CREATE TABLE IF NOT EXISTS process_test (id INTEGER PRIMARY KEY)"
                ))
            await storage.dispose()

        asyncio.run(main())
        """
    )

    processes = [
        subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for _ in range(4)
    ]
    results = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=60)
        results.append((process.returncode, stdout.decode(), stderr.decode()))

    assert all(returncode == 0 for returncode, _, _ in results), results
    with sqlite3.connect(tmp_path / ".storage" / "appdaemon.db") as connection:
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    assert revision == "0004_user_preferences"


def test_separate_processes_upgrade_existing_database_once(tmp_path: Path):
    migrations = tmp_path / "migrations"
    old_revision = """
revision = "0001_process"
down_revision = None
branch_labels = None
depends_on = None

def upgrade():
    from alembic import op
    import sqlalchemy as sa
    op.create_table("process_item", sa.Column("id", sa.Integer(), primary_key=True),
                    sa.Column("name", sa.String(), nullable=False))

def downgrade():
    pass
"""
    write_test_migrations(migrations, {"0001_process": old_revision})

    initial = Storage(tmp_path, migration_directory=migrations)
    asyncio.run(initial.start())
    asyncio.run(initial.stop())

    next_revision = """
revision = "0002_process"
down_revision = "0001_process"
branch_labels = None
depends_on = None

def upgrade():
    from alembic import op
    import sqlalchemy as sa
    with op.batch_alter_table("process_item") as batch_op:
        batch_op.add_column(sa.Column("value", sa.Integer(), nullable=False, server_default="0"))

def downgrade():
    pass
"""
    (migrations / "versions" / "0002_process.py").write_text(next_revision, encoding="utf-8")

    code = textwrap.dedent(
        """
        import asyncio
        import sys
        from appdaemon.storage import Storage

        async def main():
            storage = Storage(sys.argv[1], migration_directory=sys.argv[2])
            await storage.initialize()
            await storage.dispose()

        asyncio.run(main())
        """
    )
    processes = [
        subprocess.Popen([sys.executable, "-c", code, str(tmp_path), str(migrations)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for _ in range(4)
    ]
    results = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=60)
        results.append((process.returncode, stdout.decode(), stderr.decode()))

    assert all(returncode == 0 for returncode, _, _ in results), results
    with sqlite3.connect(tmp_path / ".storage" / "appdaemon.db") as connection:
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        columns = {row[1] for row in connection.execute("PRAGMA table_info(process_item)")}
    assert revision == "0002_process"
    assert columns == {"id", "name", "value"}
    backups = list((tmp_path / ".storage" / "backups").glob("*.db"))
    assert len(backups) == 1


def test_absolute_database_path_is_locked_across_config_directories(tmp_path: Path):
    database = tmp_path / "shared" / "shared.db"
    database.parent.mkdir()
    url = f"sqlite+aiosqlite:///{database.as_posix()}"
    code = textwrap.dedent(
        """
        import asyncio
        import sys
        from appdaemon.storage import Storage

        async def main():
            storage = Storage(sys.argv[1], sys.argv[2])
            await storage.initialize()
            await storage.dispose()

        asyncio.run(main())
        """
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path / f"config-{index}"), url],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for index in range(2)
    ]

    results = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=60)
        results.append((process.returncode, stdout.decode(), stderr.decode()))
    assert all(returncode == 0 for returncode, _, _ in results), results
    with sqlite3.connect(database) as connection:
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    assert revision == "0004_user_preferences"
