"""
Custom exceptions used by AppDaemon and helper functions to format them in the logs.
"""

import asyncio
import functools
import inspect
import linecache
import logging
import sys
import traceback
from abc import ABC
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from logging import Logger
from pathlib import Path
from typing import TYPE_CHECKING, Any, Type

from aiohttp.client_exceptions import ClientConnectorError, ConnectionTimeoutError
from pydantic import ValidationError
from pytz import UnknownTimeZoneError

if TYPE_CHECKING:
    from .appdaemon import AppDaemon


# This has to go here to prevent circular imports because the utils module already imports this one
def get_callback_sig(funcref) -> str:
    if isinstance(funcref, functools.partial):
        funcref = funcref.func
    sig = inspect.signature(funcref)
    return f"{funcref.__qualname__}{sig}"


@dataclass
class AppDaemonException(Exception, ABC):
    """Abstract base class for all AppDaemon exceptions to inherit from"""

    def __post_init__(self):
        if msg := getattr(self, "msg", None):
            super(Exception, self).__init__(msg)


def exception_handler(appdaemon: "AppDaemon", loop: asyncio.AbstractEventLoop, context: dict[str, Any]):
    """Handler to attach to the main event loop as a backstop for any async exception"""
    match context:
        case {"exception": Exception() as exc, "future": asyncio.Task() as task}:
            user_exception_block(
                logging.getLogger("Error"),
                exception=exc,
                app_dir=appdaemon.app_dir,
                header=f"Unhandled exception in {task.get_name()}",
            )
        case _:
            logging.getLogger("Error").error(f"Unhandled exception in event loop: {context}")


def user_exception_block(logger: Logger, exception: Exception, app_dir: Path | None = None, header: str | None = None):
    """Generate a user-friendly block of text for an exception.

    Gets the whole chain of exception causes to decide what to do.
    """
    width = 75
    spacing = 4
    inset = 5
    if header is not None:
        header = f"{'=' * inset}  {header}  {'=' * (width - spacing - inset - len(header))}"
    else:
        header = "=" * width
    logger.error(header)

    chain = get_exception_cause_chain(exception)

    for i, exc in enumerate(chain):
        indent = " " * i * 2

        match exc:
            case AssertionError():
                logger.error(f"{indent}{exc.__class__.__name__}: {exc}")
                continue
            case UnknownTimeZoneError() if exc == chain[0]:
                logger.error(f"{indent}{exc.__class__.__name__}: {exc}")
                logger.error(f"{indent}  The specified time zone is not recognized. Check your 'time_zone' setting.")
            case ValidationError() if i > 0 and isinstance(chain[i - 1], BadAppConfig):
                continue  # BadAppConfig has already listed these errors
            case ValidationError():
                validation_block(chain[0], exc, logger, indent)
            case AppDaemonException():
                assert app_dir is not None, "app_dir is required to format exception block"
                if isinstance(exc, AppCallbackFail):
                    logger.debug("Callback arguments: args=%s kwargs=%s", exc.funcref.args, exc.funcref.keywords)
                for i, line in enumerate(str(exc).splitlines()):
                    if i == 0:
                        logger.error(f"{indent}{exc.__class__.__name__}: {line}")
                    else:
                        logger.error(f"{indent}  {line}")

                if user_line := get_user_line(exc, app_dir):
                    for line, filename, func_name in list(user_line)[::-1]:
                        logger.error(f"{indent}{filename} line {line} in {func_name}")
            case ClientConnectorError() | ConnectionTimeoutError():
                logger.error(f"{indent}{exc.__class__.__name__}: {exc}")
                break
            case OSError() if str(exc).endswith("address already in use"):
                logger.error(f"{indent}{exc.__class__.__name__}: {exc}")
            case NameError() | ImportError():
                assert app_dir is not None, "app_dir is required to format exception block"
                logger.error(f"{indent}{exc.__class__.__name__}: {exc}")
                if tb := traceback.extract_tb(exc.__traceback__):
                    frame = tb[-1]
                    file_path = Path(frame.filename)
                    # Only show file details if it's in the user's app directory
                    if file_path.is_relative_to(app_dir.parent):
                        file = file_path.relative_to(app_dir.parent)
                        logger.error(f"{indent}  line {frame.lineno} in {file.name}")
                        if source := linecache.getline(frame.filename, frame.lineno or 0).rstrip():
                            logger.error(f"{indent}  {source}")
                            if frame.colno is not None and frame.end_lineno == frame.lineno:
                                # Column numbers are UTF-8 byte offsets in the loaded code. If the file has changed
                                # since, they can be past the end of the line or inside a character.
                                start, end = (len(source.encode()[:col].decode(errors="replace")) for col in (frame.colno, frame.end_colno))
                                if end > start:
                                    logger.error(f"{indent}  {' ' * start}{'^' * (end - start)}")
            case SyntaxError():
                logger.error(f"{indent}{exc.__class__.__name__}: {exc}")
                # Some errors, like a null byte in the file, have no source line
                if exc.text and exc.offset:
                    logger.error(f"{indent}  {exc.text.rstrip()}")

                    if exc.end_offset in (None, 0, -1):
                        error_len = len(exc.text) - exc.offset
                    else:
                        error_len = exc.end_offset - exc.offset
                    logger.error(f"{indent}  {' ' * (exc.offset - 1)}{'^' * error_len}")
            case _:
                logger.error(f"{indent}{exc.__class__.__name__}: {exc}")
                if tb := traceback.extract_tb(exc.__traceback__):
                    # filtered = (fs for fs in tb if 'appdaemon' in fs.filename)
                    # filtered = tb
                    # ss = traceback.StackSummary.from_list(filtered)
                    lines = (line for fl in tb.format() for line in fl.splitlines())
                    for line in lines:
                        logger.error(f"{indent}{line}")

    logger.error("=" * width)


def describe_validation_error(error: Mapping[str, Any]) -> str:
    """Say where a validation error is and what's wrong, without the value because it can be a secret."""
    # Messages with these in their context can contain the value
    generic = error.get("ctx", {}).keys() & {"error", "tag", "discriminator"}
    msg = "Invalid value" if generic else error["msg"]
    loc = ".".join(map(str, error["loc"]))
    return f"{loc}: {msg}" if loc else msg


def describe_validation_errors(exc: ValidationError, separator: str = ", ") -> str:
    return separator.join(map(describe_validation_error, exc.errors()))


def validation_block(root: BaseException, exc: ValidationError, logger: Logger, indent: str = "    ") -> None:
    """Generate a user-friendly block of text for a ValidationError."""
    for error in exc.errors():
        match error:
            case {"msg": str(msg), "type": str(type_), "loc": loc}:
                match root:
                    case BadAppConfigFile():
                        match loc:
                            case (app_name, *_, "module" | "class" as field) if type_ == "missing":
                                logger.error(f"{indent}App config error in '{app_name}', missing field '{field}'")
                            case (app_name, str(branch), _, *field) if branch.startswith("tagged-union"):
                                reason = describe_validation_error({**error, "loc": field})
                                logger.error(f"{indent}App config error in '{app_name}', {reason}")
                        # The other errors come from trying the config as a sequence or global_modules, which would
                        # only confuse the user, so we skip them.
                    case _:
                        # This is an error with appdaemon config, not app config
                        field_name = '.'.join(map(str, loc))
                        input_ = error.get("input")
                        match type_:
                            case "missing":
                                logger.error(f"{indent}Missing required field: {field_name}")
                            case "extra_forbidden":
                                logger.error(f"{indent}Unknown field: {field_name}")
                            case "float_parsing" | "int_parsing":
                                logger.error(f"{indent}Invalid value for {field_name}: {input_}")
                            case "value_error":
                                logger.error(f"{indent}{msg}")
                            case "url_parsing" | "url_scheme":
                                # Leave out the URL because it can contain a password
                                logger.error(f"{indent}Invalid URL for {field_name}: {msg}")
                            case _:
                                logger.error(f"{indent}'{type_}' error from {loc}")
            case _:
                logger.error(f"{indent}{error}")


def unexpected_block(logger: Logger, exception: Exception):
    logger.error("=" * 75)
    logger.error(f"Unexpected error: {exception}")
    formatted = traceback.format_exc()
    for line in formatted.splitlines():
        logger.error(line)
    logger.error("=" * 75)


def get_cause_lines(chain: Iterable[Exception]) -> dict[Exception, list[traceback.FrameSummary]]:
    tracebacks = (traceback.extract_tb(exc.__traceback__) for exc in chain)
    return {exc.__class__.__name__: tb for exc, tb in zip(chain, tracebacks)}


def get_user_line(exception: Exception, base: Path):
    """Function to get the line number and filename of the user code that caused an exception"""
    if tb := traceback.extract_tb(exception.__traceback__):
        for filename, line, func, _ in tb:
            path = Path(filename)
            if path.is_relative_to(base):
                yield line, path.relative_to(base.parent), func


def get_exception_cause_chain(exception: Exception, current_chain: list[Exception] | None = None):
    current_chain = current_chain or list()
    current_chain.append(exception)
    if cause := exception.__cause__:
        return get_exception_cause_chain(cause, current_chain)
    else:
        return current_chain


def wrap_async(logger: Logger, app_dir: Path, header: str | None = None):
    def decorator(func):
        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except AppDaemonException as e:
                user_exception_block(logger, e, app_dir, header)
            except Exception as e:
                unexpected_block(logger, e)

        return wrapper

    return decorator


def wrap_sync(logger: Logger, app_dir: Path, header: str | None = None):
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except AppDaemonException as e:
                user_exception_block(logger, e, app_dir, header)
            except Exception as e:
                unexpected_block(logger, e)

        return wrapper

    return decorator


@contextmanager
def exception_context(logger: Logger, app_dir: Path, header: str | None = None):
    """Context manager to handle exceptions in a block of code"""
    try:
        yield
    except AppDaemonException as e:
        user_exception_block(logger, e, app_dir, header)
    except Exception as e:
        unexpected_block(logger, e)


# Used in the adstream module
@dataclass
class RequestHandlerException(AppDaemonException):
    msg: str

    def __str__(self):
        return f"Error handling HTTP request: {self.msg}"


@dataclass
class PersistentNamespaceFailed(AppDaemonException):
    namespace: str
    path: Path

    def __str__(self):
        return f"Failed to create persistent namespace '{self.namespace}' at '{self.path}'"


@dataclass
class NamespaceException(AppDaemonException):
    namespace: str

    def __str__(self):
        return f"Unknown namespace '{self.namespace}'"


@dataclass
class DomainException(AppDaemonException):
    namespace: str
    domain: str

    def __str__(self):
        return f"domain '{self.domain}' does not exist in namespace '{self.namespace}'"


@dataclass
class ServiceException(AppDaemonException):
    namespace: str
    domain: str
    service: str
    domain_services: list[str]

    def __str__(self):
        return f"domain '{self.domain}' exists in namespace '{self.namespace}', but does not contain service '{self.service}'. Services that exist in {self.domain}: {', '.join(self.domain_services)}"


@dataclass
class DomainNotSpecified(AppDaemonException):
    namespace: str
    service: str

    def __str__(self):
        return f"domain not specified for service '{self.service}'"


@dataclass
class AppCallbackFail(AppDaemonException):
    """Base class for exceptions caused by callbacks made in user apps."""

    app_name: str
    funcref: functools.partial

    def __str__(self, base: str | None = None):
        return base or f"Callback failed for app '{self.app_name}'"


@dataclass
class StateCallbackFail(AppCallbackFail):
    entity: str

    def __str__(self):
        res = super().__str__(f"State callback failed for '{self.entity}' from '{self.app_name}'")

        # Type errors are a special case where we can give some more advice about how the callback should be written
        if isinstance(self.__cause__, TypeError):
            res += f"\n{self.__cause__}"
            res += "\nState callbacks should have the following signature:"
            res += "\n  state_callback(self, entity, attribute, old, new, **kwargs)"
            res += "\nSee https://appdaemon.readthedocs.io/en/latest/APPGUIDE.html#state-callbacks for more information"

        return res


@dataclass
class SchedulerCallbackFail(AppCallbackFail):
    def __str__(self):
        res = super().__str__(f"Scheduled callback failed for app '{self.app_name}'")

        if isinstance(self.__cause__, TypeError):
            res += f"\nCallback has signature: {get_callback_sig(self.funcref)}"
            res += f"\n{self.__cause__}\n"
        return res


@dataclass
class EventCallbackFail(AppCallbackFail):
    event: str | None = None

    def __str__(self):
        if self.event is None:
            res = super().__str__(f"Event callback failed for app '{self.app_name}'")
        else:
            res = super().__str__(f"Event callback failed for '{self.event}' from '{self.app_name}'")

        if isinstance(self.__cause__, TypeError):
            res += f"\n{self.__cause__}"
            res += "\nEvent callbacks should have the following signature:"
            res += "\n  my_callback(self, event_name, data, **kwargs):"
            res += "\nSee https://appdaemon.readthedocs.io/en/latest/APPGUIDE.html#event-callbacks for more information"
        return res


@dataclass
class CallbackException(AppDaemonException):
    callback: str
    app_name: str

    def __str__(self):
        return f"error in method '{self.callback}' for app '{self.app_name}'"


@dataclass
class BadAppConfig(AppDaemonException):
    app_name: Path
    cfg: Any
    reason: str | None = None

    def __str__(self):
        # The config can contain secrets, so only say where the problem is
        res = f"The config for '{self.app_name}' is not valid"
        if self.reason:
            res += f": {self.reason}"
        if isinstance(self.__cause__, ValidationError):
            res += "\n" + describe_validation_errors(self.__cause__, "\n")
        return res


@dataclass
class BadAppConfigFile(AppDaemonException):
    path: Path


@dataclass
class AppConfigWriteFail(AppDaemonException):
    app_name: str
    path: Path

    def __str__(self):
        return f"Failed to write app '{self.app_name}' config to '{self.path}'"


@dataclass
class TimeOutException(AppDaemonException):
    msg: str


class StartupAbortedException(AppDaemonException):
    pass


@dataclass
class HTTPHostError(AppDaemonException):
    port: int

    def __str__(self):
        res = "Invalid host specified in URL for HTTP component\n"
        res += "As of AppDaemon 4.5 the host name specified in the URL must resolve to a known host\n"
        res += "You can restore previous behavior by using `0.0.0.0` as the host portion of the URL\n"
        res += f"For instance: `http://0.0.0.0:{self.port}`\n"
        return res


@dataclass
class HTTPFailure(AppDaemonException):
    url: str

    def __str__(self):
        return f"Failed to start HTTP service at '{self.url}'"


@dataclass
class AppStartFailure(AppDaemonException):
    app_name: str

    def __str__(self):
        return f"App '{self.app_name}' failed to start"


@dataclass
class MissingAppClass(AppDaemonException):
    app_name: str
    module: str
    file: Path
    class_name: str

    def __str__(self):
        res = f"{self.module} does not have a class named '{self.class_name}'\n"
        res += f"Module path: {self.file}"
        return res


@dataclass
class PinOutofRange(AppDaemonException):
    pin_thread: int
    total_threads: int

    def __str__(self):
        if self.total_threads == 0:
            max_thread_id = self.total_threads - 1
            return f"Pin thread {self.pin_thread} out of range. Must be between 0 and {max_thread_id}"
        else:
            return f"No pin threads are allowed in this configuration: {self.pin_thread}"


@dataclass
class NegativePinThread(AppDaemonException):
    pin_thread: int

    def __str__(self):
        return f"Pin threads can't be negative: {self.pin_thread}"


@dataclass
class InvalidThreadConfiguration(AppDaemonException):
    total_threads: int | None
    pin_apps: bool
    pin_threads: int | None

    def __str__(self):
        res = "Invalid thread configuration:\n"
        res += f"  total_threads: {self.total_threads}\n"
        res += f"  pin_apps:      {self.pin_apps}\n"
        res += f"  pin_threads:   {self.pin_threads}\n"
        return res


@dataclass
class BadClassSignature(AppDaemonException):
    class_name: str

    def __str__(self):
        return f"Class '{self.class_name}' takes the wrong number of arguments. Check the inheritance"


@dataclass
class DependencyManagerError(AppDaemonException):
    msg: str

    def __str__(self) -> str:
        return self.msg


@dataclass
class AppDependencyError(AppDaemonException):
    app_name: str
    rel_path: Path
    dep_name: str
    dependencies: set[str]

    def __str__(self, base: str = ""):
        res = base
        res += f"\nall dependencies: {self.dependencies}"
        res += f"\n{self.rel_path}"
        return res


@dataclass
class DependencyMissing(AppDependencyError):
    def __str__(self):
        return super().__str__(f"'{self.app_name}' depends on '{self.dep_name}', but it's wasn't found")


@dataclass
class DependencyNotRunning(AppDependencyError):
    def __str__(self):
        return super().__str__(f"'{self.app_name}' depends on '{self.dep_name}', but it's not running")


@dataclass
class GlobalNotLoaded(AppDependencyError):
    def __str__(self):
        return super().__str__(f"'{self.app_name}' depends on '{self.dep_name}', but it's not loaded")


@dataclass
class FailedImport(AppDaemonException):
    module_name: str
    app_dir: Path

    def __str__(self):
        res = f"Failed to import '{self.module_name}'\n"
        if isinstance(self.__cause__, ModuleNotFoundError):
            res += "Import paths:\n"
            paths = set(p for p in sys.path if Path(p).is_relative_to(self.app_dir))
            res += "\n".join(f"  {p}" for p in sorted(paths))
        return res


@dataclass
class AppInstantiationError(AppDaemonException):
    app_name: str
    # class_name: str

    def __str__(self):
        return f"Failed to create object for '{self.app_name}'"


@dataclass
class NoInitializeMethod(AppDaemonException):
    class_ref: Type
    module_path: Path

    def __str__(self):
        res = f"{self.class_ref} does not have an initialize method\n"
        res += f"{self.module_path}"
        return res


@dataclass
class BadInitializeMethod(AppDaemonException):
    class_ref: Type
    module_path: Path
    signature: inspect.Signature

    def __str__(self):
        res = f"{self.class_ref} has a bad initialize method\n"
        res += f"{self.class_ref.__name__}.initialize{self.signature}\n"
        res += f"{self.module_path}"
        return res


@dataclass
class InitializationFail(AppDaemonException):
    app_name: str

    def __str__(self):
        res = f"initialize() method failed for app '{self.app_name}'"
        if isinstance(self.__cause__, TypeError):
            res += f"\n{self.__cause__}"
            res += "\ninitialize() should be structured like this:"
            res += "\n  def initialize(self):"
            # res += '\n      ...'
        return res


class BadUserServiceCall(AppDaemonException):
    pass


@dataclass
class ConfigReadFailure(AppDaemonException):
    file: Path


@dataclass
class SequenceExecutionFail(AppDaemonException):
    bad_seq: Any | None = None

    def __str__(self):
        res = "Failed to execute sequence:"
        if isinstance(self.bad_seq, str):
            res += f" {self.bad_seq}"
        return res


class BadSchedulerCallback(AppDaemonException):
    pass


@dataclass
class OffsetExceedsIntervalError(AppDaemonException):
    """Raised when a scheduler offset (including random range) exceeds the event interval."""

    offset: timedelta
    interval: timedelta
    event_type: str
    random_start: timedelta | None = None
    random_end: timedelta | None = None

    def __str__(self):
        parts = [f"offset={self.offset}"]
        if self.random_start is not None or self.random_end is not None:
            parts.append(f"random_start={self.random_start}")
            parts.append(f"random_end={self.random_end}")
        return (
            f"Offset exceeds event interval for {self.event_type} schedule: "
            f"{', '.join(parts)}, but interval is {self.interval}"
        )


@dataclass
class BadSequenceStepDefinition(AppDaemonException):
    step: Any

    def __str__(self):
        # The arguments can contain secrets, so only include the names
        names = ", ".join(f"'{key}'" for key in self.step) if isinstance(self.step, dict) else ""
        res = "Bad sequence step definition"
        if names:
            res += f" for {names}"
        return f"{res}: expected a service name with a dictionary of arguments"


@dataclass
class SequenceStepExecutionFail(AppDaemonException):
    n: int
    step: Any

    def __str__(self):
        # The arguments can contain secrets, so only include the service
        res = f"Failed to execute sequence step {self.n}"
        if service := getattr(self.step, "service", None):
            res += f": {self.step.domain}/{service}"
        return res


@dataclass
class NoADConfig(AppDaemonException):
    msg: str

    def __str__(self):
        return self.msg


@dataclass
class PluginMissingError(AppDaemonException):
    plugin_type: str
    plugin_name: str

    def __str__(self):
        return f"Failed to find plugin '{self.plugin_name}' of type '{self.plugin_type}'"


@dataclass
class PluginLoadError(AppDaemonException):
    plugin_type: str
    plugin_name: str

    def __str__(self):
        return f"Failed to load plugin '{self.plugin_name}' of type '{self.plugin_type}'"


@dataclass
class PluginTypeError(AppDaemonException):
    plugin_type: str
    plugin_name: str

    def __str__(self):
        return f"Plugin '{self.plugin_name}' of type '{self.plugin_type}' does not extend PluginBase, which is required."


@dataclass
class PluginCreateError(AppDaemonException):
    plugin_type: str
    plugin_name: str

    def __str__(self):
        return f"Failed to create plugin '{self.plugin_name}' of type '{self.plugin_type}'"


@dataclass
class PluginNamespaceError(AppDaemonException):
    plugin_name: str
    namespace: str
    existing_plugin: str

    def __str__(self):
        if self.namespace == "default":
            return f"'{self.existing_plugin}' already uses the default namespace, so '{self.plugin_name}' needs to specify a different one."
        else:
            return f"Namespace '{self.namespace}' is already used by plugin '{self.existing_plugin}'"
