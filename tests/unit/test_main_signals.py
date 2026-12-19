import signal
from unittest.mock import MagicMock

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
    fatal_signals = {
        sig.value
        for name in ("SIGSEGV", "SIGBUS", "SIGILL", "SIGFPE", "SIGABRT")
        if (sig := getattr(signal, name, None)) is not None
    }
    assert registered.isdisjoint(fatal_signals)
