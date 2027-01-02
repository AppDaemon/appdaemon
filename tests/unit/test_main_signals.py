import asyncio
import signal
import sys
from argparse import Namespace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import appdaemon.__main__ as main_module
import pytest
from appdaemon.__main__ import ADMain
from appdaemon.models.config.yaml import MainConfig
from appdaemon.runtime import ShutdownResult


@pytest.mark.ci
@pytest.mark.parametrize("version_comments", [None, "synthetic build"])
def test_startup_banner_and_python_version_are_first_in_log_file(tmp_path, monkeypatch, make_logging, version_comments):
    logfile = tmp_path / "appdaemon.log"
    model = MainConfig.model_validate(
        {
            "appdaemon": {
                "latitude": 0,
                "longitude": 0,
                "elevation": 0,
                "time_zone": "UTC",
                "app_dir": str(tmp_path),
                "config_dir": str(tmp_path),
                "config_file": str(tmp_path / "appdaemon.yaml"),
            },
            "logs": {"main_log": {"filename": str(logfile), "format": "{message}"}},
        }
    )
    preparation_logger = []

    def warnings(_config, logger):
        preparation_logger.append(logger)
        logger.warning("synthetic configuration warning")

    def dependencies(*args, **kwargs):
        preparation_logger[0].info("synthetic dependency preparation")
        return object()

    monkeypatch.setattr(main_module, "parse_config", lambda args: model)
    monkeypatch.setattr(main_module, "Logging", lambda config, level: make_logging(config))
    monkeypatch.setattr(main_module, "deprecation_warnings", warnings)
    monkeypatch.setattr(main_module.DependencyManager, "from_app_directory", dependencies)
    monkeypatch.setattr(main_module, "__version_comments__", version_comments)
    main = ADMain(Namespace(debug="INFO"))
    try:
        messages = logfile.read_text().splitlines()
        assert messages[:4] == [
            "-" * 60,
            f"AppDaemon v{main_module.__version__} Starting",
            "-" * 60,
            "Python version is %s.%s.%s" % sys.version_info[:3],
        ]
        assert messages.index("synthetic configuration warning") > 3
        assert messages.index("synthetic dependency preparation") > 3
        if version_comments:
            assert f"Additional version info: {version_comments}" in messages
    finally:
        main._cleanup_stack.close()


@pytest.mark.ci
@pytest.mark.parametrize("safe", [True, False])
def test_startup_context_does_not_announce_graceful_shutdown_after_unsafe_retirement(safe):
    main = object.__new__(ADMain)
    main.logger = MagicMock()
    main.model = SimpleNamespace(appdaemon=SimpleNamespace(config_file="synthetic.yaml"))
    main.AD = SimpleNamespace(
        shutdown_result=ShutdownResult("safe" if safe else "unsafe"),
        stop_time=main_module.perf_counter(),
    )
    with main.startup_text():
        pass
    assert any(
        call.args[0].startswith("AppDaemon main() stopped gracefully")
        for call in main.logger.info.call_args_list
    ) is safe


def test_signal_handlers_register_only_supported_signals():
    ad_main = object.__new__(ADMain)
    ad_main.handle_sig = MagicMock()
    loop = MagicMock()

    with ad_main.signal_handlers(loop):
        pass

    registered = {call.args[0] for call in loop.add_signal_handler.call_args_list}
    expected = {
        sig.value
        for sig in (
            getattr(signal, "SIGUSR1", None),
            getattr(signal, "SIGUSR2", None),
            getattr(signal, "SIGHUP", None),
            getattr(signal, "SIGINT", None),
            getattr(signal, "SIGTERM", None),
        )
        if sig is not None
    }

    assert registered == expected
    fatal_signals = {sig.value for name in ("SIGSEGV", "SIGBUS", "SIGILL", "SIGFPE", "SIGABRT") if (sig := getattr(signal, name, None)) is not None}
    assert registered.isdisjoint(fatal_signals)


def test_initialized_appdaemon_is_stopped_when_http_setup_fails(monkeypatch, tmp_path):
    from appdaemon.models.config.yaml import MainConfig

    ad = SimpleNamespace(initialize=AsyncMock(), stop=AsyncMock(), require_runtime_work=MagicMock(), stopping=False, apps_enabled=True, app_management=SimpleNamespace(dependency_manager=None))
    ad.admin_loop = SimpleNamespace(configure_legacy=MagicMock())
    monkeypatch.setattr(main_module, "AppDaemon", lambda *args, **kwargs: ad)
    monkeypatch.setattr(main_module, "HTTP", MagicMock(side_effect=RuntimeError("HTTP setup failed")))
    main = object.__new__(ADMain)
    main.logging = MagicMock()
    main.logger = MagicMock()
    main._cleanup_stack = MagicMock()
    main.dep_manager = object()
    main.args = SimpleNamespace(configfile=None)
    main.model = MainConfig.model_validate({
        "appdaemon": {
            "latitude": 0, "longitude": 0, "elevation": 0, "time_zone": "UTC",
            "config_dir": tmp_path, "config_file": tmp_path / "appdaemon.yaml",
        },
        "api": {}, "http": {},
    })
    loop = asyncio.new_event_loop()
    main.loop = loop
    try:
        with pytest.raises(RuntimeError, match="HTTP setup failed"), main.run_context(loop):
            pytest.fail("HTTP setup should fail")
        ad.stop.assert_awaited_once()
    finally:
        loop.close()
