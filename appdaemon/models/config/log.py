from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel, model_validator

from .common import LogPath, LogLevel, ParsedTimedelta

RUNTIME_FILTER_TIMEOUT = 0.1

SYSTEM_LOG_NAME_MAP = {
    "main_log": 'AppDaemon',
    "error_log": 'Error',
    "access_log": 'Access',
    "diag_log": 'Diag',
    "audit": "Audit",
}


class AppDaemonLogConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    filename: LogPath = "STDOUT"
    name: str | None = None
    level: LogLevel = 'INFO'
    log_generations: int = 3
    log_size: int = 1000000
    format_: str = Field(default="{asctime} {levelname} {appname}: {message}", alias="format")
    date_format: str = "%Y-%m-%d %H:%M:%S.%f"
    output_format: Literal["text", "json"] = "text"
    filter_threshold: int = 1
    filter_timeout: ParsedTimedelta = timedelta(seconds=0.9)
    filter_repeat_delay: ParsedTimedelta = timedelta(seconds=5.0)
    level_prefix: Literal["syslog"] | None = None


class AppDaemonFullLogConfig(RootModel):
    root: dict[str, AppDaemonLogConfig] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_log_names(self) -> "AppDaemonFullLogConfig":
        for log_name, log_config in self.root.items():
            log_config.name = log_config.name or SYSTEM_LOG_NAME_MAP.get(log_name)
            if log_config.name is None:
                raise ValueError(f"Log name must be specified for custom logs: {log_name}")
        return self
