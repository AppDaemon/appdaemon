import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, SecretStr, model_validator

from appdaemon.utils.state import ADWritebackType

from .common import ParsedTimedelta

LEVELS = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class StorageConfig(BaseModel):
    url: SecretStr | None = None


class AppDaemonCLIKwargs(BaseModel):
    config: Path
    configfile: Path
    moduledebug: dict[str, LEVELS] = Field(default_factory=dict)
    debug: LEVELS | None = None
    timewarp: float | None = None
    starttime: datetime | None = None
    endtime: datetime | None = None
    profiledash: bool = False
    write_toml: bool = False
    pidfile: Path | None = None

    def print(self):
        print(json.dumps(self.model_dump(mode="json", exclude_defaults=True), indent=4))


class FilterConfig(BaseModel):
    command_line: str
    input_ext: str
    output_ext: str


class NamespaceConfig(BaseModel):
    writeback: ADWritebackType | None = None
    persist: bool = Field(default=False)
    save_interval: ParsedTimedelta = Field(default=timedelta(seconds=1))

    @model_validator(mode="before")
    @classmethod
    def validate_persistence(cls, values: Any):
        """Sets persistence to True if writeback is set to safe or hybrid.

        Also handles backward compatibility by converting the legacy 'persistent'
        field name to 'persist'.
        """
        match values:
            case dict():
                # Handle backward compatibility: convert 'persistent' to 'persist'
                if "persistent" in values:
                    values["persist"] = values.pop("persistent")
                if values.get("writeback") is not None:
                    values["persist"] = True
            case _ if getattr(values, "writeback", None) is not None:
                values.persist = True
        return values

    @model_validator(mode="after")
    def validate_writeback(self):
        """Makes the writeback safe by default if persist is set to True."""
        if self.persist and self.writeback is None:
            self.writeback = ADWritebackType.safe
        return self
