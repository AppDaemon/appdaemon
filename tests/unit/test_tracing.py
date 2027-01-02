"""Tests for the optional OpenTelemetry tracing."""

import gzip
import logging
import os
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, Mock

import pytest
from appdaemon import tracing
from appdaemon.logging import AppNameFormatter
from appdaemon.models.config.appdaemon import TracingConfig
from appdaemon.plugins.hass.hassplugin import HassPlugin
from appdaemon.plugins.hass.trace import context_id_to_trace_id, hass_event_context
from opentelemetry import context, trace
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from pydantic import ValidationError

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]

LOGGER = logging.getLogger(__name__)
CONTEXT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
CONTEXT_TRACE_ID = 0x01563E3AB5D3D6764C61EFB99302BD5B
TRACE_ID = 0x4BF92F3577B34DA6A3CE929D0E0E4736
TRACEPARENT = f"00-{TRACE_ID:032x}-00f067aa0ba902b7-01"
OTHER_TRACEPARENT = "00-11111111111111111111111111111111-2222222222222222-01"


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    assert tracing.setup(TracingConfig(), LOGGER)
    yield exporter
    tracing._tracer = None


def run_callback(event: dict) -> None:
    args = {"name": "my_app", "type": "event", "event": "test"}
    with hass_event_context(event):
        tracing.carry_context(args)
    with tracing.callback_span(args, run_callback):
        pass


def test_log_fields_are_only_added_in_a_trace(spans: InMemorySpanExporter) -> None:
    assert tracing.log_fields() == {}
    with tracing.service_span("default", "light", "turn_on") as span:
        context = span.get_span_context()
        assert tracing.log_fields() == {"trace_id": f"{context.trace_id:032x}", "span_id": f"{context.span_id:016x}"}


# Turning it on and off


def run_python(code: str, **env: str) -> str:
    """Runs code in its own process, because a process can only set up OpenTelemetry once."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("OTEL_")} | env
    header = "import logging, sys\nfrom appdaemon.models.config.appdaemon import TracingConfig\nfrom appdaemon import tracing\nlogger = logging.getLogger()\n"
    result = subprocess.run([sys.executable, "-c", header + code], check=False, capture_output=True, text=True, timeout=60, env=env)
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


@pytest.mark.parametrize("config", [None, TracingConfig(enabled=False)])
def test_off_by_config(config: TracingConfig | None) -> None:
    assert not tracing.setup(config, LOGGER)
    args = {"name": "my_app", "type": "event"}
    tracing.carry_context(args)
    assert args == {"name": "my_app", "type": "event"}
    shared = tracing.callback_span(args, run_callback)
    assert shared is tracing.service_span("default", "light", "turn_on")
    assert shared is hass_event_context({"context": {"id": CONTEXT_ID}})


def test_opentelemetry_is_not_imported_when_off() -> None:
    run_python(
        "import appdaemon.appdaemon, appdaemon.plugins.hass.hassplugin\n"
        "assert not tracing.setup(None, logger)\n"
        "assert 'opentelemetry' not in sys.modules\n"
    )


def test_missing_packages_are_reported_and_leave_tracing_off() -> None:
    output = run_python("sys.modules['opentelemetry'] = None\nassert not tracing.setup(TracingConfig(), logger)\n")
    assert 'pip install "appdaemon[otel]"' in output


def test_off_when_the_sdk_is_disabled() -> None:
    run_python("assert not tracing.setup(TracingConfig(), logger)\n", OTEL_SDK_DISABLED="true")


@pytest.mark.parametrize(
    ("endpoint", "env", "expected_url", "expected_name"),
    [
        (None, {}, "http://localhost:4318/v1/traces", "appdaemon"),
        ("http://tempo:4318/", {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://env:1"}, "http://tempo:4318/v1/traces", "appdaemon"),
        (None, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://env:1", "OTEL_SERVICE_NAME": "ad"}, "http://env:1/v1/traces", "ad"),
    ],
)
def test_exporter_uses_the_config_and_then_the_environment(
    endpoint: str | None, env: dict[str, str], expected_url: str, expected_name: str
) -> None:
    output = run_python(
        "from opentelemetry.exporter.otlp.proto.http import trace_exporter\n"
        "from opentelemetry import trace\n"
        "made = []\n"
        "class Exporter(trace_exporter.OTLPSpanExporter):\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        super().__init__(*args, **kwargs); made.append(self)\n"
        "trace_exporter.OTLPSpanExporter = Exporter\n"
        f"assert tracing.setup(TracingConfig(endpoint={endpoint!r}), logger)\n"
        "print(made[0]._endpoint, trace.get_tracer_provider().resource.attributes['service.name'])\n",
        **env,
    )
    assert output.split() == [expected_url, expected_name]


def test_logs_go_to_the_same_receiver() -> None:
    output = run_python(
        "from opentelemetry.exporter.otlp.proto.http import log_exporter\n"
        "made = []\n"
        "class Exporter(log_exporter.OTLPLogExporter):\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        super().__init__(*args, **kwargs); made.append(self)\n"
        "log_exporter.OTLPLogExporter = Exporter\n"
        "assert tracing.setup(TracingConfig(endpoint='http://tempo:4318/', logs=True), logger)\n"
        "print(made[0]._endpoint, tracing.log_handler().provider.resource.attributes['service.name'])\n"
    )
    assert output.split() == ["http://tempo:4318/v1/logs", "appdaemon"]


def test_unknown_options_are_rejected() -> None:
    with pytest.raises(ValidationError):
        TracingConfig(unknown_option=True)


# Home Assistant events


def test_context_id_becomes_the_trace_id(spans: InMemorySpanExporter) -> None:
    event = {"data": {}, "context": {"id": CONTEXT_ID, "parent_id": "other", "user_id": "someone"}}
    run_callback(event)
    run_callback(event)
    first, second = spans.get_finished_spans()
    assert first.context.trace_id == second.context.trace_id == CONTEXT_TRACE_ID
    assert first.attributes["homeassistant.context.id"] == CONTEXT_ID
    assert first.attributes["homeassistant.context.parent_id"] == "other"
    assert "someone" not in first.attributes.values()


@pytest.mark.parametrize(
    "event",
    [
        {"data": {}, "context": {"id": CONTEXT_ID, "traceparent": TRACEPARENT}},
        {"data": {"traceparent": TRACEPARENT}, "context": {"id": CONTEXT_ID}},
        {"data": {"traceparent": OTHER_TRACEPARENT}, "context": {"id": CONTEXT_ID, "traceparent": TRACEPARENT}},
        {"data": {"traceparent": TRACEPARENT}, "context": {"id": CONTEXT_ID, "traceparent": "garbage"}},
    ],
)
def test_traceparent_is_preferred_over_the_context_id(spans: InMemorySpanExporter, event: dict) -> None:
    run_callback(event)
    (span,) = spans.get_finished_spans()
    assert span.context.trace_id == TRACE_ID
    assert span.parent.span_id == 0x00F067AA0BA902B7


@pytest.mark.parametrize("traceparent", ["", "garbage", 5, None, ["x"], "00-" + "0" * 32 + "-" + "0" * 16 + "-01"])
def test_invalid_traceparent_falls_back_to_the_context_id(spans: InMemorySpanExporter, traceparent) -> None:
    run_callback({"data": {"traceparent": traceparent}, "context": {"id": CONTEXT_ID, "traceparent": traceparent}})
    assert spans.get_finished_spans()[0].context.trace_id == CONTEXT_TRACE_ID


@pytest.mark.parametrize("context", [None, {}, {"id": None}, {"id": "123"}, {"id": 5}, "text"])
def test_unusable_context_starts_a_new_trace(spans: InMemorySpanExporter, context) -> None:
    run_callback({"data": {}, "context": context})
    (span,) = spans.get_finished_spans()
    assert span.parent is None


@pytest.mark.parametrize("context_id", ["0" * 26, "Z" * 26, "U" * 26, "I" * 26, "é" * 26])
def test_context_ids_that_are_not_a_valid_trace_id(context_id: str) -> None:
    assert context_id_to_trace_id(context_id) is None


# Service calls that Home Assistant doesn't carry out


@pytest.mark.parametrize(
    ("result", "reason"),
    [
        ({"success": False, "error": {"code": "not_found", "message": "Action light.nope not found"}, "ad_status": "OK"}, "Action light.nope not found"),
        ({"success": False, "ad_status": "TIMEOUT"}, "Home Assistant didn't respond in time"),
        ({"success": False, "ad_status": "TERMINATING"}, "Cancelled before Home Assistant responded"),
        (None, "Not connected to Home Assistant"),
        ({"success": True, "ad_status": "OK"}, None),
    ],
)
@pytest.mark.asyncio
async def test_failed_service_calls_are_marked(spans: InMemorySpanExporter, result: dict | None, reason: str | None) -> None:
    plugin = Mock(namespace="default", services={}, websocket_send_json=AsyncMock(return_value=result))
    with tracing.service_span("default", "light", "nope"):
        assert await HassPlugin.call_plugin_service(plugin, "default", "light", "nope") is result
    (span,) = spans.get_finished_spans()
    assert span.status.description == reason
    assert (span.status.status_code is StatusCode.ERROR) == (reason is not None)


# Sent logs


def test_sent_logs_include_the_level_and_exception() -> None:
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    handler = tracing.LogHandler(provider)
    handler.setFormatter(AppNameFormatter(fmt="{message}", style="{"))
    try:
        raise ValueError("broken")
    except ValueError:
        handler.handle(logging.LogRecord("Error.my_app", logging.ERROR, __file__, 1, "Failed: %s", ("x",), sys.exc_info()))
    handler.handle(logging.LogRecord("AppDaemon._events", logging.WARNING, __file__, 1, "100%", (), None))

    error, warning = (r.log_record for r in exporter.get_finished_logs())
    assert (error.body, error.severity_number, error.attributes["appdaemon.app"]) == ("Failed: x", SeverityNumber.ERROR, "my_app")
    assert (error.attributes["exception.type"], error.attributes["exception.message"]) == ("ValueError", "broken")
    assert "Traceback" in error.attributes["exception.stacktrace"]
    assert (warning.body, warning.severity_number) == ("100%", SeverityNumber.WARN)
    assert warning.attributes == {"appdaemon.app": "AppDaemon"}


# Context


def test_callbacks_clean_up_and_do_not_pass_on_what_describes_them(spans: InMemorySpanExporter) -> None:
    before = context.get_current()
    with tracing.initialize_span("my_app"):
        set_by = tracing.current_span()
        args = {"name": "my_app", "type": "event"}
        tracing.carry_context(args)
        with tracing.callback_span(args, run_callback):
            assert tracing.task_context() is tracing._OFF  # Not starting an app any more

    timer, triggered = {"name": "timer", "type": "scheduler"}, {"name": "triggered", "type": "event"}
    with tracing.timer_context(set_by):
        tracing.carry_context(timer)
    with pytest.raises(ValueError), tracing.callback_span(timer, run_callback):
        tracing.carry_context(triggered)
        raise ValueError
    assert context.get_current() == before
    with tracing.callback_span(triggered, run_callback):
        pass
    links = {span.name: [link.context for link in span.links] for span in spans.get_finished_spans()}
    assert links["timer.run_callback"] == [set_by]
    assert links["triggered.run_callback"] == []


# Settings


@pytest.mark.parametrize(("ratio", "expected"), [("0", False), ("1", True)])
def test_sampling_applies_to_home_assistant_events(ratio: str, expected: bool) -> None:
    output = run_python(
        "from appdaemon.plugins.hass.trace import hass_event_context\n"
        "assert tracing.setup(TracingConfig(endpoint='http://localhost:1'), logger)\n"
        f"with hass_event_context({{'context': {{'id': '{CONTEXT_ID}'}}}}), tracing.service_span('a', 'b', 'c') as span:\n"
        "    print(span.is_recording())\n"
        "tracing._providers.clear()\n",
        OTEL_TRACES_SAMPLER="parentbased_traceidratio",
        OTEL_TRACES_SAMPLER_ARG=ratio,
    )
    assert output.split() == [str(expected)]


@pytest.mark.parametrize("name", ["OTEL_BSP_MAX_EXPORT_BATCH_SIZE", "OTEL_BLRP_MAX_EXPORT_BATCH_SIZE"])
def test_invalid_settings_are_reported_and_leave_tracing_off(name: str) -> None:
    output = run_python(
        "import requests\n"
        "from opentelemetry import trace\n"
        "send = requests.Session.send\n"
        "assert not tracing.setup(TracingConfig(logs=True), logger)\n"
        "assert isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider)\n"
        "assert requests.Session.send is send\n",
        **{name: "5000"},
    )
    assert "Tracing is off because it couldn't be set up" in output


def test_exit_does_not_wait_long_for_a_receiver_that_never_answers() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        output = run_python(
            "import atexit, time\n"
            "atexit.register(lambda: print(time.monotonic() - start))\n"  # Runs last
            f"assert tracing.setup(TracingConfig(endpoint='http://127.0.0.1:{server.getsockname()[1]}', logs=True), logger)\n"
            "logger.addHandler(tracing.log_handler())\n"
            "tracing.log_handler().setFormatter(__import__('appdaemon.logging').logging.AppNameFormatter('{message}', style='{'))\n"
            "logger.error('hello')\n"
            "with tracing.service_span('a', 'b', 'c'): pass\n"
            "tracing.SHUTDOWN_TIMEOUT = 1\n"
            "start = time.monotonic()\n"
        )
    assert 0.5 < float(output.split()[-1]) < 3


def test_nothing_is_sent_if_only_part_of_http_can_be_traced(receiver: tuple[int, list[tuple[str, bytes]]]) -> None:
    port, received = receiver
    output = run_python(
        "import asyncio, aiohttp\n"
        "from opentelemetry.instrumentation.requests import RequestsInstrumentor\n"
        "def fail(*args, **kwargs):\n"
        "    raise RuntimeError('broken')\n"
        "RequestsInstrumentor.instrument = fail\n"
        f"assert not tracing.setup(TracingConfig(endpoint='http://127.0.0.1:{port}'), logger)\n"
        "async def main():\n"
        "    async with aiohttp.ClientSession() as session:\n"
        "        try:\n"
        "            await session.get('http://127.0.0.1:1/')\n"
        "        except aiohttp.ClientError:\n"
        "            pass\n"
        "    await asyncio.sleep(1)\n"
        "asyncio.run(main())\n",
        OTEL_BSP_SCHEDULE_DELAY="100",
    )
    assert "couldn't be set up: broken" in output
    assert received == []


def test_removing_credentials_keeps_the_rest_of_a_span(spans: InMemorySpanExporter) -> None:
    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("parent") as parent:
        link = trace.Link(parent.get_span_context(), {"a": 1})
        with tracer.start_as_current_span("child", kind=trace.SpanKind.CLIENT, links=[link], attributes={"b": "c"}) as child:
            child.add_event("event", {"d": 2})
            child.set_status(StatusCode.ERROR, "failed")
    for span in spans.get_finished_spans():
        assert encode_spans([tracing._redact_span(span)]) == encode_spans([span])


class Receiver(BaseHTTPRequestHandler):
    received: list[tuple[str, bytes]]

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.received.append((self.path, gzip.decompress(body) if self.headers.get("Content-Encoding") == "gzip" else body))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


@pytest.fixture
def receiver():
    handler = type("Handler", (Receiver,), {"received": []})
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server.server_port, handler.received
        server.shutdown()


# Credentials in URLs


def test_sent_at_exit_without_the_credentials_in_failed_requests(receiver: tuple[int, list[tuple[str, bytes]]]) -> None:
    port, received = receiver
    run_python(
        "import requests\n"
        "from appdaemon.logging import AppNameFormatter\n"
        f"assert tracing.setup(TracingConfig(endpoint='http://127.0.0.1:{port}', logs=True), logger)\n"
        "tracing.log_handler().setFormatter(AppNameFormatter('{message}', style='{'))\n"
        "logger.addHandler(tracing.log_handler())\n"
        "try:\n"
        "    with tracing.service_span('default', 'weather', 'get'):\n"
        "        requests.get('http://127.0.0.1:1/some/path?api_password=hunter2&token=hunter2')\n"
        "except requests.ConnectionError as e:\n"
        "    logger.error('Failed: %s', e)\n"
    )
    assert sorted(path for path, _ in received) == ["/v1/logs", "/v1/traces"]
    for _, body in received:
        assert b"/some/path?api_password=REDACTED" in body
        assert b"hunter2" not in body


def test_credentials_are_redacted_from_logs_and_errors(spans: InMemorySpanExporter) -> None:
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    handler = tracing.LogHandler(provider)
    handler.setFormatter(AppNameFormatter(fmt="{message}", style="{"))
    request = '"GET /api/appdaemon/hello?api_password=hunter2&key=1&token=hunter2 HTTP/1.1" 200'
    with tracing.service_span("a", "b", "c"):
        try:
            raise ValueError(request)
        except ValueError as e:
            tracing.record_error(e)
            handler.handle(logging.LogRecord("Access", logging.INFO, __file__, 1, request, (), sys.exc_info()))

    record = exporter.get_finished_logs()[0].log_record
    assert record.body == '"GET /api/appdaemon/hello?api_password=REDACTED&key=1&token=REDACTED HTTP/1.1" 200'
    assert "hunter2" not in str(record.attributes)
    (span,) = spans.get_finished_spans()
    assert len(span.events) == 1
    assert "REDACTED" in span.status.description
    assert "hunter2" not in span.to_json()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("/api/appdaemon/x?api_password=hunter2", "/api/appdaemon/x?api_password=REDACTED"),
        ("http://h/app/x?a=1&token=abc&b=2", "http://h/app/x?a=1&token=REDACTED&b=2"),
        ("api_password=hunter2&a=1", "api_password=REDACTED&a=1"),
        ("/x?token=a'b\"c&d=1", "/x?token=REDACTED&d=1"),
        ("/x?api%5Fpassword=hunter2", "/x?api%5Fpassword=REDACTED"),
        ("/x?next=/y?token=hunter2", "/x?next=/y?token=REDACTED"),
        ("/x?my_token=keep", "/x?my_token=keep"),
        ("/x?my_token=keep", "/x?my_token=keep"),
    ],
)
def test_credentials_are_redacted_from_urls(spans: InMemorySpanExporter, url: str, expected: str) -> None:
    attributes = dict.fromkeys(tracing._URL_ATTRIBUTES, url)
    trace.get_tracer("http").start_span("GET", attributes=attributes).end()
    assert set(spans.get_finished_spans()[0].attributes.values()) == {expected}
