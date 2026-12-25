import errno
import os
import stat
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import tomli_w
from appdaemon.adctl import profiles
from appdaemon.adctl.exceptions import (
    InvalidArgumentError,
    PermissionDeniedError,
    ProfileLockTimeoutError,
    ResourceNotFoundError,
)
from appdaemon.adctl.profiles import ProfileStore

pytestmark = pytest.mark.unit


def test_profile_config_empty_file_and_atomic_write(tmp_path: Path):
    store = ProfileStore(tmp_path)
    store.config_file.write_text("", encoding="utf-8")
    assert store.load() == {"profiles": {}, "default": None}

    store.add("home", "http://localhost:5050")
    assert store.load()["default"] == "home"
    assert not list(tmp_path.glob(".adctl-*.toml"))
    assert store.lock_file.exists()


@pytest.mark.parametrize(
    "config",
    [
        {"profiles": "wrong"},
        {"profiles": {"home": "wrong"}},
        {"profiles": {"home": {}}},
        {"profiles": {"home": {"url": 42}}},
        {"profiles": {"bad name": {"url": "http://localhost:5050"}}},
        {"profiles": {"home": {"url": "http://localhost:5050"}}, "default": "missing"},
        {"profiles": {"home": {"url": "http://localhost:5050", "password": "secret"}}},
    ],
)
def test_rejects_invalid_profile_schemas(tmp_path: Path, config):
    (tmp_path / "adctl.toml").write_text(tomli_w.dumps(config), encoding="utf-8")
    with pytest.raises(InvalidArgumentError):
        ProfileStore(tmp_path).load()


def test_rejects_malformed_toml_and_config_directory(tmp_path: Path):
    path = tmp_path / "adctl.toml"
    path.write_text("[profiles\n", encoding="utf-8")
    with pytest.raises(InvalidArgumentError, match="Malformed client profile file"):
        ProfileStore(tmp_path).load()

    directory = tmp_path / "directory"
    directory.mkdir()
    (directory / "adctl.toml").mkdir()
    with pytest.raises(InvalidArgumentError, match="Cannot read"):
        ProfileStore(directory).load()


def test_rejects_stored_path_parameters_without_echoing_secret(tmp_path: Path):
    (tmp_path / "adctl.toml").write_text('[profiles.home]\nurl = "https://example.com/path%3Btoken=SYNTHETIC_SECRET"\n', encoding="utf-8")
    with pytest.raises(InvalidArgumentError) as error:
        ProfileStore(tmp_path).load()
    assert "SYNTHETIC_SECRET" not in str(error.value)


def test_profile_precedence_and_no_implicit_profile_inheritance(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ADCTL_URL", raising=False)
    monkeypatch.delenv("ADCTL_PROFILE", raising=False)
    store = ProfileStore(tmp_path)
    store.add("home", "http://home.example")
    store.add("dev", "https://dev.example/prefix")

    assert store.resolve() == ("http://home.example", "home")
    assert store.resolve(profile="dev") == ("https://dev.example/prefix", "dev")
    assert store.resolve(url="http://cli.example", profile="dev") == ("http://cli.example", None)
    with pytest.raises(ResourceNotFoundError):
        store.resolve(profile="missing")

    monkeypatch.setenv("ADCTL_PROFILE", "dev")
    assert store.resolve() == ("https://dev.example/prefix", "dev")
    monkeypatch.setenv("ADCTL_URL", "https://environment.example")
    assert store.resolve(profile="home") == ("https://environment.example", None)


def test_missing_profile_operations_use_not_found_category(tmp_path: Path):
    store = ProfileStore(tmp_path)
    with pytest.raises(ResourceNotFoundError):
        store.use("missing")
    with pytest.raises(ResourceNotFoundError):
        store.remove("missing")


def test_concurrent_profile_updates_do_not_lose_changes(tmp_path: Path):
    def add(name: str) -> None:
        ProfileStore(tmp_path).add(name, f"http://{name}.example")

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(add, ("one", "two", "three", "four")))

    profiles = ProfileStore(tmp_path).load()["profiles"]
    assert set(profiles) == {"one", "two", "three", "four"}


@pytest.mark.parametrize("windows", [False, True])
def test_lock_retries_temporary_contention(monkeypatch, windows):
    attempts = []

    def lock():
        attempts.append(1)
        if len(attempts) < 3:
            raise OSError(errno.EACCES if windows else errno.EAGAIN, "busy")

    monkeypatch.setattr(profiles.time, "sleep", lambda _: None)
    profiles._acquire_lock(lock, windows=windows)
    assert len(attempts) == 3


@pytest.mark.parametrize("windows", [False, True])
def test_lock_surfaces_persistent_errors_and_bounds_contention(monkeypatch, windows):
    def io_error():
        raise OSError(errno.EIO, "failure")

    with pytest.raises(InvalidArgumentError, match="Cannot lock"):
        profiles._acquire_lock(io_error, windows=windows)

    def busy():
        raise OSError(errno.EAGAIN, "busy")

    monkeypatch.setattr(profiles, "PROFILE_LOCK_TIMEOUT", 0)
    with pytest.raises(ProfileLockTimeoutError):
        profiles._acquire_lock(busy, windows=windows)


def test_windows_access_denied_is_not_treated_as_contention():
    error = PermissionError(errno.EACCES, "denied")
    error.winerror = 5

    def denied():
        raise error

    with pytest.raises(PermissionDeniedError):
        profiles._acquire_lock(denied, windows=True)


def test_simulated_windows_lock_is_released_when_mutation_fails(tmp_path: Path, monkeypatch):
    store = ProfileStore(tmp_path)
    modes = []

    def locking(descriptor, mode, size):
        modes.append(mode)
        if modes == [1]:
            raise OSError(errno.EACCES, "busy")

    module = types.SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)
    with monkeypatch.context() as context:
        context.setitem(sys.modules, "msvcrt", module)
        context.setattr(profiles.os, "name", "nt")
        context.setattr(profiles.time, "sleep", lambda _: None)
        with pytest.raises(RuntimeError, match="mutation"), store._exclusive_mutation():
            raise RuntimeError("mutation failed")
    assert modes == [1, 1, 2]


def test_credential_file_must_be_private_and_is_not_silently_ignored(tmp_path: Path):
    if os.name == "nt":
        pytest.skip("POSIX permission bits are not meaningful on Windows")
    store = ProfileStore(tmp_path)
    store.secrets_file.write_text('password = "secret"\n', encoding="utf-8")
    store.secrets_file.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)
    with pytest.raises(PermissionDeniedError):
        store.password()

    store.secrets_file.chmod(stat.S_IRUSR | stat.S_IWUSR)
    store.secrets_file.write_text("password = [\n", encoding="utf-8")
    with pytest.raises(InvalidArgumentError, match="Malformed client credential file"):
        store.password()


def test_profile_tokens_are_persistent_isolated_and_cleaned_up(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://default.example")
    store.add("password", "http://other.example")
    store.secrets_file.write_text('password = "legacy"\n[default]\npassword = "profile-password"\n')
    store.secrets_file.chmod(0o600)
    assert store.set_token("default", "first") == "file"
    assert store.set_token("password", "other") == "file"
    assert stat.S_IMODE(store.tokens_file.stat().st_mode) == 0o600
    assert ProfileStore(tmp_path).token("default") == "first"
    assert store.token("password") == "other"
    store.add("default", "http://default.example")
    with pytest.raises(InvalidArgumentError, match="Remove the local token"):
        store.add("default", "http://different.example")
    assert store.resolve() == ("http://default.example", "default")
    assert store.password("default") == "profile-password"
    assert store.set_token("default", "replacement") == "file"
    assert store.token("default") == "replacement"
    assert store.remove_token("default") is True
    assert store.remove_token("default") is False
    assert store.token("default") is None
    assert store.password("default") == "profile-password"
    store.set_token("default", "again")
    store.remove("default")
    assert store.token("default") is None
    assert store.password() == "legacy"
    assert store.token("password") == "other"
    assert "profile-password" not in store.secrets_file.read_text()


def test_token_file_rejects_insecure_permissions_and_symlinks(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX permission bits and symlinks are required")
    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    store.set_token("default", "secret")
    store.tokens_file.chmod(0o644)
    with pytest.raises(PermissionDeniedError):
        store.token("default")
    store.tokens_file.unlink()
    store.tokens_file.symlink_to(store.config_file)
    with pytest.raises(InvalidArgumentError):
        store.token("default")


def test_token_storage_rejects_writable_directory(tmp_path, monkeypatch):
    if os.name == "nt":
        pytest.skip("POSIX permission bits are required")
    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    tmp_path.chmod(0o777)
    with pytest.raises(PermissionDeniedError, match="directory"):
        store.set_token("default", "secret")
    assert not store.tokens_file.exists()


def test_concurrent_profile_token_updates(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    store = ProfileStore(tmp_path)
    for name in ("one", "two", "three"):
        store.add(name, f"http://{name}.example")
    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(lambda name: ProfileStore(tmp_path).set_token(name, name), ("one", "two", "three")))
    assert [store.token(name) for name in ("one", "two", "three")] == ["one", "two", "three"]


def test_keyring_storage_and_unavailability_fail_closed(tmp_path, monkeypatch):
    class KeyringError(Exception):
        pass

    values = {}
    fake = types.SimpleNamespace(
        errors=types.SimpleNamespace(KeyringError=KeyringError),
        get_password=lambda service, name: values.get((service, name)),
        set_password=lambda service, name, token: values.__setitem__((service, name), token),
        delete_password=lambda service, name: values.pop((service, name)),
    )
    monkeypatch.setattr(profiles, "_keyring", lambda: fake)
    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    assert store.set_token("default", "keyring-secret") == "keyring"
    assert "keyring-secret" not in store.tokens_file.read_text()
    assert store.token("default") == "keyring-secret"
    store.set_token("default", "replacement")
    assert store.token("default") == "replacement"
    with pytest.raises(InvalidArgumentError, match="Remove the local token"):
        store.set_token("default", "replacement", "file")
    monkeypatch.setattr(profiles, "_keyring", lambda: None)
    with pytest.raises(InvalidArgumentError, match="keyring is unavailable"):
        store.token("default")
    with pytest.raises(InvalidArgumentError, match="keyring is unavailable"):
        store.remove("default")
    assert "default" in store.load()["profiles"]
    monkeypatch.setattr(profiles, "_keyring", lambda: fake)
    store.remove("default")
    assert not values


def test_missing_keyring_entry_does_not_fall_back(tmp_path, monkeypatch):
    fake = types.SimpleNamespace(
        errors=types.SimpleNamespace(KeyringError=Exception),
        get_password=lambda service, name: None,
    )
    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    store.tokens_file.write_text('[default]\nbackend = "keyring"\n')
    store.tokens_file.chmod(0o600)
    monkeypatch.setattr(profiles, "_keyring", lambda: fake)
    with pytest.raises(InvalidArgumentError, match="missing from the OS keyring"):
        store.token("default")
    assert store.remove_token("default")
    assert store.token("default") is None


def test_keyring_entry_is_removed_if_metadata_save_fails(tmp_path, monkeypatch):
    class KeyringError(Exception):
        pass

    values = {}
    fake = types.SimpleNamespace(
        errors=types.SimpleNamespace(KeyringError=KeyringError),
        set_password=lambda service, name, token: values.__setitem__((service, name), token),
        delete_password=lambda service, name: values.pop((service, name)),
    )
    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    monkeypatch.setattr(profiles, "_keyring", lambda: fake)

    def fail(*args):
        raise PermissionDeniedError("Cannot write")

    monkeypatch.setattr(store, "_save_private_file", fail)
    with pytest.raises(PermissionDeniedError):
        store.set_token("default", "secret")
    assert not values


def test_keyring_failure_does_not_fall_back_or_expose_error(tmp_path, monkeypatch):
    class KeyringError(Exception):
        pass

    def fail(*args):
        raise KeyringError("secret-in-backend-error")

    fake = types.SimpleNamespace(errors=types.SimpleNamespace(KeyringError=KeyringError), set_password=fail)
    monkeypatch.setattr(profiles, "_keyring", lambda: fake)
    store = ProfileStore(tmp_path)
    store.add("default", "http://localhost:5050")
    with pytest.raises(InvalidArgumentError) as error:
        store.set_token("default", "secret-in-backend-error")
    assert "secret-in-backend-error" not in str(error.value)
    assert not store.tokens_file.exists()


def test_keyring_selection_rejects_non_os_backends(monkeypatch):
    class KeyringError(Exception):
        pass

    backend_type = type("Backend", (), {"priority": 1, "__module__": "keyring.backends.SecretService"})
    backend = backend_type()
    fake = types.SimpleNamespace(
        errors=types.SimpleNamespace(KeyringError=KeyringError),
        get_keyring=lambda: backend,
    )
    monkeypatch.setattr(profiles.importlib, "import_module", lambda name: fake)
    assert profiles._keyring() is fake
    backend_type.__module__ = "keyrings.alt.file"
    assert profiles._keyring() is None
