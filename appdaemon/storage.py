import asyncio
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, BinaryIO

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy import create_engine, event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool


class Base(DeclarativeBase):
    """Shared declarative base for future core and extension-managed models."""


metadata = Base.metadata
_storage_session: ContextVar[AsyncSession | None] = ContextVar("storage_session_lease", default=None)


class _SuppressSQLiteDebug(logging.Filter):
    """SQLite driver debug records include bound credentials and password hashes."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno > logging.DEBUG


class StorageError(RuntimeError):
    pass


class StorageShutdownError(StorageError):
    pass


class DatabaseOwnershipError(StorageError):
    pass


class DatabaseOwnership:
    """Exclusive process ownership of a resolved SQLite database path."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path
        self.path = database_path.with_name(f".{database_path.name}.appdaemon-owner.lock")
        self._file: BinaryIO | None = None

    def acquire(self) -> None:
        if self._file is not None:
            raise DatabaseOwnershipError("Database ownership is already held")
        if self.database_path.exists() and self.database_path.stat().st_nlink > 1:
            raise DatabaseOwnershipError("SQLite databases with multiple hard links are not supported")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(self.path, flags, 0o600)
        lock = os.fdopen(descriptor, "r+b", buffering=0)
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                lock.write(b"\0")
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            lock.close()
            raise DatabaseOwnershipError(f"The authentication database is owned by another AppDaemon or offline operation: {self.path}") from error
        self._file = lock

    def release(self) -> None:
        if self._file is None:
            return
        lock, self._file = self._file, None
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        finally:
            lock.close()


class Storage:
    """Database-backed persistence for AppDaemon core."""

    def __init__(
        self,
        config_dir: str | os.PathLike[str],
        url: str | SecretStr | None = None,
        *,
        logger: logging.Logger | None = None,
        migration_directory: str | os.PathLike[str] | None = None,
    ) -> None:
        for logger_name in ("aiosqlite", "sqlalchemy.engine.Engine"):
            sqlite_logger = logging.getLogger(logger_name)
            if not any(isinstance(item, _SuppressSQLiteDebug) for item in sqlite_logger.filters):
                sqlite_logger.addFilter(_SuppressSQLiteDebug())
        self.config_dir = Path(config_dir).resolve()
        self.storage_dir = self.config_dir / ".storage"
        self.logger = logger or logging.getLogger("AppDaemon.Storage")
        self.url = self._resolve_url(url)
        self.database_path = self._database_path()
        self.engine: AsyncEngine | None = None
        self.session_factory: async_sessionmaker[AsyncSession] | None = None
        self.metadata = metadata
        self._initialized = False
        self._closing = False
        self._sessions: set[AsyncSession] = set()
        self._connections: set[object] = set()
        self._closers: set[asyncio.Task[None]] = set()
        self._lease_errors: list[str] = []
        self._migration_task: asyncio.Task[None] | None = None
        self._dispose_task: asyncio.Task[None] | None = None
        self._engine_admission = {"retired": False}
        self.migration_directory = Path(migration_directory).resolve() if migration_directory is not None else Path(__file__).resolve().parent / "migrations"

    def _resolve_url(self, configured_url: str | SecretStr | None) -> str:
        url = configured_url if isinstance(configured_url, str) else configured_url.get_secret_value() if configured_url is not None else "sqlite+aiosqlite:///appdaemon.db"

        if "://" not in url:
            raise StorageError("Storage URL must include a database driver, for example sqlite+aiosqlite:///...")

        if not url.startswith("sqlite+aiosqlite:"):
            raise StorageError("Unsupported storage database engine. AppDaemon currently supports sqlite+aiosqlite only.")

        prefix = "sqlite+aiosqlite:///"
        if not url.startswith(prefix):
            raise StorageError("Malformed SQLite storage URL. Use sqlite+aiosqlite:///relative.db or an absolute SQLite path.")

        database = url[len(prefix) :]
        if database == "":
            raise StorageError("SQLite storage URL must specify a database path.")
        path = Path(database)
        if not path.is_absolute():
            path = self.storage_dir / path
        if "?" in str(path) or "%" in str(path):
            raise StorageError("SQLite storage paths with question marks or percent signs are not supported.")

        return f"{prefix}{path.as_posix()}"

    def _database_path(self) -> Path | None:
        prefix = "sqlite+aiosqlite:///"
        if not self.url.startswith(prefix):
            return None
        database = self.url[len(prefix) :]
        path = Path(database)
        if not path.is_absolute():
            path = Path.cwd() / path
        return path.resolve()

    def database_ownership(self) -> DatabaseOwnership:
        if self.database_path is None:
            raise StorageError("Database ownership requires a SQLite database path")
        return DatabaseOwnership(self.database_path)

    async def initialize(self) -> None:
        if self._initialized:
            return
        self._closing = False
        self._dispose_task = None

        try:
            self.storage_dir.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(self.storage_dir, 0o700)

            if self.database_path is not None:
                self.database_path.parent.mkdir(parents=True, exist_ok=True)

            self.engine = create_async_engine(
                self.url,
                poolclass=NullPool,
                hide_parameters=True,
            )
            admission = {"retired": False}
            self._engine_admission = admission

            @event.listens_for(self.engine.sync_engine, "checkout")
            def _checkout(_connection, record, _proxy) -> None:
                if admission["retired"] or (self._closing and _storage_session.get() not in self._sessions):
                    raise StorageShutdownError("Storage is retiring; new connections are not accepted")
                self._connections.add(record)

            @event.listens_for(self.engine.sync_engine, "checkin")  # codespell:ignore checkin
            def _checkin(_connection, record) -> None:
                self._connections.discard(record)

            @event.listens_for(self.engine.sync_engine, "connect")
            def _set_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            self.session_factory = async_sessionmaker(
                bind=self.engine,
                expire_on_commit=False,
                class_=AsyncSession,
            )

            migration = asyncio.create_task(asyncio.to_thread(self._run_migrations), name="storage migrations")
            self._migration_task = migration
            try:
                await asyncio.shield(migration)
            except asyncio.CancelledError:
                while not migration.done():
                    try:
                        await asyncio.shield(migration)
                    except asyncio.CancelledError:
                        continue
                migration.result()
                raise
            if os.name != "nt" and self.database_path is not None and self.database_path.exists():
                os.chmod(self.database_path, 0o600)
            async with self.engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            self._initialized = True
            self.logger.info("Database storage initialized")
        except BaseException:
            await self._dispose_engine()
            raise

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        if self._closing:
            raise StorageShutdownError("Storage is retiring; new sessions are not accepted")
        if not self._initialized or self.session_factory is None:
            raise StorageError("Storage is not initialized")
        session = self.session_factory()

        @event.listens_for(session.sync_session, "after_transaction_create")
        def prevent_new_transaction(_session, transaction) -> None:
            if self._closing and transaction.parent is None:
                raise StorageShutdownError("Storage is retiring; new transactions are not accepted")

        self._sessions.add(session)
        token = _storage_session.set(session)
        try:
            yield session
        finally:
            closer = asyncio.create_task(session.close(), name="storage session closure")
            self._closers.add(closer)

            def finished(task: asyncio.Task[None]) -> None:
                self._closers.discard(task)
                if task.cancelled() or task.exception() is not None:
                    self._lease_errors.append("session closure failed")
                    self.logger.error("Storage session closure failed; retirement is unsafe")
                else:
                    self._sessions.discard(session)

            closer.add_done_callback(finished)
            try:
                await asyncio.shield(closer)
            finally:
                _storage_session.reset(token)

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncSession]:
        async with self.session() as session:
            async with session.begin():
                yield session

    async def dispose(self) -> None:
        """Close admission and drain leases for three seconds; never discard active writes."""
        self.close_admission()
        if self._dispose_task is None or (self._dispose_task.done() and self._dispose_task.exception() is not None):
            self._dispose_task = asyncio.create_task(self._drain_and_dispose(), name="storage disposal")
        await asyncio.shield(self._dispose_task)

    def close_admission(self) -> None:
        self._closing = True

    async def _drain_and_dispose(self) -> None:
        deadline = asyncio.get_running_loop().time() + 3
        while self._sessions or self._connections or self._closers or (self._migration_task is not None and not self._migration_task.done()):
            if asyncio.get_running_loop().time() >= deadline:
                self.logger.error("Storage shutdown is incomplete: sessions=%s connections=%s", len(self._sessions), len(self._connections))
                raise StorageShutdownError("Outstanding storage leases prevent safe retirement")
            await asyncio.sleep(0.01)
        if self._lease_errors:
            raise StorageShutdownError("Storage session cleanup failed")
        self._engine_admission["retired"] = True
        await self._dispose_engine()
        self._initialized = False

    async def start(self) -> None:
        await self.initialize()

    async def stop(self) -> None:
        await self.dispose()

    async def _dispose_engine(self) -> None:
        if self.engine is not None:
            await self.engine.dispose()
            self.engine = None
        self.session_factory = None

    def _run_migrations(self) -> None:
        if self.engine is None:
            raise StorageError("Storage engine is not initialized")

        migrations_dir = self.migration_directory
        config = Config()
        config.set_main_option("script_location", str(migrations_dir))
        config.set_main_option("sqlalchemy.url", self.url)

        script = ScriptDirectory.from_config(config)
        heads = set(script.get_heads())
        if len(heads) != 1:
            raise StorageError("Storage migration configuration must have exactly one head revision.")

        database_path = self.database_path
        if database_path is None:
            raise StorageError("SQLite migration requires a database path.")
        lock_file = database_path.with_name(f".{database_path.name}.migration.lock")
        with lock_file.open("a+b") as lock:
            if os.name != "nt":
                os.chmod(lock_file, 0o600)
            if not self._acquire_lock(lock):
                raise StorageError("Timed out waiting for another AppDaemon process to finish storage migrations.")
            try:
                sync_engine = create_engine(
                    f"sqlite+pysqlite:///{database_path.as_posix()}",
                    connect_args={"timeout": 30},
                )
                try:

                    @event.listens_for(sync_engine, "connect")
                    def _set_migration_foreign_keys(dbapi_connection, _connection_record) -> None:
                        cursor = dbapi_connection.cursor()
                        cursor.execute("PRAGMA foreign_keys=ON")
                        cursor.close()

                    with sync_engine.begin() as connection:
                        context = MigrationContext.configure(connection)
                        current = context.get_current_revision()
                        if current is not None:
                            try:
                                known_revision = script.get_revision(current) is not None
                            except Exception:
                                known_revision = False
                            if not known_revision:
                                raise StorageError(
                                    f"The storage database uses an unknown or incompatible migration revision {current!r}. Automatic downgrades or mixed database revisions are not supported."
                                )

                        head = next(iter(heads))
                        if current == head:
                            self.logger.debug("Storage database schema is current")
                            return

                        if current is not None:
                            self._create_backup()

                        config.attributes["connection"] = connection
                        try:
                            command.upgrade(config, "head")
                        except Exception as exc:
                            if isinstance(exc, StorageError):
                                raise
                            raise StorageError("Storage migration failed. The migration transaction was not applied; review the migration logs and database backup before retrying.") from exc
                finally:
                    sync_engine.dispose()
            finally:
                self._release_lock(lock)

    def _create_backup(self) -> None:
        if self.database_path is None:
            return
        backup_dir = self.storage_dir / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            os.chmod(backup_dir, 0o700)

        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = backup_dir / f"appdaemon-{timestamp}-{os.getpid()}.db"
        source = sqlite3.connect(str(self.database_path), timeout=30)
        destination = sqlite3.connect(str(backup_path), timeout=30)
        try:
            source.backup(destination)
            integrity = destination.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise StorageError("The pre-migration SQLite backup failed its integrity check.")
        except Exception:
            backup_path.unlink(missing_ok=True)
            raise
        finally:
            destination.close()
            source.close()
        if os.name != "nt":
            os.chmod(backup_path, 0o600)
        self.logger.info("Created pre-migration storage backup")

    @staticmethod
    def _acquire_lock(lock_file) -> bool:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                if os.name == "nt":
                    import msvcrt

                    lock_file.seek(0)
                    lock_file.write(b"\0")
                    lock_file.flush()
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except (BlockingIOError, OSError):
                time.sleep(0.1)
        return False

    @staticmethod
    def _release_lock(lock_file) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
