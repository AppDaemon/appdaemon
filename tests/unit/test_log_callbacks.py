import asyncio
import io
import logging as stdlib_logging
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from appdaemon.events import Events
from appdaemon.logging import AppNameFormatter, Logging, LogSubscriptionHandler
from appdaemon.thread_async import ThreadAsync
from appdaemon.threads import Threading
from appdaemon.utils.log_context import LOG_EVENT_CONTEXT_KEY, log_event_processing

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def _make_logging() -> Logging:
    logging = object.__new__(Logging)
    logging.AD = MagicMock()
    logging.AD.stopping = False
    logging.AD.create_task.side_effect = lambda coroutine, **kwargs: asyncio.create_task(coroutine, name=kwargs.get("name"))
    logging.AD.callbacks = SimpleNamespace(callbacks={}, callbacks_lock=asyncio.Lock())
    logging.AD.threading.determine_thread.return_value = (True, 0)
    logging.AD.threading.dispatch_worker = AsyncMock(return_value=False)
    logging.AD.app_management.objects = {
        "all_logs": SimpleNamespace(id="all_logs"),
        "main_log": SimpleNamespace(id="main_log"),
    }
    logging.AD.state.add_entity = AsyncMock()
    return logging


@pytest.mark.asyncio
async def test_listen_log_defaults_to_all_log_types_and_preserves_explicit_filter():
    logging = _make_logging()

    def callback(**kwargs):
        pass

    await logging.add_log_callback(
        namespace="admin",
        name="all_logs",
        callback=callback,
        level="WARNING",
    )
    await logging.add_log_callback(
        namespace="admin",
        name="main_log",
        callback=callback,
        level="WARNING",
        log="main_log",
    )

    for log_type in ("main_log", "error_log"):
        await logging.process_log_callbacks(
            "admin",
            {"data": {"level": "WARNING", "log_type": log_type}},
        )

    assert [call.args[0] for call in logging.AD.threading.dispatch_worker.await_args_list] == [
        "all_logs",
        "main_log",
        "all_logs",
    ]


@pytest.mark.asyncio
async def test_log_levels_preserve_object_identity_with_independent_kwargs():
    logging = _make_logging()
    obj = threading.RLock()
    nested = {"object": obj}
    handles = await logging.add_log_callback(
        namespace="admin",
        name="all_logs",
        callback=lambda **kwargs: None,
        level="WARNING",
        nested=nested,
    )

    callbacks = [logging.AD.callbacks.callbacks["all_logs"][handle] for handle in handles]
    assert {callback["kwargs"]["level"] for callback in callbacks} == {"WARNING", "ERROR", "CRITICAL"}
    assert len({id(callback["kwargs"]) for callback in callbacks}) == 3
    assert len({id(callback["kwargs"]["nested"]) for callback in callbacks}) == 3
    assert all(callback["kwargs"]["nested"]["object"] is obj for callback in callbacks)


def test_log_subscription_handler_accepts_debug_records():
    logging = _make_logging()
    logger = MagicMock()
    logging.config = {
        "main_log": {
            "name": "main_log",
            "logger": logger,
            "formatter": MagicMock(),
        }
    }
    logging.AD.module_debug.root = {}

    ad = logging.AD
    logging.AD = None
    logging.register_ad(ad)

    subscription_handler = logger.addHandler.call_args.args[0]
    assert subscription_handler.level == stdlib_logging.NOTSET


@pytest.mark.asyncio
async def test_processing_log_event_does_not_enqueue_recursive_events():
    logger = stdlib_logging.getLogger(f"test.logloop.{uuid4().hex}")
    logger.setLevel(stdlib_logging.DEBUG)
    logger.propagate = False
    callbacks = SimpleNamespace(callbacks={}, callbacks_lock=asyncio.Lock())
    logs = SimpleNamespace(
        get_child=lambda _: logger,
        get_logger=lambda: logger,
        process_log_callbacks=AsyncMock(),
    )
    ad = SimpleNamespace(
        stopping=False,
        require_runtime_work=lambda: None,
        create_task=asyncio.create_task,
        callbacks=callbacks,
        logging=logs,
        sched=None,
        apps_enabled=False,
        http=None,
    )
    ad.events = Events(ad)
    ad.thread_async = ThreadAsync(ad)
    handler = LogSubscriptionHandler(ad, "main_log")
    handler.setFormatter(AppNameFormatter("{message}", style="{"))
    logger.addHandler(handler)
    output = io.StringIO()
    sink = stdlib_logging.StreamHandler(output)
    logger.addHandler(sink)
    try:
        logger.info("original")
        ad.thread_async.appq.put_nowait({"stop": True})
        await ad.thread_async.loop()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        logs.process_log_callbacks.assert_awaited_once()

        queued_messages = []
        while not ad.thread_async.appq.empty():
            item = ad.thread_async.appq.get_nowait()
            queued_messages.append(item["args"][1]["data"]["message"])

        assert queued_messages == ["Starting thread_async loop", "thread_async loop stopped"]
        assert "thread_async loop, args=" in output.getvalue()
        assert "Event type: __AD_LOG_EVENT" in output.getvalue()
    finally:
        logger.removeHandler(handler)
        logger.removeHandler(sink)


def test_handler_formatting_failure_does_not_recurse_or_leak_context():
    ad = MagicMock()
    ad.stopping = False
    logger = stdlib_logging.getLogger(f"test.formatfailure.{uuid4().hex}")
    logger.setLevel(stdlib_logging.DEBUG)
    logger.propagate = False
    ad.logging.get_logger.return_value = logger
    handler = LogSubscriptionHandler(ad, "main_log")
    handler.setFormatter(MagicMock(format=MagicMock(side_effect=ValueError("broken formatter"))))
    output = io.StringIO()
    sink = stdlib_logging.StreamHandler(output)
    logger.addHandler(handler)
    logger.addHandler(sink)
    try:
        logger.info("original")
        ad.thread_async.call_async_no_wait.assert_not_called()
        assert "broken formatter" in output.getvalue()
        handler.setFormatter(AppNameFormatter("{message}", style="{"))
        logger.info("after error")
        event = ad.thread_async.call_async_no_wait.call_args.args[2]
        assert event["data"]["message"] == "after error"
    finally:
        logger.removeHandler(handler)
        logger.removeHandler(sink)


@pytest.mark.asyncio
async def test_log_stream_delivery_does_not_reenqueue_internal_diagnostics():
    logger = stdlib_logging.getLogger(f"test.logstream.{uuid4().hex}")
    logger.setLevel(stdlib_logging.DEBUG)
    logger.propagate = False
    logs = SimpleNamespace(
        get_child=lambda _: logger,
        get_logger=lambda: logger,
        process_log_callbacks=AsyncMock(),
    )
    ad = SimpleNamespace(
        stopping=False,
        require_runtime_work=lambda: None,
        create_task=asyncio.create_task,
        callbacks=SimpleNamespace(callbacks={}, callbacks_lock=asyncio.Lock()),
        logging=logs,
        sched=None,
        apps_enabled=False,
    )
    ad.events = Events(ad)
    ad.thread_async = ThreadAsync(ad)
    delivered = []

    async def deliver(namespace, event):
        logger.debug("internal stream diagnostic")
        delivered.append((namespace, event))

    async def stream_update(namespace, event):
        ad.thread_async.call_async_no_wait(deliver, namespace, event)

    ad.http = SimpleNamespace(stream=SimpleNamespace(handlers=[object()]), stream_update=stream_update)
    handler = LogSubscriptionHandler(ad, "main_log")
    handler.setFormatter(AppNameFormatter("{message}", style="{"))
    logger.addHandler(handler)
    try:
        event = {"event_type": "__AD_LOG_EVENT", "data": {"app_name": "source", "message": "original"}}
        await ad.events.process_event("admin", event)
        ad.thread_async.appq.put_nowait({"stop": True})
        await ad.thread_async.loop()
        await asyncio.sleep(0)
        assert delivered == [("admin", event)]
        messages = []
        while not ad.thread_async.appq.empty():
            item = ad.thread_async.appq.get_nowait()
            messages.append(item["args"][1]["data"]["message"])
        assert "internal stream diagnostic" not in messages
    finally:
        logger.removeHandler(handler)


@pytest.mark.asyncio
async def test_other_tasks_can_log_while_a_log_event_is_being_processed():
    ad = MagicMock()
    ad.stopping = False
    ad.sched = None
    ad.http = None
    ad.apps_enabled = False
    ad.thread_async = MagicMock()
    ad.callbacks = SimpleNamespace(callbacks={}, callbacks_lock=asyncio.Lock())
    entered = asyncio.Event()
    release = asyncio.Event()

    async def process_callbacks(*args):
        entered.set()
        await release.wait()

    ad.logging.process_log_callbacks = process_callbacks
    logger = stdlib_logging.getLogger(f"test.concurrent.{uuid4().hex}")
    logger.setLevel(stdlib_logging.DEBUG)
    logger.propagate = False
    ad.logging.get_child.return_value = logger
    ad.logging.get_logger.return_value = logger
    ad.events = Events(ad)
    handler = LogSubscriptionHandler(ad, "main_log")
    handler.setFormatter(AppNameFormatter("{message}", style="{"))
    logger.addHandler(handler)
    try:
        task = asyncio.create_task(
            ad.events.process_event("admin", {"event_type": "__AD_LOG_EVENT", "data": {"app_name": "source"}})
        )
        await asyncio.wait_for(entered.wait(), timeout=1)
        logger.info("unrelated task log")
        release.set()
        await task
        ad.thread_async.call_async_no_wait.assert_called_once()
        event = ad.thread_async.call_async_no_wait.call_args.args[2]
        assert event["data"]["message"] == "unrelated task log"
    finally:
        logger.removeHandler(handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("level", ["DEBUG", "ERROR"])
async def test_log_subscribers_receive_application_records(level):
    logs = _make_logging()
    ad = logs.AD
    ad.logging = logs
    ad.sched = None
    ad.http = None
    ad.apps_enabled = False
    ad.thread_async = MagicMock()
    logger = stdlib_logging.getLogger(f"test.logsource.{uuid4().hex}")
    logs.get_logger = lambda: logger
    logs.get_child = lambda _: logger
    ad.events = Events(ad)
    await logs.add_log_callback("admin", "all_logs", lambda **kwargs: None, level="DEBUG")
    handler = LogSubscriptionHandler(ad, "main_log")
    handler.setFormatter(AppNameFormatter("{message}", style="{"))
    record = stdlib_logging.LogRecord("AppDaemon.source", getattr(stdlib_logging, level), __file__, 1, "hello", (), None)
    handler.emit(record)

    _, namespace, event = ad.thread_async.call_async_no_wait.call_args.args
    await ad.events.process_event(namespace, event)

    ad.threading.dispatch_worker.assert_awaited_once()
    callback = ad.threading.dispatch_worker.await_args.args[1]
    assert callback["data"]["message"] == "hello"
    assert callback["data"]["level"] == level


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_log_callback_internal_work_is_suppressed_but_application_logs_are_forwarded(asynchronous):
    logs = _make_logging()
    ad = logs.AD
    ad.logging = logs
    ad.loop = asyncio.get_running_loop()
    ad.config.internal_function_timeout = 5
    ad.sched = None
    ad.http = None
    ad.apps_enabled = False
    ad.stopping = False
    ad.app_management.app_config.root = {}
    ad.app_management.get_app_instance.return_value = object()
    ad.app_management.objects["all_logs"].object = object()
    ad.app_management.objects["all_logs"].increment_callback_counter = MagicMock()

    logger = stdlib_logging.getLogger(f"test.callback.{uuid4().hex}._core")
    logger.setLevel(stdlib_logging.DEBUG)
    logger.propagate = False
    app_logger = stdlib_logging.getLogger(f"{logger.name}.all_logs")
    app_logger.setLevel(stdlib_logging.DEBUG)
    app_logger.propagate = False
    logs.get_logger = lambda: logger
    logs.get_child = lambda _: logger
    ad.events = Events(ad)
    ad.thread_async = ThreadAsync(ad)
    handler = LogSubscriptionHandler(ad, "main_log")
    handler.setFormatter(AppNameFormatter("{message}", style="{"))
    logger.addHandler(handler)
    app_logger.addHandler(handler)

    worker = object.__new__(Threading)
    worker.AD = ad
    worker.name = "_threading"
    worker.logger = logger
    worker.get_state = AsyncMock(return_value="active")
    worker.add_to_state = AsyncMock()
    worker.add_to_attr = AsyncMock()
    worker.check_constraint = AsyncMock(return_value=True)
    worker.check_time_constraint = AsyncMock(return_value=True)
    worker.check_days_constraint = AsyncMock(return_value=True)

    updates = []

    async def update_thread_info(*args, **kwargs):
        updates.append((args, kwargs))
        logger.debug("internal worker diagnostic")

        async def child():
            logger.debug("internal worker child diagnostic")

        await asyncio.create_task(child())

    worker.update_thread_info = update_thread_info
    ad.threading = worker
    work = queue.Queue()
    worker.select_q = lambda item: work.put(item)
    worker.get_q = lambda _: work

    def sync_callback(*args, **kwargs):
        logger.debug("internal API diagnostic")
        app_logger.info("application callback log")
        app_logger.getChild("nested").info("nested application log")

    async def async_callback(*args, **kwargs):
        logger.debug("internal API diagnostic")
        app_logger.info("application callback log")
        app_logger.getChild("nested").info("nested application log")

        async def child():
            logger.debug("internal child API diagnostic")
            app_logger.info("application child task log")

        await asyncio.create_task(child())

    try:
        callback = async_callback if asynchronous else sync_callback
        await logs.add_log_callback("admin", "all_logs", callback, level="DEBUG")
        await ad.events.process_event(
            "admin",
            {
                "event_type": "__AD_LOG_EVENT",
                "data": {
                    "app_name": "source",
                    "ts": "now",
                    "level": "DEBUG",
                    "log_type": "main_log",
                    "message": "original",
                },
            },
        )
        if asynchronous:
            await ad.futures.add_future.call_args.args[1]
        else:
            work.put(None)

            def run_worker():
                worker.worker()
                return log_event_processing.get()

            assert not await asyncio.to_thread(run_worker)
            assert updates[0][1]["_busy_token"] is updates[1][1]["_busy_token"]

        logger.info("outside log")
        queued_messages = []
        while not ad.thread_async.appq.empty():
            item = ad.thread_async.appq.get_nowait()
            queued_messages.append(item["args"][1]["data"]["message"])

        assert "internal worker diagnostic" not in queued_messages
        assert "internal worker child diagnostic" not in queued_messages
        assert "internal API diagnostic" not in queued_messages
        assert "internal child API diagnostic" not in queued_messages
        assert "application callback log" in queued_messages
        assert "nested application log" in queued_messages
        assert "outside log" in queued_messages
        if asynchronous:
            assert "application child task log" in queued_messages
    finally:
        logger.removeHandler(handler)
        app_logger.removeHandler(handler)


@pytest.mark.asyncio
async def test_sync_log_callback_cleanup_error_resets_context_and_completes_queue():
    ad = MagicMock()
    ad.loop = asyncio.get_running_loop()
    ad.config.internal_function_timeout = 5
    ad.app_management.get_app_instance.return_value = object()
    ad.app_management.objects = {"test": SimpleNamespace(increment_callback_counter=MagicMock())}
    ad.events.sanitize_event_kwargs.return_value = {}
    worker = object.__new__(Threading)
    worker.AD = ad
    worker.name = "_threading"
    worker.logger = stdlib_logging.getLogger("test.callback.cleanup")
    worker.update_thread_info = AsyncMock(side_effect=[None, RuntimeError("completion failed")])
    work = queue.Queue()
    work.put(
        {
            "type": "event",
            "function": lambda *args: None,
            "id": "test",
            "objectid": "test",
            "name": "test",
            "kwargs": {},
            "event": "test",
            "data": {},
            LOG_EVENT_CONTEXT_KEY: (stdlib_logging.DEBUG, stdlib_logging.DEBUG),
        }
    )
    worker.get_q = lambda _: work

    def run_worker():
        try:
            worker.worker()
        except RuntimeError as exc:
            return str(exc), log_event_processing.get()

    assert await asyncio.to_thread(run_worker) == ("completion failed", None)
    assert work.unfinished_tasks == 0


@pytest.mark.asyncio
async def test_user_event_filter_logs_are_not_suppressed():
    ad = MagicMock()
    ad.stopping = False
    ad.sched = None
    ad.http = None
    ad.apps_enabled = True
    ad.thread_async = MagicMock()
    ad.logging.process_log_callbacks = AsyncMock()
    ad.threading.dispatch_worker = AsyncMock(return_value=False)
    ad.app_management.objects = {"listener": SimpleNamespace(id="test")}
    logger = stdlib_logging.getLogger(f"test.filter.{uuid4().hex}.listener")
    logger.setLevel(stdlib_logging.DEBUG)
    logger.propagate = False
    core_logger = stdlib_logging.getLogger(f"test.filter.{uuid4().hex}._core")
    core_logger.setLevel(stdlib_logging.DEBUG)
    core_logger.propagate = False
    ad.logging.get_child.return_value = logger
    ad.logging.get_logger.return_value = logger
    ad.events = Events(ad)
    handler = LogSubscriptionHandler(ad, "main_log")
    handler.setFormatter(AppNameFormatter("{message}", style="{"))
    logger.addHandler(handler)
    core_logger.addHandler(handler)

    def filter_event(value):
        core_logger.debug("internal filter API diagnostic")
        logger.info("application filter log")
        return value == "expected"

    ad.callbacks = SimpleNamespace(
        callbacks_lock=asyncio.Lock(),
        callbacks={
            "listener": {
                "handle": {
                    "name": "listener",
                    "id": "test",
                    "type": "event",
                    "event": "__AD_LOG_EVENT",
                    "namespace": "admin",
                    "kwargs": {"marker": filter_event},
                    "function": lambda *args: None,
                    "pin_app": False,
                    "pin_thread": None,
                }
            }
        },
    )
    try:
        await ad.events.process_event(
            "admin",
            {"event_type": "__AD_LOG_EVENT", "data": {"app_name": "source", "marker": "expected"}},
        )
        ad.threading.dispatch_worker.assert_awaited_once()
        ad.thread_async.call_async_no_wait.assert_called_once()
        event = ad.thread_async.call_async_no_wait.call_args.args[2]
        assert event["data"]["message"] == "application filter log"
    finally:
        logger.removeHandler(handler)
        core_logger.removeHandler(handler)


@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_user_constraint_logs_are_not_suppressed(asynchronous):
    ad = MagicMock()
    ad.stopping = False
    ad.loop = asyncio.get_running_loop()
    ad.thread_async = MagicMock()
    logger = stdlib_logging.getLogger(f"test.constraint.{uuid4().hex}.test_app")
    logger.setLevel(stdlib_logging.DEBUG)
    logger.propagate = False
    core_logger = stdlib_logging.getLogger(f"test.constraint.{uuid4().hex}._core")
    core_logger.setLevel(stdlib_logging.DEBUG)
    core_logger.propagate = False
    ad.logging.get_logger.return_value = logger
    ad.threading.logger = core_logger
    handler = LogSubscriptionHandler(ad, "main_log")
    handler.setFormatter(AppNameFormatter("{message}", style="{"))
    logger.addHandler(handler)
    core_logger.addHandler(handler)
    worker = object.__new__(Threading)
    worker.AD = ad
    worker.name = "_threading"
    worker.logger = logger

    def sync_constraint(value):
        core_logger.debug("internal constraint API diagnostic")
        logger.info("application constraint log")
        return True

    async def async_constraint(value):
        core_logger.debug("internal constraint API diagnostic")
        logger.info("application constraint log")
        return True

    app = SimpleNamespace(
        name="test_app",
        constraints=["test_constraint"],
        test_constraint=async_constraint if asynchronous else sync_constraint,
    )
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            ad.executor = executor
            token = log_event_processing.set((stdlib_logging.INFO, stdlib_logging.INFO))
            try:
                assert await worker.check_constraint("test_constraint", "value", app)
            finally:
                log_event_processing.reset(token)
        ad.thread_async.call_async_no_wait.assert_called_once()
        event = ad.thread_async.call_async_no_wait.call_args.args[2]
        assert event["data"]["message"] == "application constraint log"
    finally:
        logger.removeHandler(handler)
        core_logger.removeHandler(handler)
