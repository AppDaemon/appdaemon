import ast
import asyncio
import json
import shutil
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import appdaemon.auth as auth_module
import pytest
from appdaemon.auth import (
    AuthConfigurationError,
    AuthContext,
    AuthenticationError,
    AuthManager,
    AuthorizationError,
    AuthSession,
    PasswordPolicyError,
    ProtectedAdministratorError,
)
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.models.config.log import AppDaemonFullLogConfig
from appdaemon.models.config.yaml import MainConfig
from appdaemon.storage import Storage
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.ci
@pytest.mark.asyncio
async def test_credential_mutation_rechecks_actor_and_owner_under_lock(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig())
    await auth.initialize()
    try:
        await auth.bootstrap_administrator("admin", "an administrator password")
        await auth.create_user("alice", "Alice", password="a long test password")
        await auth.create_group("readers", "Readers")
        await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
        await auth.add_user_to_group((await auth.get_user("alice"))["id"], (await auth.get_group("readers"))["id"])
        actor, _ = await auth.login("alice", "a long test password")
        assert actor.credential_id is not None
        async with auth._security_lock:
            revoke = asyncio.create_task(auth.revoke_session(actor.credential_id))
            await asyncio.sleep(0)
            create = asyncio.create_task(auth.create_access_token((await auth.get_user("alice"))["id"], "late", capabilities=["state.read"], actor=actor))
            await asyncio.sleep(0)
        await revoke
        with pytest.raises(AuthorizationError):
            await create
        actor, _ = await auth.login("alice", "a long test password")
        async with auth._security_lock:
            remove = asyncio.create_task(auth.remove_group_capability((await auth.get_group("readers"))["id"], "state.read"))
            await asyncio.sleep(0)
            create = asyncio.create_task(auth.create_access_token((await auth.get_user("alice"))["id"], "excess", capabilities=["state.read"], actor=actor))
            await asyncio.sleep(0)
        await remove
        with pytest.raises(auth_module.AuthError, match="exceed"):
            await create
        admin, _ = await auth.login("admin", "an administrator password")
        assert admin.credential_id is not None
        async with auth._security_lock:
            revoke = asyncio.create_task(auth.revoke_session(admin.credential_id))
            await asyncio.sleep(0)
            create_group = asyncio.create_task(auth.create_group("late-group", "Late", actor=admin))
            await asyncio.sleep(0)
        await revoke
        with pytest.raises(AuthorizationError):
            await create_group
        assert all(group["name"] != "late-group" for group in await auth.list_groups())
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["managed", "managed_legacy"])
async def test_managed_mode_fails_closed(tmp_path: Path, mode: str):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(mode=mode))
    try:
        with pytest.raises(AuthConfigurationError, match="usable interactive administrator"):
            await auth.initialize()
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.asyncio
async def test_password_authentication_and_session_lifecycle(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig())
    await auth.initialize()

    await auth.bootstrap_administrator("admin", "x" * 15)
    context = await auth.authenticate_password("admin", "x" * 15)
    assert context.has_capability("auth.manage")

    session, credential = await auth.login("admin", "x" * 15)
    assert (await auth.validate_session(credential)).user_id == context.user_id
    await auth.revoke_session(session.credential_id)
    assert await auth.validate_session(credential) is None

    await storage.dispose()


@pytest.mark.ci
@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["login", "authenticate_password"])
async def test_password_authentication_rejects_username_renamed_during_verification(tmp_path: Path, monkeypatch, method: str):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    try:
        user = await auth.create_user("original", "Original", password="a long test password")
        verified, resume = asyncio.Event(), asyncio.Event()
        verify_password = auth.verify_password

        async def pause_verification(password, encoded):
            result = await verify_password(password, encoded)
            verified.set()
            await resume.wait()
            return result

        monkeypatch.setattr(auth, "verify_password", pause_verification)
        attempt = asyncio.create_task(getattr(auth, method)("original", "a long test password"))
        try:
            await asyncio.wait_for(verified.wait(), 5)
            await auth.rename_user(user.id, "renamed")
            await auth.create_user("original", "Replacement", password="a different long password")
        finally:
            resume.set()
        with pytest.raises(AuthenticationError):
            await asyncio.wait_for(attempt, 5)
        monkeypatch.setattr(auth, "verify_password", verify_password)
        with pytest.raises(AuthenticationError):
            await getattr(auth, method)("original", "a long test password")
        result = await getattr(auth, method)("renamed", "a long test password")
        context = result[0] if method == "login" else result
        assert context.user_id == user.id
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.ci
@pytest.mark.asyncio
async def test_uuid_renames_preserve_credentials_relationships_and_name_reuse(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    try:
        admin = await auth.bootstrap_administrator("admin", "an administrator password")
        user = await auth.create_user("alice", "Alice", password="a long test password")
        group = await auth.create_group("readers", "Readers")
        await auth.assign_group_capability(group.id, "state.read")
        await auth.add_user_to_group(user.id, group.id)
        interactive, cookie = await auth.login("alice", "a long test password")
        token, credential = await auth.create_access_token(user.id, "reader", capabilities={"state.read"})

        await auth.rename_user(user.id, "alicia")
        await auth.rename_group(group.id, "viewers")
        renamed = await auth.get_user_by_id(user.id)
        assert renamed["username"] == "alicia"
        assert renamed["groups"][0]["id"] == group.id
        assert renamed["groups"][0]["name"] == "viewers"
        assert renamed["capabilities"] == ["state.read"]
        session_context = await auth.validate_session(cookie)
        token_context = await auth.validate_access_token(credential)
        assert session_context is not None and session_context.credential_id == interactive.credential_id
        assert token_context is not None and token_context.credential_id == token.id
        assert session_context.principal == token_context.principal == f"user:{user.id}"
        assert token_context.effective_capabilities == {"state.read"}
        assert (await auth.describe_identity(token_context))["username"] == "alicia"
        with pytest.raises(AuthenticationError):
            await auth.login("alice", "a long test password")
        new_session, _ = await auth.login("alicia", "a long test password")
        assert new_session.user_id == user.id

        replacement = await auth.create_user("alice", "Replacement", password="another long password")
        replacement_group = await auth.create_group("readers", "Replacement")
        replacement_session, _ = await auth.login("alice", "another long password")
        assert replacement_session.user_id == replacement.id
        await auth.update_user(user.id, "Original")
        await auth.update_group(group.id, "Original")
        assert (await auth.get_user_by_id(replacement.id))["display_name"] == "Replacement"
        assert (await auth.get_group_by_id(replacement_group.id))["description"] == "Replacement"
        await auth.delete_group(group.id)
        with pytest.raises(AuthenticationError):
            await auth.rename_group(group.id, "someone")
        assert (await auth.get_group("readers"))["id"] == replacement_group.id
        await auth.delete_user(user.id)
        with pytest.raises(AuthenticationError):
            await auth.rename_user(user.id, "someone")
        assert (await auth.get_user("alice"))["id"] == replacement.id

        with pytest.raises(ProtectedAdministratorError):
            await auth.rename_group(auth_module.ADMINISTRATORS_GROUP_ID, "not-admins")
        with pytest.raises(ProtectedAdministratorError):
            await auth.disable_user(admin.id)
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.ci
@pytest.mark.asyncio
async def test_rename_validation_uniqueness_and_atomic_competition(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    try:
        first = await auth.create_user("first", "First")
        second = await auth.create_user("second", "Second")
        first_group = await auth.create_group("first-group", "")
        second_group = await auth.create_group("second-group", "")
        for invalid in ("", " surrounding ", "x" * 256):
            with pytest.raises(auth_module.CredentialSafetyError):
                await auth.rename_user(first.id, invalid)
            with pytest.raises(auth_module.CredentialSafetyError):
                await auth.rename_group(first_group.id, invalid)
        results = await asyncio.gather(
            auth.rename_user(first.id, "shared"),
            auth.rename_user(second.id, "shared"),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 1
        assert sum(isinstance(result, auth_module.AuthError) for result in results) == 1
        results = await asyncio.gather(
            auth.rename_group(first_group.id, "shared-group"),
            auth.rename_group(second_group.id, "shared-group"),
            return_exceptions=True,
        )
        assert sum(result is None for result in results) == 1
        assert sum(isinstance(result, auth_module.AuthError) for result in results) == 1
        await auth.rename_user(first.id, "SHARED")
        assert (await auth.get_user("SHARED"))["id"] == first.id
        other = AuthManager(storage, runtime_lifecycle=False)
        await other.initialize()
        try:
            results = await asyncio.gather(
                auth.rename_user(first.id, "database-race"),
                other.rename_user(second.id, "database-race"),
                return_exceptions=True,
            )
            assert sum(result is None for result in results) == 1
            assert sum(isinstance(result, auth_module.AuthError) for result in results) == 1
            assert sum(user["username"] == "database-race" for user in await auth.list_users()) == 1
        finally:
            await other.dispose()
        await auth.rename_user(first.id, "caf\u00e9")
        await auth.rename_user(second.id, "cafe\u0301")
        assert (await auth.get_user("caf\u00e9"))["id"] == first.id
        assert (await auth.get_user("cafe\u0301"))["id"] == second.id
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.asyncio
async def test_bootstrap_rolls_back_user_and_membership_on_failure(tmp_path: Path, monkeypatch):
    storage = Storage(tmp_path)
    await storage.initialize()
    logger = MagicMock()
    auth = AuthManager(storage, logger=logger)
    await auth.initialize()
    audit = auth._audit

    async def fail_membership_audit(session, action, **kwargs):
        if action == auth_module._AuditAction.MEMBERSHIP_CHANGED:
            raise RuntimeError("simulated audit failure")
        await audit(session, action, **kwargs)

    monkeypatch.setattr(auth, "_audit", fail_membership_audit)
    with pytest.raises(RuntimeError, match="simulated audit failure"):
        await auth.bootstrap_administrator("admin", "x" * 15)
    async with storage.session() as session:
        assert await session.scalar(select(func.count()).select_from(auth_module.AuthUser)) == 0
        assert await session.scalar(select(func.count()).select_from(auth_module.user_group)) == 0
    logger.info.assert_not_called()

    monkeypatch.setattr(auth, "_audit", audit)
    user = await auth.bootstrap_administrator("admin", "x" * 15)
    assert "auth.manage" in await auth.get_user_capabilities(user.id)
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_concurrent_bootstraps_create_only_one_administrator(tmp_path: Path, monkeypatch):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    password_hash = await auth.hash_password("x" * 15)
    both_ready = asyncio.Event()
    waiting = 0

    async def synchronized_hash(_password):
        nonlocal waiting
        waiting += 1
        if waiting == 2:
            both_ready.set()
        await both_ready.wait()
        return password_hash

    monkeypatch.setattr(auth, "hash_password", synchronized_hash)
    results = await asyncio.gather(
        auth.bootstrap_administrator("first", "x" * 15),
        auth.bootstrap_administrator("second", "x" * 15),
        return_exceptions=True,
    )
    assert sum(isinstance(result, auth_module.AuthUser) for result in results) == 1
    assert sum(isinstance(result, auth_module.AuthError) for result in results) == 1
    async with storage.session() as session:
        assert await session.scalar(select(func.count()).select_from(auth_module.AuthUser)) == 1
        assert await session.scalar(select(func.count()).select_from(auth_module.user_group)) == 1
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_runtime_authorization_is_invalidated_during_mutation(tmp_path: Path, monkeypatch, cancel: bool):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("reader", "Reader")
    await auth.create_group("readers", "Readers")
    await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
    await auth.add_user_to_group((await auth.get_user("reader"))["id"], (await auth.get_group("readers"))["id"])
    _, credential = await auth.create_access_token((await auth.get_user("reader"))["id"], "token", capabilities={"state.read"})
    context = await auth.validate_access_token(credential)
    assert context is not None and context.current_validator is not None
    revision = auth.runtime_revision
    entered, resume = asyncio.Event(), asyncio.Event()
    audit = auth._audit

    async def pause_audit(session, action, **kwargs):
        if action == auth_module._AuditAction.CAPABILITY_ASSIGNED:
            entered.set()
            await resume.wait()
        await audit(session, action, **kwargs)

    monkeypatch.setattr(auth, "_audit", pause_audit)
    task = asyncio.create_task(auth.remove_group_capability((await auth.get_group("readers"))["id"], "state.read"))
    await asyncio.wait_for(entered.wait(), 5)
    assert await context.current_validator() is None
    assert auth.runtime_revision > revision
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await context.current_validator() is None
        await auth.reload_runtime_state()
        current = await context.current_validator()
        assert current is not None and current.has_capability("state.read")
    else:
        resume.set()
        await task
        current = await context.current_validator()
        assert current is not None and not current.has_capability("state.read")
    await auth.dispose()
    await storage.dispose()


@pytest.mark.ci
@pytest.mark.asyncio
async def test_runtime_recovers_after_rollback_and_fails_closed_after_publication_error(tmp_path: Path, monkeypatch):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("reader", "Reader")
    await auth.create_group("readers", "Readers")
    await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
    await auth.add_user_to_group((await auth.get_user("reader"))["id"], (await auth.get_group("readers"))["id"])
    token, credential = await auth.create_access_token((await auth.get_user("reader"))["id"], "token", capabilities={"state.read"})
    context = await auth.validate_access_token(credential)
    assert context is not None and context.current_validator is not None
    begin = storage.begin

    @asynccontextmanager
    async def failed_commit():
        async with begin() as session:

            def reject_commit(_session):
                raise RuntimeError("simulated commit failure")

            sqlalchemy_event.listen(session.sync_session, "before_commit", reject_commit, once=True)
            yield session

    monkeypatch.setattr(storage, "begin", failed_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await auth.remove_group_capability((await auth.get_group("readers"))["id"], "state.read")
    current = await context.current_validator()
    assert current is not None and current.has_capability("state.read")
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await auth.revoke_access_token(token.id)
    current = await context.current_validator()
    assert current is not None and current.has_capability("state.read")
    monkeypatch.setattr(storage, "begin", begin)
    assert await auth.validate_access_token(credential) is not None

    publish = auth._publish_runtime_state

    async def failed_publication():
        raise RuntimeError("simulated publication failure")

    monkeypatch.setattr(auth, "_publish_runtime_state", failed_publication)
    with pytest.raises(RuntimeError, match="simulated publication failure"):
        await auth.remove_group_capability((await auth.get_group("readers"))["id"], "state.read")
    assert await context.current_validator() is None
    monkeypatch.setattr(auth, "_publish_runtime_state", publish)
    await auth.reload_runtime_state()
    current = await context.current_validator()
    assert current is not None and not current.has_capability("state.read")
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_cancellation_after_commit_reloads_committed_authorization(tmp_path: Path, monkeypatch):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    user = await auth.create_user("reader", "Reader")
    await auth.create_group("readers", "Readers")
    await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
    await auth.add_user_to_group((await auth.get_user("reader"))["id"], (await auth.get_group("readers"))["id"])
    _, credential = await auth.create_access_token((await auth.get_user("reader"))["id"], "token", capabilities={"state.read"})
    context = await auth.validate_access_token(credential)
    assert context is not None and context.current_validator is not None
    committed = asyncio.Event()
    wait = asyncio.Event()
    publish = auth._publish_runtime_state
    calls = 0

    async def pause_first_publication():
        nonlocal calls
        calls += 1
        if calls == 1:
            committed.set()
            await wait.wait()
        await publish()

    monkeypatch.setattr(auth, "_publish_runtime_state", pause_first_publication)
    task = asyncio.create_task(auth.remove_group_capability((await auth.get_group("readers"))["id"], "state.read"))
    await asyncio.wait_for(committed.wait(), 5)
    assert "state.read" not in await auth.get_user_capabilities(user.id)
    assert await context.current_validator() is None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await context.current_validator() is None
    await auth.reload_runtime_state()
    current = await context.current_validator()
    assert current is not None and not current.has_capability("state.read")
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_runtime_expiration_and_session_activity(tmp_path: Path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(session_idle_timeout=10, session_max_lifetime=25))
    await auth.initialize()
    await auth.create_user("reader", "Reader", password="a long test password")
    _, credential = await auth.create_access_token((await auth.get_user("reader"))["id"], "token", expires_at=now + timedelta(seconds=12))
    token = await auth.validate_access_token(credential)
    interactive, session_credential = await auth.login("reader", "a long test password")
    assert token is not None and token.current_validator is not None
    assert interactive.current_validator is not None
    assert credential not in repr(auth._runtime)
    assert session_credential not in repr(auth._runtime)

    now += timedelta(seconds=8)
    assert await auth.record_session_activity_by_id(interactive.credential_id)
    now += timedelta(seconds=5)
    assert await token.current_validator() is None
    assert await interactive.current_validator() is not None
    now += timedelta(seconds=5)
    assert await interactive.current_validator() is None
    assert not await auth.record_session_activity_by_id(interactive.credential_id)
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_waiting_session_activity_cannot_revive_expired_session(tmp_path: Path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(session_idle_timeout=60, session_max_lifetime=0))
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    context, credential = await auth.login("user", "a long test password")
    waiting = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    auth._security_lock = ObservedLock()
    await auth._security_lock.acquire()
    now += timedelta(seconds=30)
    activity = asyncio.create_task(auth.record_session_activity_by_id(context.credential_id))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=5)
        now += timedelta(seconds=30)
    finally:
        auth._security_lock.release()
    assert not await asyncio.wait_for(activity, timeout=5)
    assert await auth.validate_session(credential) is None
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_delayed_session_activity_update_cannot_revive_expired_session(tmp_path: Path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(session_idle_timeout=60, session_max_lifetime=0))
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    context, credential = await auth.login("user", "a long test password")
    entered, resume = asyncio.Event(), asyncio.Event()
    execute = AsyncSession.execute

    async def delayed_execute(session, *args, **kwargs):
        entered.set()
        await resume.wait()
        return await execute(session, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", delayed_execute)
    now += timedelta(seconds=30)
    activity = asyncio.create_task(auth.record_session_activity_by_id(context.credential_id))
    await asyncio.wait_for(entered.wait(), timeout=5)
    now += timedelta(seconds=30)
    resume.set()
    assert not await asyncio.wait_for(activity, timeout=5)
    monkeypatch.setattr(AsyncSession, "execute", execute)
    assert await auth.validate_session(credential) is None
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_runtime_reloads_persisted_capabilities_after_restart(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.bootstrap_administrator("admin", "x" * 15)
    await auth.create_group("readers", "Readers")
    await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
    await auth.add_user_to_group((await auth.get_user("admin"))["id"], (await auth.get_group("readers"))["id"])
    _, credential = await auth.create_access_token((await auth.get_user("admin"))["id"], "token", capabilities={"state.read"})
    await auth.remove_user_from_group((await auth.get_user("admin"))["id"], (await auth.get_group("readers"))["id"])
    before = await auth.validate_access_token(credential)
    session, session_credential = await auth.login("admin", "x" * 15)
    assert before is not None and before.current_validator is not None
    assert before.effective_capabilities == {"state.read"}
    await auth.dispose()
    assert await before.current_validator() is None

    restarted = AuthManager(storage)
    await restarted.initialize()
    after = await restarted.validate_access_token(credential)
    interactive = await restarted.validate_session(session_credential)
    assert after is not None and after.effective_capabilities == before.effective_capabilities
    assert interactive is not None and interactive.credential_id == session.credential_id
    assert (await restarted.describe_identity(interactive))["is_administrator"] is True
    assert (await restarted.describe_identity(after))["is_administrator"] is False
    await restarted.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_runtime_contexts_follow_credential_and_membership_changes(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("reader", "Reader", password="a long test password")
    await auth.create_group("readers", "Readers")
    await auth.assign_group_capability((await auth.get_group("readers"))["id"], "state.read")
    await auth.add_user_to_group((await auth.get_user("reader"))["id"], (await auth.get_group("readers"))["id"])
    token_record, credential = await auth.create_access_token((await auth.get_user("reader"))["id"], "token", capabilities={"state.read"})
    token = await auth.validate_access_token(credential)
    session, _ = await auth.login("reader", "a long test password")
    assert token is not None and token.current_validator is not None and session.current_validator is not None

    await auth.set_token_capabilities(token_record.id, set())
    assert not (await token.current_validator()).has_capability("state.read")
    await auth.set_token_capabilities(token_record.id, {"state.read"})
    assert (await token.current_validator()).has_capability("state.read")
    await auth.remove_user_from_group((await auth.get_user("reader"))["id"], (await auth.get_group("readers"))["id"])
    assert not (await token.current_validator()).has_capability("state.read")
    assert not (await session.current_validator()).has_capability("state.read")
    await auth.add_user_to_group((await auth.get_user("reader"))["id"], (await auth.get_group("readers"))["id"])
    await auth.delete_group((await auth.get_group("readers"))["id"])
    assert not (await token.current_validator()).has_capability("state.read")

    await auth.set_password((await auth.get_user("reader"))["id"], "a replacement password", recovery=True)
    assert await session.current_validator() is None
    assert await token.current_validator() is not None
    await auth.revoke_access_token(token_record.id)
    assert await token.current_validator() is None
    _, credential = await auth.create_access_token((await auth.get_user("reader"))["id"], "second")
    second = await auth.validate_access_token(credential)
    assert second is not None and second.current_validator is not None
    await auth.disable_user((await auth.get_user("reader"))["id"])
    assert await second.current_validator() is None
    await auth.enable_user((await auth.get_user("reader"))["id"])
    assert await second.current_validator() is not None
    await auth.delete_user((await auth.get_user("reader"))["id"])
    assert await second.current_validator() is None
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_login_rejects_unverified_and_passwordless_users(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    await auth.create_user("service", "Service")
    await auth.create_user("disabled", "Disabled", password="a long test password", enabled=False)
    for username, password in (
        ("user", "wrong"),
        ("missing", "a long test password"),
        ("service", "a long test password"),
        ("disabled", "a long test password"),
    ):
        with pytest.raises(AuthenticationError):
            await auth.login(username, password)
    for credential in (None, AuthContext(principal="legacy.authenticated"), AuthContext(principal="token", method="token")):
        with pytest.raises(AuthenticationError):
            await auth.login("user", credential)
    assert not hasattr(auth, "create_session")
    async with storage.session() as session:
        assert await session.scalar(select(func.count()).select_from(AuthSession)) == 0
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disable", "delete", "reset"])
@pytest.mark.parametrize("operation", ["login", "authenticate_password"])
async def test_login_rechecks_account_after_password_verification(tmp_path: Path, monkeypatch, change: str, operation: str):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    verified = asyncio.Event()
    resume = asyncio.Event()
    verify_password = auth.verify_password

    async def delayed_verify(password, encoded):
        result = await verify_password(password, encoded)
        verified.set()
        await resume.wait()
        return result

    monkeypatch.setattr(auth, "verify_password", delayed_verify)
    task = asyncio.create_task(getattr(auth, operation)("user", "a long test password"))
    try:
        await asyncio.wait_for(verified.wait(), 5)
        if change == "disable":
            await auth.disable_user((await auth.get_user("user"))["id"])
        elif change == "delete":
            await auth.delete_user((await auth.get_user("user"))["id"])
        else:
            await auth.set_password((await auth.get_user("user"))["id"], "a replacement password")
    finally:
        resume.set()
    with pytest.raises(AuthenticationError):
        await task
    async with storage.session() as session:
        assert await session.scalar(select(func.count()).select_from(AuthSession)) == 0
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_session_credential_not_stored_and_revocation_with_timeouts_disabled(tmp_path: Path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(session_idle_timeout=0, session_max_lifetime=0))
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    context, credential = await auth.login("user", "a long test password")
    async with storage.session() as session:
        stored = await session.get(AuthSession, context.credential_id)
        assert stored.credential_hash != credential
        assert credential not in repr(stored.__dict__)
        assert stored.expires_at is None
    now += timedelta(days=365)
    assert await auth.record_session_activity(credential)
    assert await auth.validate_session(credential) is not None
    await auth.revoke_session(context.credential_id)
    assert not await auth.record_session_activity(credential)
    assert await auth.validate_session(credential) is None
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_concurrent_activity_and_revocation_leave_session_revoked(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    context, credential = await auth.login("user", "a long test password")
    await asyncio.gather(auth.record_session_activity(credential), auth.revoke_session(context.credential_id))
    assert await auth.validate_session(credential) is None
    assert not await auth.record_session_activity(credential)
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_successful_audit_records_only_after_commit(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    logger = MagicMock()
    auth = AuthManager(storage, logger=logger)
    async with storage.begin() as session:
        await auth._audit(session, auth_module._AuditAction.SESSION_CREATED, outcome="success")
        logger.info.assert_not_called()
    logger.info.assert_called_once()
    logger.reset_mock()
    with pytest.raises(ValueError):
        async with storage.begin() as session:
            await auth._audit(session, auth_module._AuditAction.SESSION_CREATED, outcome="success")
            raise ValueError("rollback")
    logger.info.assert_not_called()
    await storage.dispose()


@pytest.mark.ci
@pytest.mark.asyncio
async def test_managed_audit_uses_stable_ids_and_name_snapshots(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    logger = MagicMock()
    auth = AuthManager(storage, logger=logger)
    await auth.initialize()
    try:
        user = await auth.bootstrap_administrator("admin", "an administrator password")
        await auth.login("admin", "an administrator password")
        token, credential = await auth.create_access_token(user.id, "token", capabilities={"state.read"})
        events = [ast.literal_eval(call.args[1]) for call in logger.info.call_args_list if call.args and call.args[0] == "audit_event %s"]
        bootstrap = next(event for event in events if event["action"] == "auth.admin.bootstrap")
        assert bootstrap["actor"] == "system" and bootstrap["target"] == user.id
        assert bootstrap["metadata"]["username"] == "admin"
        login = next(event for event in events if event["action"] == "auth.authentication.succeeded")
        assert login["actor"] == f"user:{user.id}"
        assert login["metadata"]["actor_username"] == "admin"
        created = next(event for event in events if event["action"] == "auth.token.created")
        assert created["actor"] == "system" and created["target"] == token.id
        assert created["metadata"]["user_id"] == user.id and created["metadata"]["owner"] == "admin"
        assert credential not in repr(events)
    finally:
        await auth.dispose()
        await storage.dispose()


@pytest.mark.ci
@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "Audit Log"])
async def test_configured_audit_log_writes_to_file(tmp_path: Path, make_logging, name):
    audit_file = tmp_path / "audit.log"
    main_file = tmp_path / "main.log"
    audit_config = {"filename": str(audit_file)}
    if name is not None:
        audit_config["name"] = name
    config = AppDaemonFullLogConfig.model_validate({"main_log": {"filename": str(main_file)}, "audit": audit_config})
    logs = make_logging(config.model_dump(mode="python", by_alias=True, exclude_unset=True))
    auth = AuthManager(SimpleNamespace(storage=Storage(tmp_path), logging=logs))
    auth.configure_legacy("correct-secret", 4)

    assert await auth.authenticate_legacy_browser("wrong-secret", source="client") is None
    assert "audit_event" in audit_file.read_text()
    assert "audit_event" not in main_file.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize("dedicated", [False, True])
async def test_legacy_audit_routing_json_and_redaction(tmp_path, make_logging, capsys, dedicated):
    config = {"main_log": {"filename": "STDOUT", "output_format": "json"}}
    if dedicated:
        config["audit"] = {"filename": "STDOUT", "output_format": "json"}
    logs = make_logging(config)
    assert logs.get_audit() is (logs.config["audit"]["logger"] if dedicated else logs.get_logger())
    assert ("audit" in logs.config) is dedicated
    auth = AuthManager(SimpleNamespace(storage=Storage(tmp_path), logging=logs))
    auth.configure_legacy("correct-secret", 4)
    assert await auth.authenticate_legacy_browser("wrong-secret", source="client\nforged\x00entry") is None
    context = await auth.authenticate_legacy_stream(password="correct-secret", source="client")
    assert context.principal == "legacy.authenticated"
    output = capsys.readouterr().out
    records = [json.loads(line) for line in output.splitlines()]
    assert len(records) == 2
    events = [ast.literal_eval(record["message"].removeprefix("audit_event ")) for record in records]
    assert events[0]["source"] == "client\nforged\x00entry"
    assert events[0]["outcome"] == "failure"
    assert events[1]["actor"] == "legacy.authenticated"
    assert "correct-secret" not in output
    assert "wrong-secret" not in output
    assert "\x00" not in output


@pytest.mark.asyncio
@pytest.mark.parametrize("max_lifetime", [0, 200])
async def test_session_activity_never_revives_expired_credentials(tmp_path: Path, monkeypatch, max_lifetime: int):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(session_idle_timeout=60, session_max_lifetime=max_lifetime, session_retention=0))
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    interactive, credential = await auth.login("user", "a long test password")

    now += timedelta(seconds=50)
    assert await auth.record_session_activity(credential)
    now += timedelta(seconds=30)
    assert await auth.validate_session(credential) is not None
    now += timedelta(seconds=30)
    assert not await auth.record_session_activity(credential)
    assert await auth.validate_session(credential) is None
    assert await auth.cleanup_expired_sessions() == 1
    assert await auth.inspect_session(interactive.credential_id) is None

    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_session_activity_rejects_disabled_or_absolutely_expired_users(tmp_path: Path, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(auth_module, "utcnow", lambda: now)
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig(session_idle_timeout=0, session_max_lifetime=60))
    await auth.initialize()
    await auth.create_user("user", "User", password="a long test password")
    _, expired = await auth.login("user", "a long test password")
    now += timedelta(seconds=40)
    assert await auth.record_session_activity(expired)
    now += timedelta(seconds=20)
    assert not await auth.record_session_activity(expired)
    assert await auth.validate_session(expired) is None

    _, disabled = await auth.login("user", "a long test password")
    await auth.disable_user((await auth.get_user("user"))["id"])
    assert not await auth.record_session_activity(disabled)
    await auth.dispose()
    await storage.dispose()


@pytest.mark.asyncio
async def test_passwordless_user_and_disabled_user(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    user = await auth.create_user("service", "Service", password=None)
    assert user.password_hash is None
    with pytest.raises(AuthenticationError):
        await auth.authenticate_password("service", "")
    await auth.disable_user((await auth.get_user("service"))["id"])
    assert await auth.get_user_capabilities(user.id) == set()
    await storage.dispose()


@pytest.mark.asyncio
async def test_password_policy_disabled_and_common_password(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    config = AuthConfig(password_policy={"enabled": True, "min_length": 15, "max_length": 128, "reject_common_passwords": True})
    auth = AuthManager(storage, config=config)
    await auth.initialize()
    with pytest.raises(PasswordPolicyError):
        auth.validate_password("password123")

    weak = AuthConfig(password_policy={"enabled": False})
    weak_auth = AuthManager(storage, config=weak)
    weak_auth.validate_password("password123")
    await storage.dispose()


@pytest.mark.asyncio
async def test_token_intersection_and_revocation(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("automation", "Automation", enabled=True)
    await auth.create_group("Automation", "Automation capabilities")
    await auth.assign_group_capability((await auth.get_group("Automation"))["id"], "state.read")
    await auth.add_user_to_group((await auth.get_user("automation"))["id"], (await auth.get_group("Automation"))["id"])
    token, plaintext = await auth.create_access_token(
        (await auth.get_user("automation"))["id"],
        "automation-token",
        capabilities={"state.read"},
    )
    assert await auth.validate_access_token(plaintext) is not None
    await auth.revoke_access_token(token.id)
    assert await auth.validate_access_token(plaintext) is None
    metadata = await auth.inspect_access_token(token.id)
    assert "credential_hash" not in metadata
    await storage.dispose()


@pytest.mark.asyncio
async def test_last_administrator_is_protected(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.bootstrap_administrator("admin", "x" * 15)
    with pytest.raises(ProtectedAdministratorError):
        await auth.disable_user((await auth.get_user("admin"))["id"])
    with pytest.raises(ProtectedAdministratorError):
        await auth.delete_user((await auth.get_user("admin"))["id"])
    await storage.dispose()


def test_top_level_auth_config_yaml_and_toml_shape(tmp_path: Path):
    yaml_file = tmp_path / "appdaemon.yaml"
    yaml_file.write_text(
        "appdaemon:\n  latitude: 1\n  longitude: 2\n  elevation: 3\n  time_zone: UTC\nauth:\n  password_policy:\n    enabled: false\n  session_idle_timeout: 0\n  session_max_lifetime: 0\n",
        encoding="utf-8",
    )
    model = MainConfig.from_config_file(yaml_file)
    assert model.auth.password_policy.enabled is False
    assert model.auth.session_idle_timeout == 0
    assert model.auth.session_max_lifetime == 0


def test_auth_config_rejects_negative_timeout():
    with pytest.raises(ValueError):
        AuthConfig(session_idle_timeout=-1)
    with pytest.raises(ValueError):
        AuthConfig(session_max_lifetime=-1)


def test_top_level_auth_config_toml_shape(tmp_path: Path):
    toml_file = tmp_path / "appdaemon.toml"
    toml_file.write_text(
        '[appdaemon]\nlatitude = 1\nlongitude = 2\nelevation = 3\ntime_zone = "UTC"\n\n[auth.password_policy]\nenabled = false\n\n[auth]\nsession_idle_timeout = 0\nsession_max_lifetime = 0\n',
        encoding="utf-8",
    )
    model = MainConfig.from_config_file(toml_file)
    assert model.auth.password_policy.enabled is False
    assert model.auth.session_idle_timeout == 0
    assert model.auth.session_max_lifetime == 0


@pytest.mark.asyncio
async def test_authentication_data_survives_relocation(tmp_path: Path):
    original = tmp_path / "original"
    relocated = tmp_path / "relocated"
    original.mkdir()

    storage = Storage(original)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.bootstrap_administrator("portable-admin", "x" * 15)
    token, plaintext = await auth.create_access_token(
        (await auth.get_user("portable-admin"))["id"],
        "portable-token",
        capabilities=set(),
    )
    session, session_credential = await auth.login("portable-admin", "x" * 15)
    await storage.dispose()

    shutil.copytree(original, relocated)
    moved_storage = Storage(relocated)
    await moved_storage.initialize()
    moved_auth = AuthManager(moved_storage)
    await moved_auth.initialize()
    assert await moved_auth.authenticate_password("portable-admin", "x" * 15)
    assert await moved_auth.validate_access_token(plaintext) is not None
    assert await moved_auth.validate_session(session_credential) is not None

    await moved_auth.revoke_access_token(token.id)
    await moved_auth.revoke_session(session.credential_id)
    await moved_storage.dispose()

    original_storage = Storage(original)
    await original_storage.initialize()
    original_auth = AuthManager(original_storage)
    await original_auth.initialize()
    assert await original_auth.validate_access_token(plaintext) is not None
    assert await original_auth.validate_session(session_credential) is not None
    await original_storage.dispose()


@pytest.mark.asyncio
async def test_token_cannot_exceed_owner_permissions(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage)
    await auth.initialize()
    await auth.create_user("limited", "Limited")
    with pytest.raises(Exception, match="cannot exceed"):
        await auth.create_access_token((await auth.get_user("limited"))["id"], "bad", capabilities={"state.read"})
    await storage.dispose()
