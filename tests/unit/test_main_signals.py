import asyncio
import signal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import appdaemon.__main__ as main_module
import pytest
from appdaemon.__main__ import ADMain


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


def test_initialized_appdaemon_is_stopped_when_http_setup_fails(monkeypatch):
    ad = SimpleNamespace(initialize=AsyncMock(), stop=AsyncMock(), require_runtime_work=MagicMock(), stopping=False, apps_enabled=True, app_management=SimpleNamespace(dependency_manager=None))
    ad.admin_loop = SimpleNamespace(configure_legacy=MagicMock())
    monkeypatch.setattr(main_module, "AppDaemon", lambda *args, **kwargs: ad)
    monkeypatch.setattr(main_module, "HTTP", MagicMock(side_effect=RuntimeError("HTTP setup failed")))
    main = object.__new__(ADMain)
    main.logging = MagicMock()
    main.logger = MagicMock()
    main._cleanup_stack = MagicMock()
    main.dep_manager = object()
    main.model = SimpleNamespace(
        appdaemon=object(),
        extensions=None,
        storage=None,
        auth=None,
        hadashboard=None,
        old_admin=None,
        admin=None,
        api=object(),
        http=object(),
    )
    loop = asyncio.new_event_loop()
    main.loop = loop
    try:
        with pytest.raises(RuntimeError, match="HTTP setup failed"), main.run_context(loop):
            pytest.fail("HTTP setup should fail")
        ad.stop.assert_awaited_once()
    finally:
        loop.close()
