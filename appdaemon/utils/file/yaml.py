import logging
import os
from pathlib import Path
from typing import Any

import yaml

logger = logging.getLogger("AppDaemon._utility.file.yaml")


class _YamlReference(str):
    # Keep tagged keys distinct from string literals with the same text.
    def __eq__(self, other: object) -> bool:
        return isinstance(other, _YamlReference) and str.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self == other

    def __hash__(self) -> int:
        return hash((_YamlReference, str(self)))


class _DuplicateKeyLoader(yaml.SafeLoader):
    """Warns about duplicate keys, which YAML would otherwise silently drop."""

    def compose_mapping_node(self, anchor: str | None) -> yaml.MappingNode:
        # Checked before merge keys (<<) are expanded, because overriding a merged key is valid.
        node = super().compose_mapping_node(anchor)
        seen: dict[tuple[str, str], int] = {}
        for key_node, _ in node.value:
            if not isinstance(key_node, yaml.ScalarNode) or key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = (key_node.tag, key_node.value)
            line = key_node.start_mark.line + 1
            if key in seen:
                logger.warning(
                    "Duplicate key '%s' in %s: line %s replaces line %s",
                    key_node.value,
                    key_node.start_mark.name,
                    line,
                    seen[key],
                )
            seen[key] = line
        return node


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

    yaml.add_constructor("!include", _include_yaml, Loader=yaml.SafeLoader)

    #
    # Read config file using environment variables
    #

    yaml.add_constructor("!env_var", _env_var_yaml, Loader=yaml.SafeLoader)

    #
    # Initially load file to see if secret directive is present
    #
    yaml.add_constructor("!secret", _dummy_secret, Loader=yaml.SafeLoader)
    with file.open("r", encoding="utf-8") as yamlfd:
        logger.debug("Reading config file: %s", file)
        # The file is loaded again below, so only warn about duplicate keys here
        config = yaml.load(yamlfd, Loader=_DuplicateKeyLoader)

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
    try:
        if secrets_file.exists():
            with secrets_file.open("r", encoding="utf-8") as yamlfd:
                global secrets
                secrets = yaml.safe_load(yamlfd)
    except Exception:
        print(
            "ERROR",
            f"Error loading secrets file: {secrets_file}",
        )
        return None

    #
    # Read config file again, this time with secrets
    #

    yaml.add_constructor("!secret", _secret_yaml, Loader=yaml.SafeLoader)

    with file.open("r", encoding="utf-8") as yamlfd:
        return yaml.safe_load(yamlfd)


def _dummy_secret(loader, node):
    pass


def _secret_yaml(loader, node):
    if secrets is None:
        raise ValueError("!secret used but no secrets file found")

    if node.value not in secrets:
        raise ValueError("{} not found in secrets file".format(node.value))

    return secrets[node.value]


def _env_var_yaml(loader, node):
    env_var = node.value
    if env_var not in os.environ:
        raise ValueError("{} not found in as environment variable".format(env_var))

    return os.environ[env_var]


def _include_yaml(loader, node):
    filename = node.value
    if not os.path.isfile(filename) or filename.split(".")[-1] != "yaml":
        raise ValueError("{} is not a valid yaml file".format(filename))

    with open(filename, "r", encoding="utf-8") as f:
        return yaml.load(f, Loader=type(loader))
