import datetime
import json
import logging
import re
import sys
import traceback
import uuid
from collections import OrderedDict
from logging import Logger, LogRecord, StreamHandler
from logging.handlers import RotatingFileHandler
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Union

from .appdaemon import AppDaemon
from .models.config.log import RUNTIME_FILTER_TIMEOUT
from .utils.functools import _sanitize_kwargs
from .utils.log_context import log_event_app, log_event_processing
from .utils.misc import Singleton, callback_kwargs_metadata
from .utils.misc import deepcopy as ad_deepcopy
from .utils.threading import run_in_executor
from .log_history import HistoryHandler, LogHistory

if TYPE_CHECKING:
    from .adapi import ADAPI


def configure_utf8_streams() -> None:
    """Configure standard output streams to encode log messages as UTF-8."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")


class DuplicateFilter(logging.Filter):
    """:class:`logging.Filter` that filters duplicate messages"""

    threshold: float
    timeout: float
    delay: float
    filtering: bool
    """Flag to track if the filter is active or not.
    """

    def __init__(self, logger: logging.Logger, threshold: float, delay: float, timeout: float):
        self.logger = logger
        self.last_log = None
        self.current_count = 0
        self.threshold = threshold
        self.delay = delay
        self.filtering = False
        self.start_time = None
        self.first_time = True
        self.timeout = timeout
        self.last_log_time = None

    def filter(self, record: logging.LogRecord) -> bool | LogRecord:
        if record.msg == "Previous message repeated %s times":
            return True
        if self.threshold == 0:
            return True
        current_log = (record.module, record.levelno, record.msg, record.args)
        if current_log != self.last_log:
            if self.filtering is True:
                # After a periodic notice, current_count holds only the repeats since that notice
                count = self.current_count - self.threshold + 1 if self.first_time else self.current_count
                if count > 0:
                    self.logger.log(self.last_log[1], "Previous message repeated %s times", count)
            self.last_log = current_log
            result = True
            self.current_count = 0
            self.filtering = False
            self.start_time = None
            self.first_time = True
            self.last_log_time = datetime.datetime.now()
        else:
            now = datetime.datetime.now()
            # Reset if we haven't exceeded the initial grace period
            if self.filtering is False and now - self.last_log_time >= datetime.timedelta(seconds=self.timeout):
                return True

            if self.start_time is not None and now - self.start_time >= datetime.timedelta(seconds=self.delay):
                self.start_time = now
                if self.first_time is True:
                    count = self.current_count - self.threshold + 1
                    self.first_time = False
                else:
                    count = self.current_count + 1

                self.logger.info("Previous message repeated %s times", count)
                self.current_count = 0
                result = True
            else:
                if self.filtering is False and self.current_count >= self.threshold - 1:
                    self.filtering = True
                    self.start_time = datetime.datetime.now()
                if self.filtering is True:
                    result = False
                else:
                    result = True
                    self.last_log_time = datetime.datetime.now()
                self.current_count += 1
        return result


class SyslogLevelPrefixFormatter(logging.Formatter):
    """Prefixes each line from another formatter with its syslog priority (``<N>``), as read by systemd-journald and similar collectors."""

    line_max = 48 * 1024
    """journald's default ``LineMax``, in bytes."""

    def __init__(self, formatter: logging.Formatter):
        super().__init__()
        self.formatter = formatter

    @staticmethod
    def priority(levelno: int) -> int:
        """Returns the syslog priority for a logging level; levels between the standard ones round down to the less severe."""
        if levelno >= logging.CRITICAL:
            return 2
        if levelno >= logging.ERROR:
            return 3
        if levelno >= logging.WARNING:
            return 4
        if levelno >= logging.INFO:
            return 6
        return 7

    def format(self, record):
        # journald starts a new entry at every newline and NUL, and after LineMax bytes, and reads each entry's prefix on its own
        prefix = f"<{self.priority(record.levelno)}>"
        parts = re.split(r"([\n\0])", self.formatter.format(record))
        return "".join(part if i % 2 else self._prefix_chunks(prefix, part) for i, part in enumerate(parts))

    def _prefix_chunks(self, prefix: str, line: str) -> str:
        """Returns the line prefixed, broken with newlines into chunks journald won't split, each with the prefix."""
        # A chunk and its prefix must be shorter than LineMax, or journald splits before reaching the newline after it
        size = self.line_max - len(prefix) - 1
        if len(line) <= size // 4:  # a character is at most 4 bytes in UTF-8
            return prefix + line
        data = line.encode("utf-8", "surrogatepass")
        chunks = []
        start = 0
        while True:
            end = min(start + size, len(data))
            while end < len(data) and data[end] & 0xC0 == 0x80:  # don't split a multi-byte character
                end -= 1
            chunks.append(prefix + data[start:end].decode("utf-8", "surrogatepass"))
            if end == len(data):
                return "\n".join(chunks)
            start = end


class AppNameFormatter(logging.Formatter):
    """Logger formatter to add 'appname' as an interpolatable field."""

    def __init__(self, fmt=None, datefmt=None, style=None):
        super().__init__(fmt, datefmt, style)

    def usesTime(self) -> bool:
        """
        Override to ensure asctime is always available, as LogSubscriptionHandler depends on it being available.
        """
        return True

    def format(self, record):
        #
        # Figure out the name of the app and add it to the LogRecord
        # Each logger is named after the app so split it out form the logger name
        #
        try:
            appname = record.name
            modulename = record.name
            if "." in record.name:
                loggers = record.name.split(".")
                name = loggers[len(loggers) - 1]
                if name[0] == "_":
                    # It's a module
                    appname = "AppDaemon"
                    modulename = "AD:" + name[1:]
                else:
                    # It's an app
                    appname = name
                    modulename = "App:" + appname

            record.modulename = modulename
            record.appname = appname
            result = super().format(record)
        except Exception:
            raise

        return result


class JSONFormatter(AppNameFormatter):
    """Formats each record as a single-line JSON object, for log collectors that parse structured logs."""

    def __init__(self, now: Callable[[], datetime.datetime], datefmt=None):
        super().__init__(fmt="{message}", datefmt=datefmt, style="{")
        self.now = now

    def format(self, record):
        # The parent fills in appname, message, asctime and exc_text on the record
        super().format(record)
        timestamp = self.now()
        if timestamp.tzinfo is None:
            timestamp = timestamp.astimezone()
        entry = {
            "timestamp": timestamp.isoformat(),
            "level": record.levelname,
            "app": record.appname,
            "logger": record.name,
            "message": record.message,
        }
        if record.exc_text:
            entry["exception"] = record.exc_text
        if record.stack_info:
            entry["stack_info"] = self.formatStack(record.stack_info)
        return json.dumps(entry, ensure_ascii=False)


def log_event_filter(record: LogRecord) -> bool:
    """Drops messages below ``INFO`` about processing a log event, if a message below ``INFO`` led to it."""
    levels = log_event_processing.get()
    return record.levelno >= logging.INFO or levels is None or levels[0] >= logging.INFO


class LogSubscriptionHandler(StreamHandler):
    """Handle apps that subscribe to logs.

    This Handler requires that it's formatter is an instance of AppNameFormatter.

    """

    def __init__(self, ad: AppDaemon, type):
        StreamHandler.__init__(self)
        self.AD = ad
        self.type = type

    def emit(self, record):
        if self.AD is None or self.AD.stopping:
            return
        levels = log_event_processing.get()
        lowest, highest = levels or (record.levelno, -1)
        # If a message below INFO led here, more severe messages than any so far are sent. The levels only rise, so
        # that can't loop while the context is kept.
        if levels and (lowest >= logging.INFO or record.levelno <= highest):
            app = log_event_app.get()
            # App loggers are children named after the app, including custom and error logs.
            if max(record.levelno, lowest) < logging.INFO or app is None or not (record.name.endswith(f".{app}") or f".{app}." in record.name):
                return
        logger = self.AD.logging.get_logger()
        token = log_event_processing.set((min(record.levelno, lowest), max(record.levelno, highest)))
        app_token = log_event_app.set(None)
        try:
            if self.AD is not None and self.AD.callbacks is not None and self.AD.events is not None and self.AD.thread_async is not None:
                try:
                    msg = self.format(record)
                except TypeError as e:
                    logger.warning("Log formatting error - '%s'", e)
                    logger.warning("message: %s, args: %s", record.msg, record.args)
                    return
                record.ts = datetime.datetime.fromtimestamp(record.created)
                self.AD.thread_async.call_async_no_wait(
                    self.AD.events.process_event,
                    "admin",
                    {
                        "event_type": "__AD_LOG_EVENT",
                        "data": {
                            "level": record.levelname,
                            "app_name": record.appname,
                            "message": record.message,
                            "type": "log",
                            "log_type": self.type,
                            "asctime": record.asctime,
                            "ts": record.ts,
                            "formatted_message": msg,
                        },
                    },
                )
        except Exception:
            logger.error("-" * 60)
            logger.error("Unexpected error occurred in LogSubscriptionHandler.emit()")
            logger.error("-" * 60)
            logger.error(traceback.format_exc())
            logger.error("-" * 60)
        finally:
            log_event_app.reset(app_token)
            log_event_processing.reset(token)


class Logging(metaclass=Singleton):
    """Creates and configures the Python logging. The top-level logger is called ``AppDaemon``. Child loggers are created with :meth:`~Logging.get_child`."""

    AD: "AppDaemon"
    """Reference to the top-level AppDaemon container object
    """
    name: str = "_logging"

    config: dict[str, dict[str, Any]]

    log_levels = {
        "CRITICAL": 50,
        "ERROR": 40,
        "WARNING": 30,
        "INFO": 20,
        "DEBUG": 10,
        "NOTSET": 0,
    }

    def __init__(self, config: Optional[Dict] = None, log_level: str = "INFO"):
        configure_utf8_streams()
        self.log_history = LogHistory()
        self.AD = None
        self.tz = None

        logging.raiseExceptions = False

        # Set up defaults

        default_filename = "STDOUT"
        default_logsize = 1000000
        default_log_generations = 3
        default_format = "{asctime} {levelname} {appname}: {message}"
        default_date_format = "%Y-%m-%d %H:%M:%S.%f"
        default_filter_threshold = 1
        default_filter_timeout = RUNTIME_FILTER_TIMEOUT
        default_filter_repeat_delay = 5
        self.log_level = log_level

        self.config = {
            "main_log": {
                "name": "AppDaemon",
                "filename": default_filename,
                "log_generations": default_log_generations,
                "log_size": default_logsize,
                "format": default_format,
                "date_format": default_date_format,
                "logger": None,
                "formatter": None,
                "filter_threshold": default_filter_threshold,
                "filter_timeout": default_filter_timeout,
                "filter_repeat_delay": default_filter_repeat_delay,
            },
            "error_log": {
                "name": "Error",
                "filename": "STDERR",
                "log_generations": default_log_generations,
                "log_size": default_logsize,
                "format": default_format,
                "date_format": default_date_format,
                "logger": None,
                "formatter": None,
                "filter_threshold": default_filter_threshold,
                "filter_timeout": default_filter_timeout,
                "filter_repeat_delay": default_filter_repeat_delay,
            },
            "access_log": {"name": "Access", "alias": "main_log"},
            "diag_log": {"name": "Diag", "alias": "main_log"},
        }

        # Merge in any user input

        if config is not None:
            for log in config:
                if log not in self.config:
                    # it's a new log - set it up with some defaults
                    self.config[log] = {}
                    self.config[log]["filename"] = default_filename
                    self.config[log]["log_generations"] = default_log_generations
                    self.config[log]["log_size"] = default_logsize
                    self.config[log]["format"] = "{asctime} {levelname} {appname}: {message}"
                    self.config[log]["date_format"] = default_date_format
                    self.config[log]["filter_threshold"] = default_filter_threshold
                    self.config[log]["filter_timeout"] = default_filter_timeout
                    self.config[log]["filter_repeat_delay"] = default_filter_repeat_delay
                    # Copy over any user defined fields
                    for arg in config[log]:
                        self.config[log][arg] = config[log][arg]
                elif "alias" in self.config[log] and "alias" not in config[log]:
                    # A file aliased by default that the user has supplied one or more config items for
                    # We need to remove the alias tag and populate defaults
                    self.config[log]["filename"] = default_filename
                    self.config[log]["log_generations"] = default_log_generations
                    self.config[log]["log_size"] = default_logsize
                    self.config[log]["format"] = "{asctime} {levelname} {appname}: {message}"
                    self.config[log]["date_format"] = default_date_format
                    self.config[log]["filter_threshold"] = default_filter_threshold
                    self.config[log]["filter_timeout"] = default_filter_timeout
                    self.config[log]["filter_repeat_delay"] = default_filter_repeat_delay
                    self.config[log].pop("alias")
                    for arg in config[log]:
                        self.config[log][arg] = config[log][arg]
                else:
                    # A regular file, just fill in the blanks
                    for arg in config[log]:
                        if config[log][arg] is not None:
                            self.config[log][arg] = config[log][arg]

        # Build the logs

        for log in self.config:
            args = self.config[log]
            if "alias" not in args:
                output_format = args.get("output_format", "text")
                if output_format == "text":
                    formatter = AppNameFormatter(fmt=args["format"], datefmt=args["date_format"], style="{")
                elif output_format == "json":
                    formatter = JSONFormatter(now=self.current_time, datefmt=args["date_format"])
                else:
                    raise ValueError(f"Invalid output_format '{output_format}' for log '{log}', expected 'text' or 'json'")
                args["formatter"] = formatter
                formatter.formatTime = self.get_time
                logger = logging.getLogger(args["name"])
                logger.addFilter(
                    DuplicateFilter(
                        logger,
                        args["filter_threshold"],
                        args["filter_repeat_delay"],
                        args["filter_timeout"],
                    )
                )
                args["logger"] = logger
                logger.setLevel(args.get("level", log_level if log_level is not None else "INFO"))
                logger.propagate = False
                level_prefix = args.get("level_prefix")
                if level_prefix not in (None, "syslog"):
                    raise ValueError(f"Invalid level_prefix '{level_prefix}' for log '{log}', expected 'syslog'")
                if level_prefix is not None and args["filename"] not in ("STDOUT", "STDERR"):
                    raise ValueError(f"level_prefix is only supported for logs written to STDOUT or STDERR, not log '{log}'")
                if args["filename"] == "STDOUT":
                    handler = logging.StreamHandler(stream=sys.stdout)
                elif args["filename"] == "STDERR":
                    handler = logging.StreamHandler(stream=sys.stderr)
                else:
                    handler = RotatingFileHandler(
                        args["filename"],
                        maxBytes=args["log_size"],
                        backupCount=args["log_generations"],
                        encoding="utf-8",
                    )
                self.config[log]["handler"] = handler
                handler.setFormatter(formatter if level_prefix is None else SyslogLevelPrefixFormatter(formatter))
                self.config[log]["history_handler"] = HistoryHandler(self.log_history, log)
                logger.addHandler(self.config[log]["history_handler"])
                logger.addHandler(handler)

        # Setup any aliases

        for log in self.config:
            if "alias" in self.config[log]:
                self.config[log]["logger"] = self.config[self.config[log]["alias"]]["logger"]
                self.config[log]["formatter"] = self.config[self.config[log]["alias"]]["formatter"]
                self.config[log]["filename"] = self.config[self.config[log]["alias"]]["filename"]
                self.config[log]["log_generations"] = self.config[self.config[log]["alias"]]["log_generations"]
                self.config[log]["log_size"] = self.config[self.config[log]["alias"]]["log_size"]
                self.config[log]["format"] = self.config[self.config[log]["alias"]]["format"]
                self.config[log]["date_format"] = self.config[self.config[log]["alias"]]["date_format"]
                self.config[log]["filter_threshold"] = self.config[self.config[log]["alias"]]["filter_threshold"]
                self.config[log]["filter_timeout"] = self.config[self.config[log]["alias"]]["filter_timeout"]
                self.config[log]["filter_repeat_delay"] = self.config[self.config[log]["alias"]]["filter_repeat_delay"]

        self.logger = self.get_logger()
        self.error = self.get_error()

    async def manage_services(self, namespace, domain, service, kwargs):
        if domain == "logs" and service == "get_admin":
            ml = 50
            if "maxlines" in kwargs:
                ml = kwargs["maxlines"]

            return await self.get_admin_logs(ml)

    def dump_log_config(self):
        for log in self.config:
            self.logger.info("Added log: %s", self.config[log]["name"])
            self.logger.debug("  filename:    %s", self.config[log]["filename"])
            self.logger.debug("  size:        %s", self.config[log]["log_size"])
            self.logger.debug("  generations: %s", self.config[log]["log_generations"])
            self.logger.debug("  format:      %s", self.config[log]["format"])

    def current_time(self) -> datetime.datetime:
        """Returns the time to stamp log records with, following AppDaemon's clock (time travel) and time zone."""
        if self.AD is not None and self.AD.sched is not None and not self.AD.sched.is_realtime():
            return self.AD.sched.get_now_sync().astimezone(self.tz)
        if self.tz is not None:
            return datetime.datetime.now(datetime.timezone.utc).astimezone(self.tz)
        return datetime.datetime.now()

    def get_time(logger, record, format=None):
        ts = logger.current_time()
        if format is not None:
            return ts.strftime(format)
        else:
            return str(ts)

    def set_tz(self, tz):
        self.tz = tz

    def separate_error_log(self) -> bool:
        return self.config["error_log"]["filename"] != "STDERR" and self.config["main_log"]["filename"] != "STDOUT" and not self.is_alias("error_log")

    def register_ad(self, ad: "AppDaemon"):
        """Adds a reference to the top-level ``AppDaemon`` object. This is necessary because the Logging object gets created first."""
        if self.AD is ad:
            return
        if self.AD is not None and self.AD.stopping:
            from .runtime import RuntimeShutdownError
            raise RuntimeShutdownError("The previous AppDaemon runtime has not retired safely")
        self.AD = ad

        # set module debug levels
        for name, level in self.AD.module_debug.root.items():
            logging.getLogger(name).setLevel(level)

        # Log Subscriptions

        for log in self.config:
            if not self.is_alias(log):
                lh = LogSubscriptionHandler(self.AD, log)
                lh.setFormatter(self.config[log]["formatter"])
                lh.setLevel(logging.NOTSET)
                self.config[log]["logger"].addHandler(lh)

    def unregister_ad(self, ad: "AppDaemon", *, keep_binding: bool = False) -> None:
        """Detach only subscriptions captured by this retiring runtime."""
        for logger in {config["logger"] for config in self.config.values()}:
            for handler in list(logger.handlers):
                if isinstance(handler, LogSubscriptionHandler) and handler.AD is ad:
                    logger.removeHandler(handler)
                    handler.close()
        if not keep_binding and self.AD is ad:
            self.AD = None

    # Logger Objects
    def get_error(self) -> Logger:
        """Gets the top-level error log

        Returns:
            Logger: Python logger named ``Error``
        """
        return self.config["error_log"]["logger"]

    def get_logger(self) -> Logger:
        """Gets the top-level log

        Returns:
            Logger: Python logger named ``AppDaemon``
        """
        return self.config["main_log"]["logger"]

    def get_access(self) -> Logger:
        """
        Returns:
            Logger: Python logger named ``Access``
        """
        return self.config["access_log"]["logger"]

    def get_diag(self) -> Logger:
        """
        Returns:
            Logger: Python logger named ``Diag``
        """
        return self.config["diag_log"]["logger"]

    def get_audit(self) -> Logger:
        """Return the dedicated audit logger, or the main logger for default routing."""
        audit = self.config.get("audit")
        if audit is not None:
            return audit["logger"]
        return self.get_logger()

    def get_filename(self, log: str):
        return self.config[log]["filename"]

    def get_user_log(self, app: "ADAPI", log: str) -> Logger | None:
        if log not in self.config:
            app.err.error("User defined log %s not found", log)
            return None
        return self.config[log]["logger"]

    def get_child(self, name: str, is_app: bool = False) -> Logger:
        """Creates a logger with the name ``AppDaemon.<name>``. Automatically adds a :class:`~DuplicateFilter` with the config options from ``main_log``:

        - filter_threshold
        - filter_repeat_delay
        - filter_timeout

        Args:
            name (str): Child name for the logger.
            is_app (bool, optional): Whether the logger belongs to an app, whose messages are always written.

        Returns:
            Logger: Child logger
        """
        logger = self.get_logger().getChild(name)
        if not is_app:
            logger.addFilter(log_event_filter)
        logger.addFilter(
            DuplicateFilter(
                logger,
                self.config["main_log"]["filter_threshold"],
                self.config["main_log"]["filter_repeat_delay"],
                self.config["main_log"]["filter_timeout"],
            )
        )

        if name in self.AD.module_debug.root:
            logger.setLevel(self.AD.module_debug.root[name])
        else:
            logger.setLevel(self.AD.loglevel)

        return logger

    def get_log_sources(self):
        sources = []
        for log, config in self.config.items():
            canonical = log
            visited = set()
            while canonical in self.config and "alias" in self.config[canonical] and canonical not in visited:
                visited.add(canonical)
                canonical = self.config[canonical]["alias"]
            sources.append({
                "id": log,
                "name": config.get("name") or log,
                "canonical_id": canonical if canonical in self.config and canonical not in visited else None,
            })
        return sources

    async def get_admin_logs(self, maxlines=100):
        return await run_in_executor(self, self._get_admin_logs, maxlines)

    def _get_admin_logs(self, maxlines):
        # Force main logs to be first in a specific order
        logs = OrderedDict()
        for log in ["main_log", "error_log", "diag_log", "access_log"]:
            logs[log] = {}
            logs[log]["name"] = self.config[log]["name"]
            logs[log]["lines"] = self.read_logfile(log)
            while len(logs[log]["lines"]) > maxlines:
                logs[log]["lines"].pop(0)

        for log in self.config:
            if log not in logs:
                logs[log] = {}
                logs[log]["name"] = self.config[log]["name"]
                logs[log]["lines"] = self.read_logfile(log)
                while len(logs[log]["lines"]) > maxlines:
                    logs[log]["lines"].pop(0)

        return logs

    def read_logfile(self, log):
        if self.is_alias(log):
            return []
        if self.config[log]["filename"] == "STDOUT" or self.config[log]["filename"] == "STDERR":
            return []
        else:
            with open(self.config[log]["filename"]) as f:
                lines = f.read().splitlines()
            return lines

    def is_alias(self, log):
        if "alias" in self.config[log]:
            return True
        return False

    async def add_log_callback(
        self,
        namespace: str,
        name: str,
        callback: Callable,
        level: str | int,
        pin: bool | None = None,
        pin_thread: int | None = None,
        log: str | None = None,
        objectid: str | None = None,
        **kwargs
    ) -> list[str]:
        """Adds a callback for log which is called internally by apps.

        Args:
            namespace  (str): Namespace of the log event.
            name (str): Name of the app.
            callback (Callable): Callback function.
            level (str | int): Log level
            log (str, optional): Log type to listen to. If omitted, listen to all logs.
            **kwargs: List of values to filter on, and additional arguments to pass to the callback.

        Returns:
            A list of callback handles, one for each logging level at or above the given level.

        """
        objectid = self.AD.app_management.capture_app_generation(name, objectid)
        pin_app, pin_thread =self.AD.threading.determine_thread(name, pin, pin_thread)

        #
        # Add the callback
        #
        async with self.AD.callbacks.callbacks_lock:
            objectid = self.AD.app_management.capture_app_generation(name, objectid)
            if name not in self.AD.callbacks.callbacks:
                self.AD.callbacks.callbacks[name] = {}

            # Add a separate callback for each log level
            handles = []
            for thislevel in self.log_levels:
                if self.log_levels[thislevel] >= self.log_levels[level]:
                    handle = uuid.uuid4().hex
                    cb_kwargs = ad_deepcopy(kwargs)
                    if log is not None:
                        cb_kwargs["log"] = log
                    cb_kwargs["level"] = thislevel
                    self.AD.callbacks.callbacks[name][handle] = {
                        "name": name,
                        "id": objectid,
                        "type": "log",
                        "function": callback,
                        "namespace": namespace,
                        "pin_app": pin_app,
                        "pin_thread": pin_thread,
                        "kwargs": cb_kwargs,
                    }

                    handles.append(handle)

                    #
                    # If we have a timeout parameter, add a scheduler entry to delete the callback later
                    #
                    if "timeout" in cb_kwargs:
                        exec_time = await self.AD.sched.get_now() + datetime.timedelta(seconds=int(kwargs["timeout"]))

                        cb_kwargs["__timeout"] = await self.AD.sched.insert_schedule(
                            name=name,
                            aware_dt=exec_time,
                            callback=None,
                            repeat=False,
                            type_=None,
                            objectid=objectid,
                            __log_handle=handle,
                        )

                    await self.AD.state.add_entity(
                        "admin",
                        f"log_callback.{handle}",
                        "active",
                        {
                            "app": name,
                            "function": callback.__name__,
                            "pinned": pin_app,
                            "pinned_thread": pin_thread,
                            "fired": 0,
                            "executed": 0,
                            "kwargs": callback_kwargs_metadata(cb_kwargs),
                        },
                    )

        return handles

    async def process_log_callbacks(self, namespace, log_data):
        """Process Log callbacks"""

        data = log_data["data"]

        # Process log callbacks

        removes = []
        async with self.AD.callbacks.callbacks_lock:
            for name in self.AD.callbacks.callbacks.keys():
                for uuid_ in self.AD.callbacks.callbacks[name]:
                    callback = self.AD.callbacks.callbacks[name][uuid_]
                    if callback["type"] == "log" and (callback["namespace"] == namespace or callback["namespace"] == "global" or namespace == "global"):
                        # Check any filters
                        _run = True
                        if "log" in callback["kwargs"] and callback["kwargs"]["log"] != data["log_type"]:
                            _run = False

                        if "level" in callback["kwargs"] and callback["kwargs"]["level"] != data["level"]:
                            _run = False

                        if _run:
                            if name in self.AD.app_management.objects:
                                executed = await self.AD.threading.dispatch_worker(
                                    name,
                                    {
                                        "id": uuid_,
                                        "name": name,
                                        "objectid": callback["id"],
                                        "type": "log",
                                        "function": callback["function"],
                                        "data": data,
                                        "pin_app": callback["pin_app"],
                                        "pin_thread": callback["pin_thread"],
                                        "kwargs": callback["kwargs"],
                                    },
                                )

                                # Remove the callback if appropriate
                                if executed is True:
                                    remove = callback["kwargs"].get("oneshot", False)
                                    if remove is True:
                                        removes.append({"name": callback["name"], "uuid": uuid_})

        for remove in removes:
            await self.cancel_log_callback(remove["name"], remove["uuid"])

    async def cancel_log_callback(self, name: str, handles: Union[str, List[str]]):
        """Cancels log callback(s).

        Args:
            name (str): Name of the app or module.
            handles (Union[str, List[str]]): Callback handle or list of them
        """

        executed = False

        if not isinstance(handles, list):
            handles = [handles]

        async with self.AD.callbacks.callbacks_lock:
            for handle in handles:
                if name in self.AD.callbacks.callbacks and handle in self.AD.callbacks.callbacks[name]:
                    del self.AD.callbacks.callbacks[name][handle]
                    await self.AD.state.remove_entity("admin", "log_callback.{}".format(handle))
                    executed = True
                if name in self.AD.callbacks.callbacks and self.AD.callbacks.callbacks[name] == {}:
                    del self.AD.callbacks.callbacks[name]

        if not executed:
            self.logger.warning("Invalid callback handles '{}' in cancel_log_callback() from app {}".format(handles, name))

        return executed

    @staticmethod
    def sanitize_log_kwargs(app, kwargs):
        kwargs_copy = kwargs.copy()
        return _sanitize_kwargs(kwargs_copy, ["__silent", "level"])
