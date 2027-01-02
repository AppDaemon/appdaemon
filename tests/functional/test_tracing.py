import asyncio
import functools
import json
import logging
from unittest.mock import Mock

import pytest
from appdaemon import tracing
from appdaemon.logging import JSONFormatter, Logging
from appdaemon.models.config.sequence import SequenceConfig
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.plugins.hass.utils import hass_check
from opentelemetry import logs, trace
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from tests.conftest import ConfiguredAppDaemonFunc

APP_NAME = "tracing_test_app"
APP_CFGS = {APP_NAME: {"module": "tracing_test_app", "class": "TracingTestApp"}}

pytestmark = [
    pytest.mark.ci,
    pytest.mark.functional,
    pytest.mark.asyncio(loop_scope="session"),
]


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    yield exporter
    tracing._tracer = None


@pytest.fixture
def sent_logs(monkeypatch: pytest.MonkeyPatch, logging_obj: Logging):
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    monkeypatch.setattr(logs, "get_logger_provider", lambda: provider)
    yield exporter
    for log in logging_obj.config.values():
        log["logger"].removeHandler(tracing._log_handler)
    tracing._log_handler = None


async def wait_for_span(exporter: InMemorySpanExporter, name: str):
    async with asyncio.timeout(10):
        while True:
            if found := [s for s in exporter.get_finished_spans() if s.name == name]:
                return found[0]
            await asyncio.sleep(0.01)


async def test_callbacks_and_their_service_calls_join_the_trace_of_the_event(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter
) -> None:
    async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        with trace.get_tracer("test").start_as_current_span("request") as request:
            await ad.events.process_event("default", {"event_type": "trace_me", "data": {}})

        for function in ("sync_callback", "async_callback"):
            callback = await wait_for_span(spans, f"{APP_NAME}.{function}")
            assert callback.parent.span_id == request.get_span_context().span_id
            assert callback.attributes["appdaemon.event"] == "trace_me"
            assert callback.attributes["appdaemon.app"] == APP_NAME
            assert callback.attributes["appdaemon.callback.queue_time"] >= 0
            children = [s for s in spans.get_finished_spans() if s.parent and s.parent.span_id == callback.context.span_id]
            (service,) = (s for s in children if s.name.startswith("service"))
            assert service.name == "service tracing/work"
            assert service.context.trace_id == request.get_span_context().trace_id
            assert "hunter2" not in str(service.to_json())


async def test_failed_callback_marks_its_span_and_does_not_leak_its_trace(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter
) -> None:
    async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        await ad.events.process_event("default", {"event_type": "fail_me", "data": {}})
        failed = await wait_for_span(spans, f"{APP_NAME}.failing_callback")
        assert failed.status.status_code is StatusCode.ERROR
        assert failed.parent is None

        # Runs in the same worker thread
        await ad.events.process_event("default", {"event_type": "trace_me", "data": {}})
        following = await wait_for_span(spans, f"{APP_NAME}.sync_callback")
        assert following.parent is None
        assert following.context.trace_id != failed.context.trace_id


@pytest.mark.parametrize("function", ["failing_callback", "async_failing_callback"])
async def test_error_logs_have_the_ids_of_the_failed_callback(
    configured_appdaemon: ConfiguredAppDaemonFunc, logging_obj: Logging, spans: InMemorySpanExporter, function: str
) -> None:
    lines = []

    class Handler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(json.loads(self.format(record)))

    handler = Handler()
    handler.setFormatter(JSONFormatter(now=logging_obj.current_time))
    logging_obj.get_error().addHandler(handler)
    try:
        async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
            await ad.utility.app_update_event.wait()
            await ad.events.process_event("default", {"event_type": "fail_me", "data": {}})
            span = await wait_for_span(spans, f"{APP_NAME}.{function}")
    finally:
        logging_obj.get_error().removeHandler(handler)

    assert span.status.status_code is StatusCode.ERROR
    assert [e.attributes["exception.type"] for e in span.events] == ["ValueError"]
    ids = {"trace_id": f"{span.context.trace_id:032x}", "span_id": f"{span.context.span_id:016x}"}
    messages = [line["message"] for line in lines if ids.items() <= line.items()]
    assert any("ValueError: broken app" in message for message in messages)


async def test_sent_logs_have_the_app_and_trace(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter, sent_logs: InMemoryLogRecordExporter
) -> None:
    app_cfgs = {APP_NAME: APP_CFGS[APP_NAME] | {"message": "hello from the app"}}
    async with configured_appdaemon(app_cfgs=app_cfgs, extra_ad_cfg={"tracing": {"enabled": True, "logs": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        await ad.events.process_event("default", {"event_type": "fail_me", "data": {}})
        failed = await wait_for_span(spans, f"{APP_NAME}.failing_callback")
        started = await wait_for_span(spans, f"{APP_NAME}.initialize")

    records = [r.log_record for r in sent_logs.get_finished_logs()]
    (message,) = (r for r in records if r.body == "hello from the app")
    assert message.attributes["appdaemon.app"] == APP_NAME
    assert (message.trace_id, message.span_id) == (started.context.trace_id, started.context.span_id)
    errors = [r for r in records if r.severity_text == "ERROR" and r.span_id == failed.context.span_id]
    assert any("ValueError: broken app" in r.body for r in errors)


async def test_logs_are_not_sent_by_default(configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter) -> None:
    async with configured_appdaemon(extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        assert tracing.log_handler() is None


async def test_failed_initialize_is_traced(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter, sent_logs: InMemoryLogRecordExporter
) -> None:
    app_cfgs = {APP_NAME: APP_CFGS[APP_NAME] | {"fail": True}}
    async with configured_appdaemon(app_cfgs=app_cfgs, extra_ad_cfg={"tracing": {"enabled": True, "logs": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        span = await wait_for_span(spans, f"{APP_NAME}.initialize")
    assert span.status.status_code is StatusCode.ERROR
    assert [e.attributes["exception.message"] for e in span.events] == ["broken initialize"]
    errors = [r.log_record for r in sent_logs.get_finished_logs() if r.log_record.severity_text == "ERROR"]
    assert any("broken initialize" in r.body and r.span_id == span.context.span_id for r in errors)


async def test_app_with_a_failed_dependency_has_a_failed_span(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter
) -> None:
    app_cfgs = {"broken": APP_CFGS[APP_NAME] | {"fail": True}, APP_NAME: APP_CFGS[APP_NAME] | {"dependencies": ["broken"]}}
    async with configured_appdaemon(app_cfgs=app_cfgs, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        span = await wait_for_span(spans, f"{APP_NAME}.initialize")
    assert span.status.status_code is StatusCode.ERROR


async def test_restarting_an_app_is_traced(configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter) -> None:
    async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        spans.clear()
        await ad.app_management.restart_app(APP_NAME)
        await wait_for_span(spans, f"{APP_NAME}.initialize")
        await ad.app_management.create_app("created", **APP_CFGS[APP_NAME], write_app_file=False)
        await wait_for_span(spans, "created.initialize")


async def test_tasks_created_at_startup_have_their_own_trace(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter
) -> None:
    app_cfgs = {APP_NAME: APP_CFGS[APP_NAME] | {"task": True}}
    async with configured_appdaemon(app_cfgs=app_cfgs, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        service = await wait_for_span(spans, "service tracing/work")
        started = await wait_for_span(spans, f"{APP_NAME}.initialize")
    assert service.parent is None
    assert service.context.trace_id != started.context.trace_id


async def test_home_assistant_events_give_callbacks_their_trace(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter
) -> None:
    async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        plugin = Mock(namespace="default", AD=ad)
        event = {"event_type": "trace_me", "data": {}, "context": {"id": "01ARZ3NDEKTSV4RRFFQ69G5FAV"}}
        await HassPlugin.receive_event.__wrapped__(plugin, event)
        callback = await wait_for_span(spans, f"{APP_NAME}.async_callback")
        triggered = await wait_for_span(spans, f"{APP_NAME}.another_callback")
    assert callback.context.trace_id == triggered.context.trace_id == 0x01563E3AB5D3D6764C61EFB99302BD5B
    # Only the first callback was triggered by Home Assistant
    assert "homeassistant.context.id" in callback.attributes
    assert "homeassistant.context.id" not in triggered.attributes


async def test_service_calls_while_disconnected_are_marked(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter
) -> None:
    async with configured_appdaemon(extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        plugin = Mock(spec=HassPlugin, connect_event=asyncio.Event(), logger=logging.getLogger(__name__))

        @hass_check
        async def turn_on(self, *args, **kwargs):
            raise AssertionError("not connected")

        async def call_plugin(*args, **kwargs):
            await ad.services.call_service("default", "light", "turn_on", {})

        ad.services.register_service("default", "light", "turn_on", functools.partial(turn_on, plugin), __async=True)
        ad.services.register_service("default", "test", "outer", call_plugin)
        await ad.services.call_service("default", "test", "outer", {})
        service = await wait_for_span(spans, "service light/turn_on")
        outer = await wait_for_span(spans, "service test/outer")
    assert service.status.description == "Not connected to Home Assistant"
    assert outer.status.status_code is StatusCode.UNSET


async def test_repeating_timers_have_no_link(configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter) -> None:
    app_cfgs = {APP_NAME: APP_CFGS[APP_NAME] | {"repeat": True}}
    async with configured_appdaemon(app_cfgs=app_cfgs, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        timer = await wait_for_span(spans, f"{APP_NAME}.timer_callback")
    assert timer.parent is None
    assert not timer.links


async def test_failed_sequence_does_not_include_service_data(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter
) -> None:
    async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        steps = [{"tracing/missing": {"code": "hunter2"}}]
        await ad.events.process_event("default", {"event_type": "start_sequence", "data": {"sequence": steps}})
        run = await wait_for_span(spans, "inline sequence")
    assert run.status.status_code is StatusCode.ERROR
    assert "tracing/missing" in run.status.description
    assert "hunter2" not in run.to_json()


@pytest.mark.parametrize("reset", [False, True])
async def test_timer_is_linked_to_the_callback_that_set_it(
    configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter, reset: bool
) -> None:
    async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        await ad.events.process_event("default", {"event_type": "set_timer", "data": {"reset": reset}})
        setter = await wait_for_span(spans, f"{APP_NAME}.set_timer")
        timer = await wait_for_span(spans, f"{APP_NAME}.timer_callback")
    assert timer.parent is None
    assert timer.context.trace_id != setter.context.trace_id
    assert [link.context.span_id for link in timer.links] == [setter.context.span_id]


@pytest.mark.parametrize("loop", [False, True])
async def test_sequence_is_traced(configured_appdaemon: ConfiguredAppDaemonFunc, spans: InMemorySpanExporter, loop: bool) -> None:
    async with configured_appdaemon(app_cfgs=APP_CFGS, extra_ad_cfg={"tracing": {"enabled": True}}) as (ad, _):
        await ad.utility.app_update_event.wait()
        steps = [{"tracing/work": {}}, {"sleep": 0.05}]
        ad.app_management.app_config.root["sequence"] = SequenceConfig.model_validate({"hall": {"steps": steps, "loop": loop}})
        await ad.events.process_event("default", {"event_type": "start_sequence", "data": {"sequence": "sequence.hall"}})
        starter = await wait_for_span(spans, f"{APP_NAME}.start_sequence")
        run = await wait_for_span(spans, "sequence.hall")
        await ad.sequences.cancel_sequence("hall")

    (service,) = (s for s in spans.get_finished_spans() if s.parent and s.parent.span_id == run.context.span_id)
    assert service.name == "service tracing/work"
    if loop:
        assert run.parent is None
        assert [link.context.span_id for link in run.links] == [starter.context.span_id]
    else:
        assert run.parent.span_id == starter.context.span_id


async def test_setup_runs_when_messages_can_be_logged(
    configured_appdaemon: ConfiguredAppDaemonFunc, logging_obj: Logging, monkeypatch: pytest.MonkeyPatch
) -> None:
    times = []

    def setup(config, logger) -> bool:
        times.append(logging_obj.current_time())  # Used to format every message
        return False

    monkeypatch.setattr(tracing, "setup", setup)
    async with configured_appdaemon() as (ad, _):
        await ad.utility.app_update_event.wait()
        assert len(times) == 1
