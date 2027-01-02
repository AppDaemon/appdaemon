from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, Field, PrivateAttr, model_validator
from typing_extensions import deprecated

from appdaemon import utils
from appdaemon.extensions import ExtensionConfig
from appdaemon.models.config.misc import StorageConfig
from appdaemon.utils.file.yaml import YamlSecretContext, yaml_secret_context
from appdaemon.utils.file.snapshot import capture_sources

from .appdaemon import AppDaemonConfig, AuthConfig
from .dashboard import DashboardConfig
from .http import HTTPConfig
from .log import AppDaemonFullLogConfig
from .misc import AppDaemonCLIKwargs


class MainConfig(BaseModel):
    _source_snapshot: dict[Path, bytes] = PrivateAttr(default_factory=dict)
    _startup_normalized: bool = PrivateAttr(default=False)
    appdaemon: AppDaemonConfig
    auth: AuthConfig = Field(default_factory=AuthConfig)
    storage: StorageConfig | None = None
    extensions: dict[str, ExtensionConfig] = Field(default_factory=dict)
    hadashboard: DashboardConfig | None = None
    admin: dict[str, Any] | None = None
    old_admin: dict[str, Any] | None = None
    api: dict[str, Any] | None = None
    http: HTTPConfig | None = None
    logs: AppDaemonFullLogConfig = Field(default_factory=AppDaemonFullLogConfig)
    log: Annotated[dict | None, deprecated("'log' directive deprecated, please convert to new 'logs' syntax")] = None

    @model_validator(mode="after")
    def validate_stream_transport(self) -> "MainConfig":
        if self.http is not None and self.auth.mode in {"managed", "managed_legacy"} and self.http.transport != "ws":
            raise ValueError("Managed authentication requires WebSocket stream transport")
        return self

    @classmethod
    def from_config_file(cls, file: str | Path):
        file = file if isinstance(file, Path) else Path(file)
        context = YamlSecretContext(file)
        with capture_sources() as sources, yaml_secret_context(context):
            raw_cfg = utils.read_config_file(file)
        match raw_cfg:
            case {"appdaemon": dict() as cfg}:
                cfg["config_file"] = file
                cfg["config_dir"] = file.parent
                model = cls.model_validate(raw_cfg)
                model.appdaemon._yaml_secret_context = context
                model._source_snapshot = dict(sources)
                return model
            case _:
                raise ValueError(f"Invalid configuration file: {file}")

    @classmethod
    def from_cli_kwargs(cls, cli_kwargs: AppDaemonCLIKwargs):
        cfg = cls.from_config_file(cli_kwargs.configfile)
        cfg.appdaemon.config_dir = cli_kwargs.config

        if cli_kwargs.debug:
            cfg.appdaemon.loglevel = cli_kwargs.debug

        if cli_kwargs.moduledebug:
            cfg.appdaemon.module_debug = cli_kwargs.moduledebug

        return cfg

    @model_validator(mode="before")
    @classmethod
    def validate_ad_cfg(cls, data: Any) -> Any:
        # replace None values with empty dictionaries
        if isinstance(data, dict):
            data = {key: val if val is not None else {} for key, val in data.items()}
        return data


def process_restart_sections(initial: MainConfig, candidate: MainConfig) -> tuple[str, ...]:
    """Return process-owned configuration sections that prevent runtime reload."""
    sections = []
    if candidate.logs != initial.logs:
        sections.append("logs")
    if candidate.appdaemon.module_debug != initial.appdaemon.module_debug:
        sections.append("appdaemon.module_debug")
    if candidate.appdaemon.uvloop != initial.appdaemon.uvloop:
        sections.append("appdaemon.uvloop")
    return tuple(sections)
