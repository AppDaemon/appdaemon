import errno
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
                    tomli_w.dump(data, stream)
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

    def password(self, profile: str | None = None) -> str | None:
        if value := os.getenv("ADCTL_PASSWORD"):
            return value
        try:
            with self.secrets_file.open("rb") as stream:
                if os.name != "nt" and stat.S_IMODE(self.secrets_file.stat().st_mode) & 0o077:
                    raise PermissionDeniedError("Client credential file permissions must be restricted to its owner")
                secrets = tomli.load(stream)
        except FileNotFoundError:
            return None
        except PermissionDeniedError:
            raise
        except tomli.TOMLDecodeError as error:
            raise InvalidArgumentError("Malformed client credential file") from error
        except PermissionError as error:
            raise PermissionDeniedError("Cannot read the client credential file") from error
        except OSError as error:
            raise InvalidArgumentError("Cannot read the client credential file") from error

        if not isinstance(secrets, dict):
            raise InvalidArgumentError("Client credential file must be a TOML table")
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
        if profile and isinstance(secrets.get(profile), dict):
            return secrets[profile]["password"]
        return secrets.get("password")
