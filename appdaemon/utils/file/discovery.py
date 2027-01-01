from dataclasses import dataclass
from pathlib import Path
from collections.abc import Iterable

from appdaemon.exceptions import ConfigurationConflict

MAIN_CONFIG_FILES = ("appdaemon.yaml", "appdaemon.toml")


@dataclass(frozen=True)
class AppConfigFileSelection:
    candidates: tuple[Path, ...]
    selected: tuple[Path, ...]
    shadowed: tuple[tuple[Path, Path], ...]


def resolve_app_config_files(paths: Iterable[Path]) -> AppConfigFileSelection:
    candidates = tuple(sorted({Path(path).resolve() for path in paths}))
    grouped: dict[Path, dict[str, list[Path]]] = {}
    for path in candidates:
        suffix = path.suffix.lower()
        if suffix not in {".yaml", ".yml", ".toml"}:
            continue
        grouped.setdefault(path.with_suffix(""), {}).setdefault(suffix, []).append(path)

    selected: list[Path] = []
    shadowed: list[tuple[Path, Path]] = []
    for stem, formats in sorted(grouped.items(), key=lambda entry: str(entry[0])):
        yaml_files = formats.get(".yaml", []) + formats.get(".yml", [])
        if len(yaml_files) > 1:
            rendered = ", ".join(str(path) for path in sorted(yaml_files))
            raise ConfigurationConflict(f"Conflicting YAML app configuration files for '{stem}': {rendered}")

        toml_files = formats.get(".toml", [])
        if yaml_files:
            yaml_file = yaml_files[0]
            selected.append(yaml_file)
            shadowed.extend((path, yaml_file) for path in toml_files)
        else:
            selected.extend(toml_files)

    return AppConfigFileSelection(
        candidates=candidates,
        selected=tuple(sorted(selected)),
        shadowed=tuple(sorted(shadowed)),
    )
