import asyncio
import json
import logging

import pytest
from appdaemon import tracing
from appdaemon.logging import JSONFormatter, Logging
from opentelemetry import trace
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
            assert callback.attributes["appdaemon.callback.queue_time"] >= 0
            (service,) = (s for s in spans.get_finished_spans() if s.parent and s.parent.span_id == callback.context.span_id)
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
