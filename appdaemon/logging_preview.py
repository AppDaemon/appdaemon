"""Bounded formatting of synthetic records for the configuration editor."""

import logging
import re
import string
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from appdaemon.logging import AppNameFormatter, JSONFormatter, SyslogLevelPrefixFormatter


class LoggingPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    log_format: str = Field(max_length=4096)
    date_format: str = Field(max_length=512)
    output_format: Literal["text", "json"]
    destination: Literal["file", "stdout", "stderr"]
    level_prefix: Literal["syslog"] | None = None


class _SafeFormatter(string.Formatter):
    def get_field(self, field_name, args, kwargs):
        if not re.fullmatch(r"[A-Za-z_]\w*", field_name):
            raise ValueError("Attribute access and indexing are not supported in the safe preview.")
        if field_name not in kwargs:
            raise ValueError(f"Unknown log record field: {field_name}.")
        return kwargs[field_name], field_name

    def format_field(self, value, format_spec):
        if len(format_spec) > 256 or any(int(number) > 4096 for number in re.findall(r"\d+", format_spec)):
            raise ValueError("Format width or precision exceeds the preview limit.")
        return super().format_field(value, format_spec)


class _SafeStyle(logging.StrFormatStyle):
    def _format(self, record):
        return _SafeFormatter().vformat(self._fmt, (), record.__dict__)


def logging_preview(request: LoggingPreviewRequest) -> dict:
    timestamp = datetime(2030, 5, 6, 7, 8, 9, 123456, tzinfo=timezone.utc)
    record = logging.LogRecord("AppDaemon.ExampleApp", logging.INFO, "example.py", 42, "Example log message", (), None)
    record.created = timestamp.timestamp()
    record.msecs = 123.0
    record.relativeCreated = 123.0
    record.thread = 1
    record.threadName = "ExampleThread"
    record.process = 1
    record.processName = "ExampleProcess"
    record.funcName = "example"
    try:
        if request.level_prefix and request.destination == "file":
            return {"valid": False, "error": "A syslog prefix is supported only for standard output or standard error."}
        if any(int(number) > 4096 for number in re.findall(r"\d+", request.date_format)):
            return {"valid": False, "error": "Date format width exceeds the preview limit."}
        if request.output_format == "text":
            formatter = AppNameFormatter(fmt=request.log_format, datefmt=request.date_format, style="{")
            formatter._style = _SafeStyle(formatter._style._fmt)
        else:
            formatter = JSONFormatter(now=lambda: timestamp, datefmt=request.date_format)
        def format_time(record: logging.LogRecord, datefmt: str | None = None) -> str:
            return timestamp.strftime(datefmt) if datefmt is not None else str(timestamp)

        formatter.formatTime = format_time
        output = (SyslogLevelPrefixFormatter(formatter) if request.level_prefix else formatter).format(record)
        if len(output) > 8192:
            return {"valid": False, "error": "Formatted output exceeds the preview limit."}
        return {"valid": True, "output": output}
    except ValueError as error:
        message = str(error)
        if message.startswith(("Attribute access", "Unknown log record field", "Format width")):
            return {"valid": False, "error": message}
        return {"valid": False, "error": "Invalid log or date format expression."}
    except (KeyError, IndexError, TypeError, OverflowError):
        return {"valid": False, "error": "Invalid log or date format expression."}
