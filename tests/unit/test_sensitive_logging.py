import asyncio
import logging
import queue
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientResponseError, ServerDisconnectedError
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.threads import Threading
from yarl import URL

pytestmark = [pytest.mark.ci, pytest.mark.unit]


def warnings_and_errors(caplog):
    records = [record for record in caplog.records if record.levelno >= logging.WARNING]
    details = [line for record in records if (block := getattr(record, "error_block", None)) for line in block.lines]
    return "\n".join([record.getMessage() for record in records] + details)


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
    for secret in ("callback-kwargs-secret", "event-data-secret", "old-state-secret", "new-state-secret"):
        assert secret not in logged
    assert "callback-kwargs-secret" in caplog.text
