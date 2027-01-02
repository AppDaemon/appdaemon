import logging
import sys
from abc import ABC
from collections.abc import Generator, Iterable, Iterator
from copy import deepcopy
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Discriminator, Field, RootModel, Tag, ValidationError, field_validator
from pydantic_core import PydanticUndefinedType

from appdaemon import exceptions as ade
from appdaemon.dependency import reverse_graph
from appdaemon.utils.file import read_config_file

from .sequence import SequenceConfig


class GlobalModules(RootModel):
    root: set[str]


class BaseApp(BaseModel, ABC):
    """Abstract class to contain logic that's common to both apps and global modules"""

    name: str
    config_path: Path | None = None  # Needs to remain optional because it gets set later
    module_name: str = Field(alias="module")
    """Importable module name.
    """
    dependencies: set[str] = Field(default_factory=set)
    """Other apps that this app depends on. They are guaranteed to be loaded and started before this one.
    """
    disable: bool = False
    priority: float = 50.0

    @property
    def module_is_loaded(self) -> bool:
        return self.module_name in sys.modules

    @field_validator("dependencies", mode="before")
    @classmethod
    def coerce_to_list(cls, value: str | set[str]) -> set[str]:
        return set((value,)) if isinstance(value, str) else value


class GlobalModule(BaseApp):
    global_: Literal[True] = Field(alias="global")
    global_dependencies: set[str] = Field(default_factory=set)
    """Global modules that this app depends on.
    """


class AppConfig(BaseApp, extra="allow"):
    class_name: str = Field(alias="class")
    """Name of the class to use for the app. Must be accessible as an attribute of the imported `module_name`
    """
    pin_app: bool | None = None
    """Pin this app to a particular thread. This is used to ensure that the app is always run on the same thread."""
    pin_thread: int | None = None
    """Which thread ID to pin this app to."""


    log: str | None = None
    log_level: str | None = None

    def __getitem__(self, key: str):
        return getattr(self, key)

    @property
    def args(self) -> dict[str, dict]:
        return self.model_dump(by_alias=True, exclude_unset=True)


def discriminate_app(v: Any):
    match v:
        case dict():
            if v.get("global"):
                return "global"
            else:
                return "app"
    return v


AppOrGlobal = Annotated[
    Annotated[AppConfig, Tag("app")] | Annotated[GlobalModule, Tag("global")],
    Field(discriminator=Discriminator(discriminate_app))
]


def invalid_reason(name: str, cfg: Any) -> str:
    """Describes why a definition isn't valid, without including any of its values because they can be secrets."""
    match name:
        case "global_modules":
            model = GlobalModules
        case "sequence":
            model = SequenceConfig
        case _ if not isinstance(cfg, dict):
            return "it's empty" if cfg is None else "it isn't a dictionary"
        case _:
            model = GlobalModule if discriminate_app(cfg) == "global" else AppConfig
            cfg = {**cfg, "name": name}

    try:
        model.model_validate(cfg)
    except ValidationError as e:
        return ade.describe_validation_errors(e)
    except ade.BadSequenceStepDefinition:
        return "a sequence step isn't valid"
    except Exception as e:
        return type(e).__name__
    return "unknown reason"


def summarize_skipped(skipped: dict[str, list[str]], max_names: int = 5) -> str:
    """Lists the names for each reason, shortened because files with other data can have many keys."""

    def name_list(names: list[str]) -> str:
        res = ", ".join(f"'{name}'" for name in names[:max_names])
        return f"{res} and {extra} more" if (extra := len(names) - max_names) > 0 else res

    return "; ".join(f"{name_list(names)} ({reason})" for reason, names in skipped.items())


class AllAppConfig(RootModel):
    root: dict[
        str | Literal["global_modules", "sequence"],
        AppOrGlobal | GlobalModules | SequenceConfig
    ] = Field(default_factory=dict)

    @field_validator("root", mode="before")
    @classmethod
    def set_app_names(cls, values: dict):
        values = deepcopy(values)
        if not isinstance(values, PydanticUndefinedType):
            for app_name, cfg in values.items():
                if app_name not in ("global_modules", "sequence") and not isinstance(cfg, dict):
                    raise ade.BadAppConfig(app_name, cfg, invalid_reason(app_name, cfg))

                try:
                    match app_name:
                        case "global_modules":
                            values[app_name] = GlobalModules.model_validate(cfg)
                        case "sequence":
                            values[app_name] = SequenceConfig.model_validate(cfg)
                        case _:
                            cfg["name"] = app_name
                            values[app_name] = cfg
                except Exception as exc:
                    raise ade.BadAppConfig(app_name, cfg) from exc
            return values

    def __getitem__(self, key: str):
        return self.root[key]

    @property
    def __iter__(self) -> Iterator[Path]:
        return self.root.__iter__

    @classmethod
    def from_config_file(cls, path: Path):
        return cls.model_validate(read_config_file(path, app_config=True))

    @classmethod
    def from_config_files(cls, paths: Iterable[Path], app_dir: Path | None = None):
        if not isinstance(paths, list):
            paths = list(paths)

        if len(paths) == 0:
            return cls()

        cfg = {}
        for p in paths:
            skipped: dict[str, list[str]] = {}
            try:
                for new, new_cfg in read_config_file(p, app_config=True).items():
                    try:
                        cls.model_validate({new: new_cfg})
                    except Exception:
                        skipped.setdefault(invalid_reason(new, new_cfg), []).append(new)
                        continue

                    if new in cfg:
                        match new:
                            case "global_modules":
                                cfg[new].extend(new_cfg)
                            case "sequence":
                                cfg[new].update(new_cfg)
                            case _:
                                # This is the case for an app being defined more than once
                                # TODO: Log some kind of warning here
                                cfg[new].update(new_cfg)
                    else:
                        cfg[new] = new_cfg

                if skipped:
                    logging.getLogger("AppDaemon").warning(f"Skipped invalid config in {p}: {summarize_skipped(skipped)}")
            except ade.ConfigReadFailure as e:
                logging.getLogger("AppDaemon").warning(f"Failed to read file: {e}")
                continue
        else:
            return cls.model_validate(cfg)

    def depedency_graph(self) -> dict[str, set[str]]:
        """Maps the app names to the other apps that they depend on"""
        return {
            app_name: cfg.dependencies
            for app_name, cfg in self.root.items()
            if isinstance(cfg, (AppConfig, GlobalModule))
            and not cfg.disable
        } # fmt: skip

    def reversed_dependency_graph(self) -> dict[str, set[str]]:
        """Maps each app to the other apps that depend on it"""
        return reverse_graph(self.depedency_graph())

    def app_definitions(self):
        """Returns the app name and associated config for user-defined apps. Does not include global module apps"""
        yield from (
            (app_name, cfg)
            for app_name, cfg in self.root.items()
            if isinstance(cfg, (BaseApp, SequenceConfig))
        ) # fmt: skip

    def global_modules(self) -> list[GlobalModule]:
        return [
            cfg for cfg in self.root.values()
            if isinstance(cfg, GlobalModule)
        ] # fmt: skip

    def app_names(self) -> set[str]:
        """Returns all the app names for regular user apps and global module apps"""
        return set(app_name for app_name, cfg in self.root.items() if isinstance(cfg, BaseApp))

    def apps_from_file(self, paths: Iterable[Path]):
        if not isinstance(paths, set):
            paths = set(paths)

        return set(
            app_name
            for app_name, cfg in self.root.items()
            if isinstance(cfg, BaseApp) and
            cfg.config_path in paths
        ) # fmt: skip

    def active_apps(self) -> Generator[tuple[str, AppConfig]]:
        for app_name, cfg in self.root.items():
            match cfg:
                case AppConfig(disable=False):
                    yield app_name, cfg

    def active_app_count(self) -> int:
        """Active in this case means not disabled"""
        return len(list(self.active_apps()))

    def pinned_apps(self) -> Generator[tuple[str, AppConfig]]:
        for app_name, cfg in self.active_apps():
            match cfg:
                case AppConfig(pin_app=pin) if bool(pin):
                    yield app_name, cfg

    def pinned_app_count(self) -> int:
        """Active in this case means not disabled"""
        return len(list(self.pinned_apps()))

    def get_active_app_count(self) -> tuple[int, int, int]:
        active = 0
        inactive = 0
        glbl = 0
        for cfg in self.root.values():
            if isinstance(cfg, AppConfig):
                if cfg.disable:
                    inactive += 1
                else:
                    active += 1
            elif isinstance(cfg, GlobalModule):
                glbl += 1
        return active, inactive, glbl
