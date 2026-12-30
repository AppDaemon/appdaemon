import asyncio
import logging
from types import SimpleNamespace

import pytest
import pytest_asyncio
from appdaemon.adbase import ADBase
from appdaemon.utils.log_context import executor_context, log_event_app, log_event_processing

from tests.conftest import ConfiguredAppDaemonFunc

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]

MODULES = ("_app_management", "_events", "_futures", "_services", "_state", "_thread_async", "_threading")
APPS = ("listener", "talker", "_under")
MAX_EVENTS = 100
MAX_LENGTH = 5000


@pytest_asyncio.fixture
async def debug(configured_appdaemon: ConfiguredAppDaemonFunc, monkeypatch: pytest.MonkeyPatch):
    """Runs AppDaemon with some modules and apps at DEBUG, dropping log events that show a loop so that a test fails
    instead of filling the memory."""
    app_cfgs = {name: {"module": "hello", "class": "HelloWorld"} for name in APPS}
    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, caplog):
        await ad.utility.app_update_event.wait()
        events, levels, looped = [], [], []
        call_async_no_wait = ad.thread_async.call_async_no_wait

        def limited(function, namespace, data):
            message = data["data"]["message"]
            events.append(message[:100])
            levels.append(log_event_processing.get())
            if len(events) > MAX_EVENTS or len(message) > MAX_LENGTH:
                looped.append(message[:100])
            else:
                call_async_no_wait(function, namespace, data)

        monkeypatch.setattr(ad.thread_async, "call_async_no_wait", limited)
        # Only after limiting the events, since a loop would start right away
        for name in (*MODULES, *APPS):
            logging.getLogger(f"AppDaemon.{name}").setLevel("DEBUG")
        caplog.clear()
        apps = {name.strip("_"): ad.app_management.objects[name].object for name in APPS}
        yield SimpleNamespace(ad=ad, caplog=caplog, events=events, levels=levels, looped=looped, **apps)


@pytest.mark.parametrize("kind", ["callback", "run_in_executor", "submit_to_executor", "submit_callback", "service", "constraint"])
async def test_debug_messages_do_not_loop(debug: SimpleNamespace, kind: str) -> None:
    received = []
    caused = []

    def work(*args, **kwargs):
        caused.append(kind)
        debug.listener.logger.debug("caused in the app %s", len(caused))
        debug.ad.state.logger.debug("caused in a module %s", len(caused))
        return True

    def callback(name, ts, level, log_type, message, **kwargs):
        received.append((name, level, message))
        match kind:
            case "callback":
                work()
            case "submit_to_executor":
                debug.listener.submit_to_executor(work)
            case "submit_callback":
                debug.listener.submit_to_executor(len, "", callback=work)
            case "service":
                debug.listener.call_service("log_event_loop/work", namespace="default")

    async def async_callback(*args, **kwargs):
        callback(*args, **kwargs)
        await debug.listener.run_in_executor(work)

    debug.talker.register_service("log_event_loop/work", work)
    debug.listener.constraints.append("work")
    debug.listener.work = work
    kwargs = {"work": True} if kind == "constraint" else {}
    await debug.listener.listen_log(async_callback if kind == "run_in_executor" else callback, "DEBUG", **kwargs)
    debug.talker.logger.debug("from an app")
    debug.ad.events.logger.debug("from AppDaemon")
    await asyncio.sleep(0.5)

    assert not debug.looped
    assert not [message for message in debug.events if message.startswith("caused")]
    assert ("talker", "DEBUG", "from an app") in received
    assert ("AppDaemon", "DEBUG", "from AppDaemon") in received
    written = debug.caplog.messages
    assert "caused in the app 1" in written
    assert not [message[:100] for message in written if "__AD_LOG_EVENT" in message or message.startswith("caused in a module")]


@pytest.mark.parametrize(("start", "expected"), [("DEBUG", ["DEBUG", "WARNING", "ERROR"]), ("INFO", ["INFO"])])
async def test_more_severe_messages_are_received_after_a_debug_message(debug: SimpleNamespace, start: str, expected: list[str]) -> None:
    received = []

    async def callback(name, ts, level, log_type, message, **kwargs):
        if message.split()[0] not in ("start", "warning", "error"):
            return
        received.append(level)
        debug.ad.state.logger.warning("warning %s", len(received))
        if level == "WARNING":
            debug.ad.state.logger.error("error %s", len(received))

    await debug.listener.listen_log(callback, start)
    debug.talker.logger.log(logging.getLevelName(start), "start")
    await asyncio.sleep(0.3)

    assert received == expected


@pytest.mark.parametrize(
    ("via", "level", "expected"),
    [
        ("state", "INFO", ["WARNING", "INFO"]),
        ("state", "DEBUG", ["WARNING", "DEBUG"]),
        ("service", "INFO", ["WARNING", "INFO"]),
        ("service", "DEBUG", ["WARNING", "DEBUG", "WARNING"]),
    ],
)
async def test_less_severe_messages_do_not_restart_a_loop(debug: SimpleNamespace, via: str, level: str, expected: list[str]) -> None:
    # Handling a warning makes the modules log more than the limit
    for name in MODULES:
        logging.getLogger(f"AppDaemon.{name}").setLevel("INFO")
    received = []

    async def callback(name, ts, level_, log_type, message, **kwargs):
        received.append(level_)
        if via == "service":
            if level_ == "WARNING":
                await debug.listener.call_service("log_event_loop/work", namespace="default")
        elif level_ == "WARNING" or level == "DEBUG":
            await debug.listener.set_state("sensor.log_event_loop", state=len(received), check_existence=False)
        if level_ != "WARNING":
            debug.ad.state.logger.warning("from AppDaemon %s", len(received))

    async def on_state(entity, attribute, old, new, **kwargs):
        debug.talker.logger.log(logging.getLevelName(level), "state %s", new)

    def work(*args, **kwargs):
        debug.talker.logger.log(logging.getLevelName(level), "service")

    debug.talker.register_service("log_event_loop/work", work)
    await debug.talker.listen_state(on_state, "sensor.log_event_loop")
    await debug.listener.listen_log(callback, level)
    debug.talker.logger.warning("start")
    await asyncio.sleep(0.5)

    assert not debug.looped
    assert received == expected


async def test_levels_are_kept_along_a_chain(debug: SimpleNamespace) -> None:
    token = log_event_processing.set((logging.DEBUG, logging.INFO))
    app_token = log_event_app.set("talker")
    try:
        debug.talker.logger.info("app info")
        debug.ad.state.logger.error("module error")
        in_executor = executor_context().run(log_event_processing.get)
    finally:
        log_event_app.reset(app_token)
        log_event_processing.reset(token)

    assert debug.events == ["app info", "module error"]
    assert debug.levels == [(logging.DEBUG, logging.INFO), (logging.DEBUG, logging.ERROR)]
    assert in_executor == (logging.DEBUG, logging.INFO)


@pytest.mark.parametrize("level", ["INFO", "WARNING"])
@pytest.mark.parametrize("kind", ["run_in_executor", "submit_to_executor", "service", "terminate"])
async def test_messages_of_another_app_from_the_executor(debug: SimpleNamespace, kind: str, level: str) -> None:
    def work(*args, **kwargs):
        debug.talker.logger.debug("other app debug")
        debug.talker.logger.info("other app info")

    async def callback(name, ts, level_, log_type, message, **kwargs):
        if message != "start":
            return
        match kind:
            case "run_in_executor":
                await debug.listener.run_in_executor(work)
            case "submit_to_executor":
                debug.listener.submit_to_executor(work)
            case "service":
                await debug.listener.call_service("log_event_loop/work", namespace="default")
            case "terminate":
                debug.talker.terminate = work
                await debug.ad.app_management.terminate_app("talker")

    debug.talker.register_service("log_event_loop/work", work)
    await debug.listener.listen_log(callback, level)
    debug.talker.logger.log(logging.getLevelName(level), "start")
    await asyncio.sleep(0.3)

    assert {"other app debug", "other app info"} <= set(debug.events)


async def test_debug_message_from_a_state_callback_caused_by_a_warning(debug: SimpleNamespace) -> None:
    async def on_warning(*args, **kwargs):
        await debug.listener.set_state("sensor.log_event_loop", state="on", check_existence=False)

    def on_state(*args, **kwargs):
        debug.talker.logger.debug("from a state callback")

    await debug.talker.listen_state(on_state, "sensor.log_event_loop")
    await debug.listener.listen_log(on_warning, "WARNING")
    debug.talker.logger.warning("start")
    await asyncio.sleep(0.3)

    assert "from a state callback" in debug.events


async def test_app_started_by_a_log_callback_can_log(debug: SimpleNamespace) -> None:
    async def task():
        debug.talker.logger.debug("from a task")

    async def initialize():
        debug.talker.task = asyncio.create_task(task())

    debug.talker.initialize = initialize
    token = log_event_processing.set((logging.WARNING, logging.WARNING))
    try:
        await debug.ad.app_management.initialize_app("talker")
    finally:
        log_event_processing.reset(token)
    await debug.talker.task

    assert "from a task" in debug.events


@pytest.mark.parametrize("level", [logging.DEBUG, logging.INFO])
async def test_diagnostics_written_while_processing_a_log_event(debug: SimpleNamespace, level: int) -> None:
    base = ADBase(debug.ad, debug.under.config_model)
    base.logger.setLevel("DEBUG")
    token = log_event_processing.set((level, logging.WARNING))
    try:
        debug.ad.state.logger.debug("module debug")
        debug.ad.state.logger.info("module info")
        debug.under.logger.debug("from ADAPI")
        base.logger.debug("from ADBase")
    finally:
        log_event_processing.reset(token)

    written = debug.caplog.messages
    assert {"module info", "from ADAPI", "from ADBase"} <= set(written)
    assert ("module debug" in written) == (level == logging.INFO)
