import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
import tomli

from .snapshot import read_bytes

logger = logging.getLogger("AppDaemon._utility.file.yaml")


@dataclass
class YamlSecretContext:
    main_file: Path
    _secrets: dict[str, Any] | None = field(default=None, repr=False)
    _main_loaded: bool = field(default=False, repr=False)


_secret_context: ContextVar[YamlSecretContext | None] = ContextVar("yaml_secret_context", default=None)


@contextmanager
def yaml_secret_context(context: YamlSecretContext | None) -> Generator[None]:
    token = _secret_context.set(context)
    try:
        yield
    finally:
        _secret_context.reset(token)


class _YamlReference(str):
    # Keep tagged keys distinct from string literals with the same text.
    def __eq__(self, other: object) -> bool:
        return isinstance(other, _YamlReference) and str.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    def __hash__(self) -> int:
        return hash((_YamlReference, str(self)))


class _RoundTripLoader(yaml.SafeLoader):
    pass


class _RoundTripDumper(yaml.SafeDumper):
    pass


def _read_reference(loader: yaml.SafeLoader, node: yaml.ScalarNode) -> _YamlReference:
    return _YamlReference(f"{node.tag} {loader.construct_scalar(node)}")


def _write_reference(dumper: yaml.SafeDumper, reference: _YamlReference) -> yaml.ScalarNode:
    tag, value = reference.split(" ", 1)
    return dumper.represent_scalar(tag, value)


for _tag in ("!include", "!env_var", "!secret"):
    _RoundTripLoader.add_constructor(_tag, _read_reference)
_RoundTripDumper.add_representer(_YamlReference, _write_reference)


def write_yaml_config(path, **kwargs):
    with open(path, "w") as stream:
        yaml.dump(kwargs, stream, Dumper=_RoundTripDumper)


def read_yaml_config(file: Path, *, resolve_references: bool = True) -> dict[str, dict[str, Any]] | None:
    if not resolve_references:
        with file.open("r", encoding="utf-8") as stream:
            config = yaml.load(stream, Loader=_RoundTripLoader)
        return config if isinstance(config, dict) else None

    #
    # First locate secrets file
    #
    #    try:
    #
    # Read config file using include directory
    #

    class ConfigLoader(yaml.SafeLoader):
        pass

    ConfigLoader.add_constructor("!include", _include_yaml)

    #
    # Read config file using environment variables
    #

    ConfigLoader.add_constructor("!env_var", _env_var_yaml)

    #
    # Initially load file to see if secret directive is present
    #
    ConfigLoader.add_constructor("!secret", _dummy_secret)
    data = read_bytes(file).decode("utf-8")
    logger.debug("Reading config file: %s", file)
    config = yaml.load(data, Loader=ConfigLoader)

    # No need to keep processing if the file is empty
    if not bool(config):
        return {}

    if "secrets" in config:
        secrets_file = Path(config["secrets"])
    else:
        secrets_file = file.with_name("secrets.yaml")

    #
    # Read Secrets
    #
    context = _secret_context.get()
    secrets = context._secrets if context is not None else None
    try:
        if secrets_file.exists():
            secret_data = read_bytes(secrets_file).decode("utf-8")
            secrets = tomli.loads(secret_data) if secrets_file.suffix.lower() == ".toml" else yaml.safe_load(secret_data)
            if secrets is not None and not isinstance(secrets, dict):
                raise ValueError("Secrets file must contain a mapping")
    except (OSError, UnicodeError, yaml.YAMLError, tomli.TOMLDecodeError) as error:
        logger.error("Failed to load secrets file (%s)", type(error).__name__)
        raise ValueError("Unable to load secrets file") from None

    #
    # Read config file again, this time with secrets
    #

    def secret_yaml(loader, node):
        if secrets is None:
            raise ValueError("!secret used but no secrets file found")
        if node.value not in secrets:
            raise ValueError("{} not found in secrets file".format(node.value))
        return secrets[node.value]

    ConfigLoader.add_constructor("!secret", secret_yaml)
    config = yaml.load(data, Loader=ConfigLoader)
    if context is not None and not context._main_loaded and file.resolve() == context.main_file.resolve():
        context._secrets = secrets
        context._main_loaded = True
    return config


def _dummy_secret(loader, node):
    pass


def _env_var_yaml(loader, node):
    env_var = node.value
    if env_var not in os.environ:
        raise ValueError("{} not found in as environment variable".format(env_var))

    return os.environ[env_var]


def _include_yaml(loader, node):
    filename = node.value
    if not os.path.isfile(filename) or filename.split(".")[-1] != "yaml":
        raise ValueError("{} is not a valid yaml file".format(filename))

    return yaml.load(read_bytes(Path(filename)).decode("utf-8"), Loader=type(loader))
