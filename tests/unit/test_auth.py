import shutil
from pathlib import Path

import pytest
from appdaemon.auth import (
    AuthenticationError,
    AuthManager,
    PasswordPolicyError,
    ProtectedAdministratorError,
)
from appdaemon.models.config.appdaemon import AuthConfig
from appdaemon.models.config.yaml import MainConfig
from appdaemon.storage import Storage


@pytest.mark.asyncio
async def test_password_authentication_and_session_lifecycle(tmp_path: Path):
    storage = Storage(tmp_path)
    await storage.initialize()
    auth = AuthManager(storage, config=AuthConfig())
    await auth.initialize()

    await auth.bootstrap_administrator("admin", "x" * 15)
    context = await auth.authenticate_password("admin", "x" * 15)
    assert context.has_capability("auth.manage")

    session, credential = await auth.create_session("admin")
    assert (await auth.validate_session(credential)).user_id == context.user_id
    await auth.revoke_session(session.id)
    assert await auth.validate_session(credential) is None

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
    await auth.disable_user("service")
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
    await auth.assign_group_capability("Automation", "state.read")
    await auth.add_user_to_group("automation", "Automation")
    token, plaintext = await auth.create_access_token(
        "automation",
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
        await auth.disable_user("admin")
    with pytest.raises(ProtectedAdministratorError):
        await auth.delete_user("admin")
    await storage.dispose()


def test_top_level_auth_config_yaml_and_toml_shape(tmp_path: Path):
    yaml_file = tmp_path / "appdaemon.yaml"
    yaml_file.write_text(
        "appdaemon:\n"
        "  latitude: 1\n"
        "  longitude: 2\n"
        "  elevation: 3\n"
        "  time_zone: UTC\n"
        "auth:\n"
        "  password_policy:\n"
        "    enabled: false\n"
        "  session_idle_timeout: 0\n"
        "  session_max_lifetime: 0\n",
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
        "[appdaemon]\n"
        "latitude = 1\n"
        "longitude = 2\n"
        "elevation = 3\n"
        "time_zone = \"UTC\"\n"
        "\n"
        "[auth.password_policy]\n"
        "enabled = false\n"
        "\n"
        "[auth]\n"
        "session_idle_timeout = 0\n"
        "session_max_lifetime = 0\n",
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
        "portable-admin",
        "portable-token",
        capabilities=set(),
    )
    session, session_credential = await auth.create_session("portable-admin")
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
    await moved_auth.revoke_session(session.id)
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
        await auth.create_access_token("limited", "bad", capabilities={"state.read"})
    await storage.dispose()
