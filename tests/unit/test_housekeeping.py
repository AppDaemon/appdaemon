import asyncio
import logging
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import appdaemon.auth as auth_module
import pytest
from appdaemon.auth import AuthManager, AuthSession
from appdaemon.housekeeping import Housekeeping
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.storage import Storage
from pydantic import ValidationError
from sqlalchemy import select


@pytest.mark.asyncio
async def test_retention_and_atomic_activity(tmp_path, monkeypatch, caplog):
    now = datetime(2026, 1, 10, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(session_idle_timeout=60, session_retention=100))
    await auth.initialize()
    try:
        user = await auth.create_user("test", "Test", password="a long test password")
        active, credential = await auth.login("test", "a long test password")
        assert active.credential_id
        async with storage.begin() as db:
            for name, expires, last, revoked in [
                ("absolute-old", now - timedelta(seconds=100), now, None),
                ("absolute-new", now - timedelta(seconds=99), now, None),
                ("idle-old", None, now - timedelta(seconds=160), None),
                ("idle-new", None, now - timedelta(seconds=159), None),
                ("revoked-old", None, now, now - timedelta(seconds=100)),
                ("revoked-new", now - timedelta(seconds=500), now, now - timedelta(seconds=99)),
            ]:
                db.add(AuthSession(id=name, user_id=user.id, credential_hash=name, created_at=now - timedelta(days=20), expires_at=expires, last_activity_at=last, revoked_at=revoked))
        with caplog.at_level(logging.INFO):
            await auth.revoke_session("revoked-new")
            audit = [record.message for record in caplog.records if "auth.session.revoked" in record.message]
            assert audit
            assert await auth.cleanup_expired_sessions() == 3
            assert await auth.cleanup_expired_sessions() == 0
            assert [record.message for record in caplog.records if "auth.session.revoked" in record.message] == audit
        async with storage.session() as db:
            ids = set((await db.scalars(select(AuthSession.id))).all())
        assert ids == {active.credential_id, "absolute-new", "idle-new", "revoked-new"}
        assert await auth.validate_session(credential) is not None
        async with auth._security_lock:
            refresh = asyncio.create_task(auth.record_session_activity(credential))
            cleanup = asyncio.create_task(auth.cleanup_expired_sessions())
            await asyncio.sleep(0)
        assert await refresh
        assert await cleanup == 0
        assert await auth.validate_session(credential) is not None
        await auth.revoke_session(active.credential_id)
        assert await auth.validate_session(credential) is None
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.asyncio
async def test_zero_retention_and_nonexpiring_session(tmp_path, monkeypatch):
    now = datetime(2026, 1, 10, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(session_idle_timeout=0, session_max_lifetime=0, session_retention=0))
    await auth.initialize()
    try:
        await auth.create_user("test", "Test", password="a long test password")
        active, credential = await auth.login("test", "a long test password")
        now += timedelta(days=100)
        assert await auth.cleanup_expired_sessions() == 0
        assert await auth.validate_session(credential) is not None
        await auth.revoke_session(active.credential_id)
        assert await auth.validate_session(credential) is None
        assert await auth.cleanup_expired_sessions() == 1
        retained, _ = await auth.login("test", "a long test password")
        await auth.revoke_session(retained.credential_id)
        auth._session_retention = 10**30
        assert await auth.cleanup_expired_sessions() == 0
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.parametrize("value", [-1, True, 1.5, "12"])
def test_invalid_retention(value):
    with pytest.raises(ValidationError):
        AuthConfig(session_retention=value)


@pytest.mark.asyncio
async def test_upgrade_existing_auth_database_preserves_sessions(tmp_path):
    source = Path(auth_module.__file__).parent / "migrations"
    old_migrations = tmp_path / "old-migrations"
    (old_migrations / "versions").mkdir(parents=True)
    shutil.copy(source / "env.py", old_migrations / "env.py")
    for name in ("0001_baseline.py", "0002_authentication.py"):
        shutil.copy(source / "versions" / name, old_migrations / "versions" / name)
    storage = Storage(tmp_path, migration_directory=old_migrations)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("test", "Test", password="a long test password")
    session, credential = await auth.login("test", "a long test password")
    await auth.dispose()
    await storage.dispose()
    upgraded = Storage(tmp_path)
    await upgraded.initialize()
    auth = AuthManager(upgraded)
    await auth.initialize()
    try:
        assert (await auth.validate_session(credential)).credential_id == session.credential_id
        with sqlite3.connect(upgraded.database_path) as db:
            indexes = {row[1] for row in db.execute("PRAGMA index_list(auth_sessions)")}
        assert {"ix_auth_sessions_revoked_at", "ix_auth_sessions_last_activity_at"} <= indexes
    finally:
        await auth.dispose()
        await upgraded.dispose()


@pytest.mark.asyncio
async def test_preferences_migration_preserves_existing_authentication_data(tmp_path):
    source = Path(auth_module.__file__).parent / "migrations"
    old_migrations = tmp_path / "old-migrations"
    (old_migrations / "versions").mkdir(parents=True)
    shutil.copy(source / "env.py", old_migrations / "env.py")
    for name in ("0001_baseline.py", "0002_authentication.py", "0003_session_housekeeping_indexes.py"):
        shutil.copy(source / "versions" / name, old_migrations / "versions" / name)

    storage = Storage(tmp_path, migration_directory=old_migrations)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    user = await auth.create_user("migration-user", "Migration user", password="a long test password")
    group = await auth.create_group("migration-readers", "Migration readers")
    await auth.assign_group_capability(group.id, "state.read")
    await auth.add_user_to_group(user.id, group.id)
    session, session_credential = await auth.login("migration-user", "a long test password")
    token, token_credential = await auth.create_access_token(user.id, "migration token", capabilities={"state.read"})
    await auth.dispose()
    await storage.dispose()

    tables = ("auth_users", "auth_user_groups", "auth_access_tokens", "auth_sessions")
    database_path = storage.database_path
    assert database_path is not None
    with sqlite3.connect(database_path) as db:
        before = {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in tables}
        assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0003_session_indexes"

    upgraded = Storage(tmp_path)
    await upgraded.initialize()
    try:
        upgraded_path = upgraded.database_path
        assert upgraded_path is not None
        with sqlite3.connect(upgraded_path) as db:
            assert db.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0004_user_preferences"
            assert {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in tables} == before
            assert db.execute("SELECT COUNT(*) FROM auth_user_preferences").fetchone()[0] == 0
        auth = AuthManager(upgraded)
        await auth.initialize()
        try:
            restored_session = await auth.validate_session(session_credential)
            restored_token = await auth.validate_access_token(token_credential)
            assert restored_session is not None and restored_session.credential_id == session.credential_id
            assert restored_token is not None and restored_token.credential_id == token.id
            assert (await auth.login("migration-user", "a long test password"))[0].user_id == user.id
        finally:
            await auth.dispose()
    finally:
        await upgraded.dispose()


@pytest.mark.asyncio
async def test_housekeeping_start_periodic_failure_and_shutdown(caplog):
    calls = []
    periodic = asyncio.Event()

    async def broken():
        calls.append("broken")
        raise ValueError("failure")

    async def good():
        calls.append("good")
        if calls.count("good") == 2:
            periodic.set()
        return 0

    runner = Housekeeping(logging.getLogger("test.housekeeping"), interval=0.001)
    runner.register("broken", broken)
    runner.register("good", good)
    await runner.start()
    assert calls == ["broken", "good"]
    await asyncio.wait_for(periodic.wait(), 2)
    await runner.stop()
    assert runner._task is None
    assert "Housekeeping broken failed" in caplog.text


@pytest.mark.asyncio
async def test_housekeeping_serializes_runs_and_cancels_active_work():
    entered, release = asyncio.Event(), asyncio.Event()
    running = 0
    maximum = 0

    async def work():
        nonlocal running, maximum
        running += 1
        maximum = max(maximum, running)
        entered.set()
        try:
            await release.wait()
        finally:
            running -= 1
        return 0

    runner = Housekeeping(logging.getLogger("test.housekeeping"), interval=0.001)
    runner.register("work", work)
    first = asyncio.create_task(runner.run_once())
    await asyncio.wait_for(entered.wait(), 2)
    second = asyncio.create_task(runner.run_once())
    await asyncio.sleep(0)
    assert running == 1
    release.set()
    await asyncio.gather(first, second)
    entered.clear()
    release.set()
    await runner.start()
    release.clear()
    entered.clear()
    await asyncio.wait_for(entered.wait(), 2)
    await runner.stop()
    assert running == 0
    assert maximum == 1
