#!/usr/bin/python3

"""AppDaemon main() module.

AppDaemon module that contains main() along with argument parsing, instantiation of the AppDaemon and HTTP Objects,
also creates the loop and kicks everything off

"""

import argparse
import asyncio
import functools
import json
import logging
import logging.config
import os
import signal
import sys
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from logging import Logger
from pathlib import Path
from time import perf_counter

from . import exceptions as ade
from .app_management import UpdateMode
from .appdaemon import AppDaemon
from .dependency_manager import DependencyManager
from .exceptions import NoADConfig
from .http import HTTP
from .logging import Logging, configure_utf8_streams
from .models.config.yaml import MainConfig
from .utils.file import read_config_file
from .utils.file.discovery import MAIN_CONFIG_FILES
from .utils.file.snapshot import capture_sources, sources_changed
from .utils.file.yaml import YamlSecretContext, yaml_secret_context
from .utils.misc import deprecation_warnings
from .utils.str import format_timedelta
from .version import __version__, __version_comments__

logger = logging.getLogger(__name__)
err_logger = logging.getLogger("bare")

DEFAULT_CONFIG_PATHS = (Path("~/.homeassistant").expanduser(), Path("/etc/appdaemon"), Path("/conf"))

try:
    import pid
except ImportError:
    pid = None

try:
    import uvloop
except ImportError:
    uvloop = None


# This dict sets up the default logging before the config has even been read.
PRE_LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "bare": {
            "format": "{levelname}: {message}",
            "style": "{",
        },
        "full": {
            "format": "{asctime}.{msecs:03.0f} {levelname} AppDaemon: {message}",
            "style": "{",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "stdout": {
            "class": "logging.StreamHandler",
            "formatter": "full",
            "stream": "ext://sys.stdout",
        },
        "stderr": {
            "class": "logging.StreamHandler",
            "formatter": "bare",
            "stream": "ext://sys.stderr",
        },
    },
    "root": {
        "level": "INFO",
        "handlers": ["stdout"],
    },
    "loggers": {"bare": {"handlers": ["stderr"], "propagate": False}},
}


def parse_arguments() -> argparse.Namespace:
    """Parse command line arguments.

    Returns:
        Parsed command line arguments.
    """
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "-c",
        "--config",
        help="full path to config directory",
        type=str,
    )
    parser.add_argument("-p", "--pidfile", help="full path to PID File", default=None)
    parser.add_argument(
        "-t",
        "--timewarp",
        help="speed that the scheduler will work at for time travel",
        type=float,
    )
    parser.add_argument(
        "-s",
        "--starttime",
        help="start time for scheduler <YYYY-MM-DD HH:MM:SS|YYYY-MM-DD#HH:MM:SS>",
        type=str,
    )
    parser.add_argument(
        "-e",
        "--endtime",
        help="end time for scheduler <YYYY-MM-DD HH:MM:SS|YYYY-MM-DD#HH:MM:SS>",
        type=str,
    )
    parser.add_argument(
        "-C",
        "--configfile",
        help="name for config file",
        type=str,
    )
    parser.add_argument(
        "-D",
        "--debug",
        help="global debug level",
        # default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    )
    parser.add_argument("-m", "--moduledebug", nargs=2, action="append")
    parser.add_argument("-v", "--version", action="version", version="%(prog)s " + __version__)
    parser.add_argument("--profiledash", help=argparse.SUPPRESS, action="store_true")
    parser.add_argument("--write_toml", help="use TOML for creating new app configuration files", action="store_true")
    # TODO Implement --write_toml
    parser.add_argument("--toml", help="Deprecated", action="store_true")

    return parser.parse_args()


def resolve_config_file(args: argparse.Namespace) -> tuple[Path, Path]:
    """Resolve configuration file and directory paths.

    Args:
        args: Parsed command line arguments

    Returns:
        Tuple of (config_file, config_dir) paths

    Raises:
        NoADConfig: If no valid configuration file is found
    """
    if args.configfile is not None:
        config_file = Path(args.configfile).resolve()
        if args.config is not None:
            config_dir = Path(args.config).resolve()
        else:
            config_dir = config_file.parent
    else:
        if args.config is not None:
            config_dir = Path(args.config).resolve()
            for file in MAIN_CONFIG_FILES:
                if (config_file := (config_dir / file)).exists():
                    break
            else:
                raise NoADConfig(f"{config_file} not found")
        else:
            for config_dir in DEFAULT_CONFIG_PATHS:
                for file in MAIN_CONFIG_FILES:
                    if (config_file := (config_dir / file)).exists():
                        break
                else:
                    continue
                break
            else:
                raise NoADConfig(f"No valid configuration file found in default locations: {[str(d) for d in DEFAULT_CONFIG_PATHS]}")

    if not config_file.exists():
        raise NoADConfig(f"{config_file} does not exist")
    if not os.access(config_file, os.R_OK):
        raise NoADConfig(f"{config_file} is not readable")

    if args.configfile is None and config_file.name == "appdaemon.yaml":
        shadowed = config_file.with_suffix(".toml")
        if shadowed.is_file():
            err_logger.warning(
                "Using %s; shadowing competing configuration file %s",
                config_file,
                shadowed,
            )

    return config_file, config_dir


def parse_config(args: argparse.Namespace, *, fatal: bool = True) -> MainConfig:
    """Parse configuration file and return MainConfig model.

    Args:
        args: Parsed command line arguments
        stop_function: Function to call for stopping the application

    Returns:
        Tuple of MainConfig model instance and parsed arguments

    Raises:
        SystemExit: If configuration cannot be loaded or parsed
    """

    try:
        config_file, config_dir = resolve_config_file(args)
    except NoADConfig as e:
        if not fatal:
            raise
        err_logger.error(f"Error accessing configuration: {e}")
        sys.exit(1)

    context = YamlSecretContext(config_file)
    from .utils.file.snapshot import capture_sources
    with capture_sources() as sources, yaml_secret_context(context):
        config = read_config_file(config_file)
    assert isinstance(config, dict), "Configuration file must be a dictionary"

    # Only process sections that actually have None values
    for key, value in config.items():
        if value is None:
            config[key] = {}

    ad_kwargs = config["appdaemon"]
    assert isinstance(ad_kwargs, dict), "AppDaemon configuration must be a dictionary"

    # Batch assign required parameters
    ad_kwargs.update(
        {
            "config_dir": config_dir,
            "config_file": config_file,
            "write_toml": args.write_toml,
        }
    )

    # Conditionally assign time-related parameters
    for attr in ("timewarp", "starttime", "endtime"):
        if value := getattr(args, attr):
            ad_kwargs[attr] = value

    # Set log level with fallback
    ad_kwargs["loglevel"] = args.debug or ad_kwargs.get("loglevel", "INFO")

    # Handle module debug efficiently
    module_debug_cli = {arg[0]: arg[1] for arg in args.moduledebug} if args.moduledebug else {}

    if isinstance(ad_kwargs.get("module_debug"), dict):
        ad_kwargs["module_debug"] |= module_debug_cli
    else:
        ad_kwargs["module_debug"] = module_debug_cli

    if isinstance((hadashboard := config.get("hadashboard")), dict):
        hadashboard["config_dir"] = config_dir
        hadashboard["config_file"] = config_file
        hadashboard["dashboard"] = True
        hadashboard["profile_dashboard"] = args.profiledash

    model = MainConfig.model_validate(config)
    model.appdaemon._yaml_secret_context = context
    model._source_snapshot = dict(sources)
    model._startup_normalized = True

    if ad_kwargs["loglevel"] == "DEBUG":
        # need to dump as python types or serializing the timezone object will fail
        model_json = model.model_dump(mode="python", by_alias=True)
        logger.debug(json.dumps(model_json, indent=4, default=str, sort_keys=True))

    return model


class ADMain:
    """Main application class for AppDaemon, which contains the parsed CLI arguments, top-level config model, and the async event loop.

    When this class is instantiated, it creates a :py:class:`~appdaemon.dependency_manager.DependencyManager` from the app directory. This causes
    """

    AD: AppDaemon
    loop: asyncio.AbstractEventLoop

    logging: Logging
    logger: Logger
    error: Logger
    diag: Logger
    AD: AppDaemon
    _cleanup_stack: ExitStack

    model: MainConfig
    """Pydantic model of the top-level object for the appdaemon.yaml file."""
    args: argparse.Namespace

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.http_object = None
        self._cleanup_stack = ExitStack()

        try:
            with capture_sources() as sources:
                self.model = parse_config(self.args)
            if sources_changed(sources):
                raise ValueError("Configuration sources changed during startup preparation")
            self._configuration_sources = sources
            self.setup_logging()
            self._cleanup_stack.enter_context(self.startup_text())
            deprecation_warnings(self.model.appdaemon, self.logger)

            # Create the dependency manager here so that all the initial file reading happens in here
            with yaml_secret_context(self.model.appdaemon._yaml_secret_context):
                self.dep_manager = DependencyManager.from_app_directory(
                    self.model.appdaemon.app_dir,
                    exclude=self.model.appdaemon.exclude_dirs,
                )

        except Exception as e:
            # err_logger.exception(e)
            ade.user_exception_block(logger, e, None, header="Failed to configure AppDaemon")
            sys.exit(1)
            # raise ade.StartupAbortedException() from e

    def __enter__(self):
        try:
            self._cleanup_stack.enter_context(
                ade.exception_context(
                    self.logger,
                    self.model.appdaemon.app_dir,
                    header="ADMain",
                )
            )

            if self.args.pidfile is not None and pid is not None:
                pidfile_path = Path(self.args.pidfile).resolve()
                self.logger.info("Using pidfile: %s", pidfile_path)
                pid_file = pid.PidFile(pidfile_path.name, pidfile_path.parent)
                self._cleanup_stack.enter_context(pid_file)

            self._cleanup_stack.enter_context(self.loop_context())
            self._cleanup_stack.enter_context(self.signal_handlers(self.loop))
            return self
        except Exception as e:
            ade.user_exception_block(self.logger, e, self.model.appdaemon.app_dir, header="ADMain __enter__")
            sys.exit(1)
            # raise ade.StartupAbortedException() from e

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._cleanup_stack.close()

    def add_cleanup(self, cleanup_func, *args, **kwargs):
        """Add a cleanup function to be called on exit."""
        self._cleanup_stack.callback(cleanup_func, *args, **kwargs)

    def handle_sig(self, signum: int):
        """Function to handle signals.

        Signals:
            SIGUSR1 will result in internal info being dumped to the DIAG log
            SIGUSR2 will reload apps with modified code/config (useful in production_mode)
            SIGHUP will force a reload of all apps
            SIGINT and SIGTEM both result in AD shutting down
        """
        if signum not in {signal.SIGINT, signal.SIGTERM} and (
            not hasattr(self, "AD") or self.AD is None or self.AD.stopping
        ):
            self.logger.warning("Ignoring application signal while no operational runtime is available")
            return
        match signum:
            case signal.SIGUSR1:
                self.AD.thread_async.call_async_no_wait(self.AD.sched.dump_schedule)
                self.AD.thread_async.call_async_no_wait(self.AD.callbacks.dump_callbacks)
                self.AD.thread_async.call_async_no_wait(self.AD.threading.dump_threads)
                self.AD.thread_async.call_async_no_wait(self.AD.app_management.dump_objects)
                self.AD.thread_async.call_async_no_wait(self.AD.sched.dump_sun)
            case signal.SIGUSR2:
                self.AD.thread_async.call_async_no_wait(self.AD.app_management.check_app_updates, mode=UpdateMode.NORMAL)
            case signal.SIGHUP:
                self.AD.thread_async.call_async_no_wait(self.AD.app_management.check_app_updates, mode=UpdateMode.TERMINATE)
            case (signal.SIGINT | signal.SIGTERM) as sig:
                self.logger.info(f"Received signal: {signal.Signals(sig).name}")
                self.stop()

    @contextmanager
    def loop_context(self) -> Generator[asyncio.AbstractEventLoop]:
        """Context manager that creates a new async event loop and cleans it up afterwards.

        Includes the logic to install uvloop if it's enabled.
        """
        # uvloop needs to be installed outside of self.run_context
        if self.model.appdaemon.uvloop and uvloop is not None:
            uvloop.install()
            self.logger.info("Enabled uvloop")

        try:
            self.loop = asyncio.new_event_loop()
            self.logger.debug("Created new async event loop")
            yield self.loop
        finally:
            self.loop.close()
            del self.loop
            self.logger.debug("Closed async event loop")

    @contextmanager
    def signal_handlers(self, loop: asyncio.AbstractEventLoop):
        """Context manager for signal handler registration and cleanup."""
        registered_signals = []
        handled_signals = (
            getattr(signal, "SIGUSR1", None),
            getattr(signal, "SIGUSR2", None),
            getattr(signal, "SIGHUP", None),
            getattr(signal, "SIGINT", None),
            getattr(signal, "SIGTERM", None),
        )
        try:
            for sig in handled_signals:
                if sig is None:
                    continue
                callback = functools.partial(self.handle_sig, sig)
                try:
                    loop.add_signal_handler(sig.value, callback)
                    registered_signals.append(sig.value)
                except RuntimeError:
                    # This happens for some signals on some operating systems, no problem
                    continue
            yield
        finally:
            for sig_value in registered_signals:
                try:
                    loop.remove_signal_handler(sig_value)
                except (ValueError, RuntimeError):
                    # Signal handler might not be registered or already removed
                    pass

    def stop(self):
        """Stop AppDaemon and stop the event loop afterwards."""
        if hasattr(self, "supervisor"):
            self.supervisor.request_stop()
            return
        if getattr(self, "_stop_requested", False):
            self.logger.debug("Stop already requested, ignoring duplicate call")
            return
        self._stop_requested = True

        task = self.loop.create_task(self.AD.stop())

        def finished(done):
            if done.cancelled() or done.exception() is not None:
                self.logger.error("Runtime shutdown failed; operator-directed process recovery is required")
            elif done.result().safe:
                self.loop.stop()
            else:
                self.logger.error("Runtime shutdown is unsafe; the process loop remains available for diagnostics")

        task.add_done_callback(finished)

    def run(self) -> None:
        """Start AppDaemon up after initial argument parsing.

        This uses :py:meth:`~asyncio.loop.run_forever` on the event loop to run it indefinitely.
        """
        previous_exception_handler = self.loop.get_exception_handler()
        self.create_supervisor()
        startup_failure = []

        def startup_finished(task):
            if not task.cancelled() and (error := task.exception()) is not None:
                if not self.supervisor._termination.is_set():
                    startup_failure.append(error)
                self.stop()

        async def start_process():
            await self.supervisor.start()

        startup = self.loop.create_task(start_process(), name="process startup")
        startup.add_done_callback(startup_finished)
        self.logger.debug("Running async event loop forever")
        self._running_forever = True
        try:
            self.loop.run_forever()
        finally:
            self._running_forever = False
            from .runtime import RuntimeShutdownError
            try:
                result = self.loop.run_until_complete(self.supervisor.request_stop())
            finally:
                self.loop.set_exception_handler(previous_exception_handler)
                self.http_object = None
            if not result.safe:
                raise RuntimeShutdownError("The AppDaemon runtime did not retire safely; replacement is prohibited")
        failure = startup_failure[0] if startup_failure else self.supervisor.utility_failure
        if failure is not None:
            message = "Managed AppDaemon startup or utility loop failed" if self.model.auth.mode in {"managed", "managed_legacy"} else "AppDaemon startup failed"
            raise RuntimeError(message) from failure

    def create_supervisor(self, *, readiness_timeout: float = 300):
        from .supervisor import PreparedConfiguration, RuntimeSupervisor
        from .runtime_journal import RuntimeOperationJournal
        import sqlite3

        try:
            journal = RuntimeOperationJournal(self.model.appdaemon.config_dir)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
            self.logger.error("Durable runtime reload journal unavailable (%s); external runtime reload will not be advertised", type(error).__name__)
            journal = None

        def prepare():
            with capture_sources() as sources:
                model = parse_config(self.args, fatal=False)
            if sources_changed(sources):
                raise ValueError("Configuration sources changed during reload preparation")
            return PreparedConfiguration(model, sources)

        def stopped(task):
            if task.cancelled() or task.exception() is not None or not task.result().safe:
                self.logger.error("Process shutdown is unsafe; operator-directed recovery is required")
            else:
                if getattr(self, "_running_forever", False):
                    self.loop.call_soon(self.loop.stop)

        self.supervisor = RuntimeSupervisor(
            PreparedConfiguration(self.model.model_copy(deep=True), self._configuration_sources),
            prepare,
            self._initialize_runtime,
            lambda: getattr(self, "AD", None),
            self.logger,
            readiness_timeout=readiness_timeout,
            on_stop=stopped,
            loop=self.loop,
            journal=journal,
        )
        return self.supervisor

    async def _initialize_runtime(self, model: MainConfig) -> AppDaemon:
        from .configuration import ConfigurationManagement
        from .runtime import RuntimeConstructionError

        first_runtime = not hasattr(self, "AD")
        if not first_runtime:
            self._log_startup(model)
            del self.AD
        configuration_management = ConfigurationManagement(
            model, explicit_selection=self.args.configfile is not None,
            logging_active=self.model,
            module_debug_overrides=dict(getattr(self.args, "moduledebug", None) or []),
            loglevel_override=getattr(self.args, "debug", None),
        )
        try:
            self.AD = AppDaemon(
                self.logging, self.loop, model.appdaemon, ExitStack(),
                extension_config=model.extensions, storage_config=model.storage, auth_config=model.auth,
            )
        except RuntimeConstructionError as error:
            self.AD = error.runtime
            raise
        self.AD.configuration_management = configuration_management
        self.AD.admin_loop.configure_legacy(model.admin, model.old_admin)
        await self.AD.initialize()
        if self.AD.apps_enabled:
            with yaml_secret_context(model.appdaemon._yaml_secret_context):
                self.dep_manager = self.dep_manager if first_runtime else DependencyManager.from_app_directory(
                    model.appdaemon.app_dir, exclude=model.appdaemon.exclude_dirs,
                )
            self.AD.app_management.dependency_manager = self.dep_manager
        self.AD.require_runtime_work()
        self.loop.set_exception_handler(functools.partial(ade.exception_handler, self.AD))
        self.http_object = None
        if model.http is not None and any(component is not None for component in (model.hadashboard, model.old_admin, model.admin, model.api)):
            self.http_object = HTTP(self.AD, model)
            self.AD.register_http(self.http_object)
        elif model.http is not None:
            self.logger.warning("HTTP component is enabled but no consumers are configured - disabling")
        else:
            self.logger.info("HTTP is disabled")
        return self.AD

    @contextmanager
    def run_context(self, loop: asyncio.AbstractEventLoop):
        """Context manager for the main run logic with exception handling."""
        from .runtime import RuntimeConstructionError, RuntimeShutdownError
        previous_exception_handler = loop.get_exception_handler()
        try:
            self.loop.run_until_complete(self._initialize_runtime(self.model))

            yield
        except Exception as error:
            if isinstance(error, RuntimeConstructionError):
                self.AD = error.runtime
            self.logger.error("-" * 60)
            self.logger.error("Unexpected error during run()")
            self.logger.error("-" * 60, exc_info=True)
            self.logger.error("-" * 60)
            raise
        finally:
            try:
                if hasattr(self, "AD"):
                    result = self.loop.run_until_complete(self.AD.stop())
                    if not result.safe:
                        raise RuntimeShutdownError("The AppDaemon runtime did not retire safely; replacement is prohibited")
            finally:
                self.logger.debug("Exiting self.run_context")
                self.loop.set_exception_handler(previous_exception_handler)
                self.http_object = None

    def setup_logging(self) -> None:
        """Set up logging configuration and timezone."""
        log_cfg = self.model.logs.model_dump(mode="python", by_alias=True, exclude_unset=True)
        self.logging = Logging(log_cfg, self.args.debug)
        self.logger = self.logging.get_logger().getChild("_startup")

        if self.model.appdaemon.time_zone is not None:
            self.logging.set_tz(self.model.appdaemon.time_zone)

    def _log_startup(self, model: MainConfig) -> None:
        self.logger.info("-" * 60)
        self.logger.info("AppDaemon v%s Starting", __version__)
        self.logger.info("-" * 60)
        self.logger.info("Python version is %s.%s.%s", *sys.version_info[:3])
        if __version_comments__ is not None and __version_comments__ != "":
            self.logger.info("Additional version info: %s", __version_comments__)
        self.logger.info("Configuration read from: %s", model.appdaemon.config_file)

    @contextmanager
    def startup_text(self):
        self._log_startup(self.model)
        try:
            yield
        finally:
            ad = getattr(self, "AD", None)
            if ad is not None and ad.shutdown_result is not None and ad.shutdown_result.safe:
                stop_duration = perf_counter() - ad.stop_time
                self.logger.info("AppDaemon main() stopped gracefully in %s", format_timedelta(stop_duration))


def main() -> None:
    """Top-level entrypoint for AppDaemon

    Parses the CLI arguments, configures logging, and runs the AppDaemon.
    """
    args = parse_arguments()

    CLI_LOG_CFG = PRE_LOGGING.copy()

    if args.debug is not None:
        CLI_LOG_CFG["root"]["level"] = args.debug
        logger.debug("Configured logging level from command line argument")

    configure_utf8_streams()
    logging.config.dictConfig(CLI_LOG_CFG)

    with ADMain(args) as admain:
        admain.run()


if __name__ == "__main__":
    """Called when run from the command line."""
    main()
