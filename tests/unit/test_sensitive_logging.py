import asyncio
import functools
import logging
import queue
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientResponseError, ServerDisconnectedError
from appdaemon.adapi import ADAPI
from appdaemon.events import Events
from appdaemon.exceptions import AppCallbackFail, AppDaemonException, EventCallbackFail, NamespaceException, user_exception_block
from appdaemon.plugins.hass.hassapi import Hass
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.plugins.mqtt.mqttplugin import MqttPlugin
from appdaemon.scheduler import Scheduler
from appdaemon.sequences import Sequences
from appdaemon.state import State
from appdaemon.thread_async import ThreadAsync
from appdaemon.threads import Threading
from yarl import URL

pytestmark = [pytest.mark.ci, pytest.mark.unit]


def warnings_and_errors(caplog):
    return "\n".join(record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING)


def hass_plugin():
    plugin = object.__new__(HassPlugin)
    plugin.AD = MagicMock()
    plugin.AD.loop = asyncio.get_running_loop()
    plugin.AD.config.suppress_log_messages = False
    plugin.logger = logging.getLogger("test.sensitive.hass")
    plugin.error = logging.getLogger("test.sensitive.error")
    plugin.config = SimpleNamespace(ha_url=URL("http://homeassistant"), ws_timeout=1)
    plugin.connect_event = asyncio.Event()
    plugin.connect_event.set()
    plugin.update_perf = MagicMock()
    plugin.session = MagicMock()
    plugin.ws = SimpleNamespace(send_json=AsyncMock())
    plugin.id = 0
    plugin._result_futures = {}
    plugin._silent_results = {}
    plugin._request_context = {}
    return plugin


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["get", "post", "delete"])
async def test_http_failure_omits_request_data_and_query(caplog, method):
    plugin = hass_plugin()
    response = MagicMock()
    response.content_length = 0
    error = ClientResponseError(MagicMock(), (), status=400, message="Bad Request")
    response.raise_for_status.side_effect = error
    getattr(plugin.session, method).return_value.__aenter__.return_value = response
    caplog.set_level(logging.DEBUG)

    result = await plugin.http_method(
        method, "/api/states/sensor.door?token=query-secret", code="payload-secret"
    )

    assert result is error
    logged = warnings_and_errors(caplog)
    assert "payload-secret" not in logged
    assert "query-secret" not in logged
    assert method.upper() in logged
    assert "/api/states/sensor.door" in logged
    assert "400" in logged
    assert "payload-secret" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError, ServerDisconnectedError])
async def test_http_connection_failure_omits_query(caplog, error):
    plugin = hass_plugin()
    plugin.session.post.side_effect = error()
    caplog.set_level(logging.DEBUG)
    assert await plugin.http_method("post", "/api/states/sensor.door?token=query-secret") is None
    logged = warnings_and_errors(caplog)
    assert "query-secret" not in logged
    assert "/api/states/sensor.door" in logged


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [False, None])
async def test_websocket_error_omits_service_data_and_returns_response(caplog, success):
    plugin = hass_plugin()
    caplog.set_level(logging.DEBUG)
    task = asyncio.create_task(
        plugin.websocket_send_json(
            type="call_service", domain="lock", service="open", service_data={"code": "ws-secret"}
        )
    )
    await asyncio.sleep(0)
    assert plugin._request_context[1] == {
        "id": 1,
        "type": "call_service",
        "domain": "lock",
        "service": "open",
        "service_data": ["code"],
    }
    response = {
        "id": 1,
        "success": success,
        "error": {"code": "rejected", "message": "Service unavailable"},
    }
    await plugin.receive_result(response)
    result = await task

    assert result["error"] == response["error"]
    assert result["ad_status"] == "OK"
    logged = warnings_and_errors(caplog)
    assert "ws-secret" not in logged
    assert "lock" in logged and "open" in logged
    assert "ws-secret" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("silent", [False, True])
async def test_websocket_timeout_does_not_log_request_payload(caplog, silent):
    plugin = hass_plugin()
    caplog.set_level(logging.DEBUG)
    result = await plugin.websocket_send_json(
        timeout=0.001,
        silent=silent,
        type="call_service",
        domain="lock",
        service="open",
        service_data={"code": "timeout-secret"},
    )
    assert result["ad_status"] == "TIMEOUT"
    logged = warnings_and_errors(caplog)
    assert "timeout-secret" not in logged
    if silent:
        assert not logged
        assert "timeout-secret" not in caplog.text
    else:
        assert "lock" in logged and "open" in logged
        assert "timeout-secret" in caplog.text


@pytest.mark.asyncio
async def test_unmatched_websocket_result_omits_response_payload(caplog):
    plugin = hass_plugin()
    caplog.set_level(logging.DEBUG)
    await plugin.receive_result({"id": 77, "success": True, "result": {"token": "response-secret"}})
    logged = warnings_and_errors(caplog)
    assert "77" in logged
    assert "response-secret" not in logged


@pytest.mark.asyncio
async def test_websocket_context_ignores_non_string_identifiers(caplog):
    plugin = hass_plugin()
    caplog.set_level(logging.WARNING)
    task = asyncio.create_task(
        plugin.websocket_send_json(
            type="call_service",
            domain={"code": "metadata-secret"},
            service=12345,
        )
    )
    await asyncio.sleep(0)
    assert plugin._request_context[1] == {"id": 1, "type": "call_service"}
    await plugin.receive_result(
        {"id": 1, "success": False, "error": {"code": "rejected", "message": "Service unavailable"}}
    )
    await task
    assert "metadata-secret" not in warnings_and_errors(caplog)
    assert "12345" not in warnings_and_errors(caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(("silent", "global_suppression"), [(True, False), (False, True)])
async def test_websocket_error_respects_existing_suppression(caplog, silent, global_suppression):
    plugin = hass_plugin()
    plugin.AD.config.suppress_log_messages = global_suppression
    caplog.set_level(logging.DEBUG)
    task = asyncio.create_task(
        plugin.websocket_send_json(type="call_service", service_data={"code": "silent-secret"}, silent=silent)
    )
    await asyncio.sleep(0)
    await plugin.receive_result(
        {"id": 1, "success": False, "error": {"code": "rejected", "message": "Service unavailable"}}
    )
    result = await task
    assert result["error"]["code"] == "rejected"
    assert not warnings_and_errors(caplog)
    if silent:
        assert "silent-secret" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_type", ["scheduler", "event", "state"])
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_callback_failure_omits_arguments_but_preserves_error(
    tmp_path: Path, caplog, callback_type, asynchronous
):
    ad = MagicMock()
    ad.loop = asyncio.get_running_loop()
    ad.config.internal_function_timeout = 5
    ad.app_dir = tmp_path
    ad.app_management.get_app_instance.return_value = object()
    ad.app_management.objects = {"demo": MagicMock()}
    for subsystem, method in (
        (ad.sched, "sanitize_timer_kwargs"),
        (ad.events, "sanitize_event_kwargs"),
        (ad.state, "sanitize_state_kwargs"),
    ):
        getattr(subsystem, method).side_effect = lambda app, kwargs: kwargs
    threading = object.__new__(Threading)
    threading.AD = ad
    threading.name = "threading"
    threading.logger = logging.getLogger("test.sensitive.thread")
    threading.update_thread_info = AsyncMock()

    def sync_callback(*args, **kwargs):
        raise RuntimeError("callback failed")

    async def async_callback(*args, **kwargs):
        raise RuntimeError("callback failed")

    callback = async_callback if asynchronous else sync_callback
    args = {
        "type": callback_type,
        "function": callback,
        "id": "test",
        "objectid": "object",
        "name": "demo",
        "kwargs": {"message": "callback-kwargs-secret"},
        "event": "test_event",
        "data": {"text": "event-data-secret"},
        "entity": "sensor.test",
        "attribute": "state",
        "old_state": "old-state-secret",
        "new_state": "new-state-secret",
    }
    caplog.set_level(logging.INFO, logger="Error")
    caplog.set_level(logging.DEBUG, logger="Error.demo")
    if asynchronous:
        await threading.async_worker(args)
    else:
        work = queue.Queue()
        work.put(args)
        work.put(None)
        threading.get_q = lambda _: work
        await asyncio.to_thread(threading.worker)

    logged = warnings_and_errors(caplog)
    assert "callback failed" in logged
    assert "demo" in logged
    assert "kwargs: message" in logged
    assert ("attribute: state" in logged) is (callback_type == "state")
    assert ("Event callback failed for 'test_event' from 'demo'" in logged) is (callback_type == "event")
    for secret in ("callback-kwargs-secret", "event-data-secret", "old-state-secret", "new-state-secret"):
        assert secret not in logged
    assert "callback-kwargs-secret" in caplog.text


def assert_only_at_debug(caplog, *details):
    logged = warnings_and_errors(caplog)
    assert "secret" not in logged
    for detail in details:
        assert detail in logged
    assert "secret" in caplog.text


@pytest.fixture
def logger(caplog):
    caplog.set_level(logging.DEBUG)
    return logging.getLogger("test.sensitive")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_", "context"),
    [
        (
            {"type": "call_service", "domain": "lock", "service": "open", "target": {"entity_id": ["lock.front"], "code": "secret", "x": {"y": "secret"}}},
            {"id": 1, "type": "call_service", "domain": "lock", "service": "open", "target": {"entity_id": ["lock.front"], "code": "<str>", "x": ["y"]}},
        ),
        (
            {"type": "config/entity_registry/update", "entity_id": "light.x", "new_entity_id": "light.y", "name": "secret"},
            {"id": 1, "type": "config/entity_registry/update", "entity_id": "light.x", "new_entity_id": "light.y", "name": "<str>"},
        ),
        (
            {"type": "call_service", "target": "secret", "service_data": {"chat_id": "secret"}},
            {"id": 1, "type": "call_service", "target": "<str>", "service_data": ["chat_id"]},
        ),
        (
            {"type": "x", "webhook_id": "secret", "user_id": {"token": "secret"}, "target": {"webhook_id": "secret"}},
            {"id": 1, "type": "x", "webhook_id": "<str>", "user_id": ["token"], "target": {"webhook_id": "<str>"}},
        ),
    ],
)
async def test_websocket_error_identifies_request(caplog, request_, context):
    plugin = hass_plugin()
    caplog.set_level(logging.DEBUG)
    api = MagicMock(namespace="default")
    api.AD.plugins.get_plugin_object.return_value = plugin

    task = asyncio.create_task(Hass.call_ws.__wrapped__(api, **request_))
    await asyncio.sleep(0)
    await plugin.receive_result({"id": 1, "success": False, "error": {"code": "rejected", "message": "Service unavailable"}})
    await task

    assert_only_at_debug(caplog, f"rejected: Service unavailable: request={context}")


@pytest.mark.asyncio
async def test_history_failure_names_entity(caplog):
    plugin = hass_plugin()
    plugin.http_method = AsyncMock(return_value=ClientResponseError(MagicMock(), (), status=400, message="Bad Request"))
    await plugin.get_history("sensor.door")
    assert "Error getting history for 'sensor.door': Bad Request" in warnings_and_errors(caplog)


def test_callback_failure_names_old_style_kwargs():
    exc = AppCallbackFail("demo", functools.partial(print, "secret", {"message": "secret", "__thread_id": "thread-0"}))
    assert str(exc) == "Callback failed for app 'demo'\nkwargs: message"
    assert str(AppCallbackFail("demo", functools.partial(print, "secret"))) == "Callback failed for app 'demo'"


def test_event_callback_signature_advice():
    exc = EventCallbackFail("demo", functools.partial(print), "message")
    exc.__cause__ = TypeError("missing argument")
    assert "Event callbacks should have the following signature:\n  my_callback(self, event_name, data, **kwargs)" in str(exc)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "details"),
    [
        ({"probe/typo": {"code": "secret"}}, ["SequenceStepExecutionFail: Failed to execute step 1: probe/typo", "Unknown namespace 'nope'"]),
        ({"probe/plain": "secret"}, ["Failed to execute sequence", "Bad sequence step definition: ['probe/plain']"]),
        ({"probe": {"code": "secret"}}, ["Error creating inline sequence for 'demo':\nsteps.0.service_call: Value error, not enough values to unpack"]),
        ({"probe/plain": {"loop_step": {"interval": 1, "times": "secret"}}}, ["steps.0.service_call.loop_step.times: Input should be a valid integer"]),
    ],
)
async def test_sequence_failure_omits_step_values(caplog, logger, tmp_path, step, details):
    ad = MagicMock(stopping=False, loop=asyncio.get_running_loop())
    ad.logging.get_child.return_value = ad.logging.get_error.return_value = logger
    ad.services.call_service = AsyncMock(side_effect=NamespaceException("nope"))
    ad.state.remove_entity = AsyncMock()
    ad.state.set_state = AsyncMock()

    try:
        if task := await Sequences(ad).run_sequence("demo", "default", [step]):
            await task
    except AppDaemonException as exc:
        user_exception_block(logger, exc, tmp_path)

    assert_only_at_debug(caplog, *details)


@pytest.mark.asyncio
async def test_get_state_extra_kwargs_are_only_named(caplog, logger):
    api = SimpleNamespace(logger=logger, name="demo", namespace="default", AD=MagicMock())
    api.AD.state.get_state = AsyncMock()

    await ADAPI.get_state.__wrapped__(api, "sensor.door", code="secret")

    assert warnings_and_errors(caplog) == "Extra kwargs passed to get_state, will be ignored: code"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "service", "detail"),
    [
        ("default", "set", "Entity not specified in set service call for namespace 'default', other arguments: ['state']"),
        (None, "add_namespace", "Namespace not specified in add_namespace service call, other arguments: ['state']"),
    ],
)
async def test_state_service_omits_argument_values(caplog, logger, namespace, service, detail):
    state = object.__new__(State)
    state.logger = logger

    await state._state_service(namespace, "state", service, state="secret")

    assert_only_at_debug(caplog, detail)


@pytest.mark.asyncio
async def test_mqtt_publish_failure_omits_payload(caplog, logger):
    plugin = object.__new__(MqttPlugin)
    plugin.AD = MagicMock(loop=asyncio.get_running_loop(), executor=None)
    plugin.logger = logger
    plugin.mqtt_connected = True
    plugin.mqtt_client = SimpleNamespace(publish=lambda *args: (4, 1))
    plugin.config = SimpleNamespace(client_qos=0)

    await plugin.call_plugin_service("mqtt", "mqtt", "publish", {"topic": "door/code", "payload": "secret"})

    assert_only_at_debug(caplog, "Publishing to Topic door/code was not Successful")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "details"),
    [
        ({"event_type": "message", "data": {"text": "secret"}}, ["process_event() for event type 'message'", "RuntimeError: bug"]),
        (
            {"event_type": "state_changed", "data": {"entity_id": "sensor.door", "code": "secret"}},
            ["Malformed 'state_changed' event for entity 'sensor.door', has keys: ['entity_id', 'code']"],
        ),
    ],
)
async def test_event_failure_omits_data(caplog, logger, event, details):
    ad = MagicMock(sched=None, http=None)
    ad.logging.get_child.return_value = logger
    events = Events(ad)
    events.process_event_callbacks = AsyncMock(side_effect=RuntimeError("bug"))

    await events.process_event("default", event)

    assert_only_at_debug(caplog, *details)


@pytest.mark.asyncio
async def test_exec_schedule_failure_omits_arguments(caplog, logger):
    def my_callback(**kwargs): ...

    caplog.set_level(logging.DEBUG, logger="Error.demo")
    sched = object.__new__(Scheduler)
    sched.AD = MagicMock()
    sched.AD.threading.dispatch_worker = AsyncMock(side_effect=RuntimeError("bug"))
    sched.AD.state.remove_entity = AsyncMock()
    sched.logger = logging.getLogger("test.scheduler")
    sched.logger.setLevel(logging.INFO)
    sched.schedule = {"demo": {}}
    args = {"callback": functools.partial(my_callback), "kwargs": {"text": "secret"}, "pin_app": True, "pin_thread": 0, "repeat": False}

    await sched.exec_schedule("demo", args, "uuid")

    assert_only_at_debug(caplog, "exec_schedule() for App: demo", "Callback: my_callback", "RuntimeError: bug")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("item", "detail"),
    [
        ({"function": MagicMock(side_effect=RuntimeError("bug")), "args": ("secret",), "kwargs": {}}, "RuntimeError: bug"),
        ({"unknown": "secret"}, "Unexpected args format: dict"),
    ],
)
async def test_thread_async_failure_omits_arguments(caplog, logger, item, detail):
    ad = MagicMock(stopping=False)
    ad.logging.get_child.return_value = logger
    thread_async = ThreadAsync(ad)
    thread_async.appq.put_nowait(item)
    thread_async.stop()

    await thread_async.loop()

    assert_only_at_debug(caplog, detail)


def test_report_callback_sig_omits_arguments(caplog, logger):
    caplog.set_level(logging.DEBUG, logger="Error.demo")
    threading = object.__new__(Threading)
    threading.AD = MagicMock()
    threading.logger = logger
    threading.log_lock = MagicMock()

    threading.report_callback_sig("demo", "terminate", lambda: None, {"code": "secret"})

    assert_only_at_debug(caplog, "Unexpected error in worker for App demo:")
