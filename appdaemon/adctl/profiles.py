import errno
import importlib
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import platformdirs
import tomli
import tomli_w

from appdaemon.stream_client import InvalidArgumentError as StreamInvalidArgumentError
from appdaemon.stream_client import validate_server_url

from .exceptions import (
    InvalidArgumentError,
    PermissionDeniedError,
    ProfileLockTimeoutError,
    ResourceNotFoundError,
)

DEFAULT_URL = "http://localhost:5050"
PROFILE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
PROFILE_LOCK_TIMEOUT = 5.0
PROFILE_LOCK_RETRY_INTERVAL = 0.05


def _keyring():
    """Return a recognized OS keyring, or None when none is available."""
    try:
        keyring = importlib.import_module("keyring")
    except ModuleNotFoundError as error:
        if error.name != "keyring":
            raise InvalidArgumentError("Cannot load the OS keyring") from None
        return None
    supported = (
        "keyring.backends.SecretService",
        "keyring.backends.kwallet",
        "keyring.backends.macOS",
        "keyring.backends.Windows",
    )
    try:
        backend = keyring.get_keyring()
        if type(backend).__module__ not in supported or backend.priority <= 0:
            return None
    except (keyring.errors.KeyringError, OSError, RuntimeError):
        return None
    return keyring


def _acquire_lock(lock, *, windows: bool) -> None:
    deadline = time.monotonic() + PROFILE_LOCK_TIMEOUT
    while True:
        try:
            lock()
            return
        except OSError as error:
            winerror = getattr(error, "winerror", None)
            if windows and winerror is not None:
                contention = winerror in {33, 36}
            else:
                contention = error.errno in {errno.EACCES, errno.EAGAIN}
            if not contention:
                if isinstance(error, PermissionError):
                    raise PermissionDeniedError("Cannot lock the client profile file") from error
                raise InvalidArgumentError("Cannot lock the client profile file") from error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProfileLockTimeoutError("Timed out waiting for the client profile lock") from error
            time.sleep(min(PROFILE_LOCK_RETRY_INTERVAL, remaining))


def default_config_dir() -> Path:
    return Path(platformdirs.user_config_dir("appdaemon", "AppDaemon"))


def validate_profile_name(name: str) -> None:
    if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
        raise InvalidArgumentError("Invalid profile name: use letters, numbers, dots, underscores, or hyphens")


def validate_url(value: str) -> str:
    try:
        return validate_server_url(value)
    except StreamInvalidArgumentError as error:
        raise InvalidArgumentError(str(error)) from error


class ProfileStore:
    """Local client profiles, separate from an AppDaemon server config directory."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = Path(config_dir or default_config_dir())
        self.config_file = self.config_dir / "adctl.toml"
        self.secrets_file = self.config_dir / "adctl-secrets.toml"
        self.tokens_file = self.config_dir / "adctl-tokens.toml"
        self.lock_file = self.config_dir / ".adctl.lock"

    def load(self) -> dict:
        try:
            with self.config_file.open("rb") as stream:
                data = tomli.load(stream)
        except FileNotFoundError:
            return {"profiles": {}, "default": None}
        except tomli.TOMLDecodeError as error:
            raise InvalidArgumentError(f"Malformed client profile file: {self.config_file}") from error
        except PermissionError as error:
            raise PermissionDeniedError("Cannot read the client profile file") from error
        except OSError as error:
            raise InvalidArgumentError("Cannot read the client profile file") from error

        if not isinstance(data, dict) or set(data) - {"profiles", "default"}:
            raise InvalidArgumentError("Client profile file must contain only profiles and default")
        profiles = data.get("profiles", {})
        default = data.get("default")
        if not isinstance(profiles, dict):
            raise InvalidArgumentError("Client profile collection must be a TOML table")
        if default is not None and not isinstance(default, str):
            raise InvalidArgumentError("Default profile must be a profile name or null")

        validated_profiles: dict[str, dict[str, str]] = {}
        for name, profile in profiles.items():
            validate_profile_name(name)
            if not isinstance(profile, dict) or set(profile) != {"url"}:
                raise InvalidArgumentError("Each client profile must contain exactly one url field")
            try:
                url = validate_url(profile["url"])
            except InvalidArgumentError as error:
                raise InvalidArgumentError("A client profile contains an invalid server URL") from error
            validated_profiles[name] = {"url": url}

        if default is not None:
            validate_profile_name(default)
            if default not in validated_profiles:
                raise InvalidArgumentError("Default profile does not refer to an existing profile")
        return {"profiles": validated_profiles, "default": default}

    @contextmanager
    def _exclusive_mutation(self) -> Iterator[None]:
        try:
            self.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        except PermissionError as error:
            raise PermissionDeniedError("Cannot access the client profile directory") from error
        except OSError as error:
            raise InvalidArgumentError("Cannot access the client profile directory") from error

        locked = False
        try:
            if os.name == "nt":
                import msvcrt

                if os.fstat(descriptor).st_size == 0:
                    os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                _acquire_lock(lambda: msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1), windows=True)
                locked = True
            else:
                import fcntl

                _acquire_lock(lambda: fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB), windows=False)
                locked = True
            yield
        except PermissionError as error:
            raise PermissionDeniedError("Cannot access the client profile lock") from error
        except OSError as error:
            raise InvalidArgumentError("Cannot access the client profile lock") from error
        finally:
            try:
                if locked:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            os.lseek(descriptor, 0, os.SEEK_SET)
                            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(descriptor, fcntl.LOCK_UN)
                    except OSError as error:
                        raise InvalidArgumentError("Cannot release the client profile lock") from error
            finally:
                os.close(descriptor)

    def save(self, data: dict) -> None:
        try:
            fd, temporary = tempfile.mkstemp(prefix=".adctl-", suffix=".toml", dir=self.config_dir)
            try:
                with os.fdopen(fd, "wb") as stream:
                    tomli_w.dump({key: value for key, value in data.items() if value is not None}, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.config_file)
            except BaseException:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                raise
        except PermissionError as error:
            raise PermissionDeniedError("Cannot write the client profile file") from error
        except OSError as error:
            raise InvalidArgumentError("Cannot write the client profile file") from error

    def add(self, name: str, url: str) -> None:
        validate_profile_name(name)
        url = validate_url(url)
        with self._exclusive_mutation():
            data = self.load()
            existing = data["profiles"].get(name)
            if existing is not None and existing["url"] != url and name in self._load_tokens():
                raise InvalidArgumentError("Remove the local token before changing this profile's URL")
            data["profiles"][name] = {"url": url}
            if data["default"] is None:
                data["default"] = name
            self.save(data)

    def remove(self, name: str) -> None:
        validate_profile_name(name)
        with self._exclusive_mutation():
            data = self.load()
            if name not in data["profiles"]:
                raise ResourceNotFoundError("Connection profile does not exist")
            tokens = self._load_tokens()
            secrets = self._load_secrets()
            self._remove_token(name, tokens)
            if name in secrets:
                if isinstance(secrets[name], dict):
                    del secrets[name]
                    self._save_private_file(self.secrets_file, secrets)
            del data["profiles"][name]
            if data["default"] == name:
                data["default"] = None
            self.save(data)

    def use(self, name: str) -> None:
        validate_profile_name(name)
        with self._exclusive_mutation():
            data = self.load()
            if name not in data["profiles"]:
                raise ResourceNotFoundError("Connection profile does not exist")
            data["default"] = name
            self.save(data)

    def resolve(
        self,
        *,
        url: str | None = None,
        profile: str | None = None,
    ) -> tuple[str, str | None]:
        if url:
            return validate_url(url), None
        if env_url := os.getenv("ADCTL_URL"):
            return validate_url(env_url), None
        data = self.load()
        env_profile = os.getenv("ADCTL_PROFILE")
        selected = profile if profile is not None else env_profile or data["default"]
        if selected:
            validate_profile_name(selected)
            profile_data = data["profiles"].get(selected)
            if profile_data is None:
                raise ResourceNotFoundError("Connection profile does not exist")
            return profile_data["url"], selected
        return DEFAULT_URL, None

    def _load_private_file(self, path: Path) -> dict:
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            with os.fdopen(descriptor, "rb") as stream:
                if path == self.tokens_file:
                    self._check_token_directory()
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise PermissionDeniedError("Client credential file must be a regular file")
                if os.name != "nt" and (info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077):
                    raise PermissionDeniedError("Client credential file permissions must be restricted to its owner")
                secrets = tomli.load(stream)
        except FileNotFoundError:
            return {}
        except PermissionDeniedError:
            raise
        except tomli.TOMLDecodeError as error:
            raise InvalidArgumentError("Malformed client credential file") from error
        except PermissionError as error:
            raise PermissionDeniedError("Cannot read the client credential file") from error
        except OSError as error:
            raise InvalidArgumentError("Cannot read the client credential file") from error

        return secrets

    def _load_secrets(self) -> dict:
        secrets = self._load_private_file(self.secrets_file)
        if "password" in secrets and not isinstance(secrets["password"], str):
            raise InvalidArgumentError("Client password must be a string")
        for name, values in secrets.items():
            if name == "password":
                continue
            validate_profile_name(name)
            if not isinstance(values, dict) or set(values) != {"password"}:
                raise InvalidArgumentError("Each profile credential must contain a password")
            if not isinstance(values["password"], str):
                raise InvalidArgumentError("Client password must be a string")
        return secrets

    def _load_tokens(self) -> dict:
        tokens = self._load_private_file(self.tokens_file)
        for name, values in tokens.items():
            validate_profile_name(name)
            if not isinstance(values, dict) or set(values) - {"backend", "token"}:
                raise InvalidArgumentError("Invalid profile token storage")
            backend = values.get("backend")
            if backend not in ("file", "keyring"):
                raise InvalidArgumentError("Invalid profile token storage")
            if backend == "file":
                if not isinstance(values.get("token"), str) or not values["token"]:
                    raise InvalidArgumentError("Invalid stored profile token")
            elif "token" in values:
                raise InvalidArgumentError("Invalid stored profile token")
        return tokens

    def _check_token_directory(self) -> None:
        if os.name != "nt":
            info = self.config_dir.stat()
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise PermissionDeniedError("Client credential directory must be owned by the user and not writable by others")

    def _save_private_file(self, path: Path, data: dict) -> None:
        if os.name == "nt" and (
            path == self.secrets_file or any("token" in values for values in data.values())
        ):
            raise PermissionDeniedError("Protected local credential files are not supported on Windows; use an OS keyring")
        try:
            if path == self.tokens_file:
                self._check_token_directory()
            fd, temporary = tempfile.mkstemp(prefix=".adctl-secrets-", suffix=".toml", dir=self.config_dir)
            try:
                with os.fdopen(fd, "wb") as stream:
                    tomli_w.dump(data, stream)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            except BaseException:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                raise
        except PermissionError as error:
            raise PermissionDeniedError("Cannot write the client credential file") from error
        except OSError as error:
            raise InvalidArgumentError("Cannot write the client credential file") from error

    def _keyring_operation(self, operation: str, profile: str, token: str | None = None):
        keyring = _keyring()
        if keyring is None:
            raise InvalidArgumentError("OS keyring is unavailable; restore it to access this profile's token")
        service = f"appdaemon.adctl:{self.config_dir.resolve()}"
        try:
            if operation == "get":
                return keyring.get_password(service, profile)
            if operation == "set":
                keyring.set_password(service, profile, token)
            else:
                keyring.delete_password(service, profile)
        except (keyring.errors.KeyringError, OSError, RuntimeError):
            raise InvalidArgumentError("OS keyring operation failed; check that it is unlocked and available") from None
        return None

    def token(self, profile: str | None) -> str | None:
        if profile is None:
            return None
        values = self._load_tokens().get(profile, {})
        backend = values.get("backend")
        if backend == "file":
            return values["token"]
        if backend == "keyring":
            token = self._keyring_operation("get", profile)
            if not isinstance(token, str) or not token:
                raise InvalidArgumentError("Stored profile token is missing from the OS keyring")
            return token
        return None

    def set_token(self, profile: str, token: str, storage: str = "auto", *, expected_url: str | None = None) -> str:
        validate_profile_name(profile)
        if not isinstance(token, str) or not token or token.strip() != token:
            raise InvalidArgumentError("Token must be non-empty without surrounding whitespace")
        if storage not in {"auto", "file", "keyring"}:
            raise InvalidArgumentError("Token storage must be auto, file, or keyring")
        with self._exclusive_mutation():
            profile_data = self.load()["profiles"].get(profile)
            if profile_data is None:
                raise ResourceNotFoundError("Connection profile does not exist")
            if expected_url is not None and profile_data["url"] != expected_url:
                raise InvalidArgumentError("Profile URL changed during token validation; retry the command")
            self._check_token_directory()
            tokens = self._load_tokens()
            values = tokens.setdefault(profile, {})
            previous = values.get("backend")
            backend = storage if storage != "auto" else previous or ("keyring" if _keyring() else "file")
            if previous and backend != previous:
                raise InvalidArgumentError("Remove the local token before changing its storage backend")
            if backend == "file" and os.name == "nt":
                raise PermissionDeniedError("Protected local credential files are not supported on Windows; use an OS keyring")
            if backend == "keyring":
                self._keyring_operation("set", profile, token)
                if previous == "keyring":
                    return backend
                values.pop("token", None)
            else:
                values["token"] = token
            values["backend"] = backend
            try:
                self._save_private_file(self.tokens_file, tokens)
            except (InvalidArgumentError, PermissionDeniedError):
                if backend == "keyring":
                    try:
                        self._keyring_operation("delete", profile)
                    except InvalidArgumentError:
                        raise InvalidArgumentError("Could not save token metadata or remove the new OS keyring entry") from None
                raise
            return backend

    def _remove_token(self, profile: str, tokens: dict) -> bool:
        values = tokens.get(profile, {})
        backend = values.get("backend")
        if backend is None:
            return False
        if backend == "keyring":
            if self._keyring_operation("get", profile) is not None:
                self._keyring_operation("delete", profile)
        del tokens[profile]
        self._save_private_file(self.tokens_file, tokens)
        return True

    def remove_token(self, profile: str) -> bool:
        validate_profile_name(profile)
        with self._exclusive_mutation():
            if profile not in self.load()["profiles"]:
                raise ResourceNotFoundError("Connection profile does not exist")
            return self._remove_token(profile, self._load_tokens())

    def password(self, profile: str | None = None) -> str | None:
        if value := os.getenv("ADCTL_PASSWORD"):
            return value
        secrets = self._load_secrets()
        if profile and isinstance(secrets.get(profile), dict) and "password" in secrets[profile]:
            return secrets[profile]["password"]
        return secrets.get("password")
