"""Tests for the optional OpenTelemetry tracing."""

import subprocess
import sys

import pytest
from appdaemon import tracing
from appdaemon.plugins.hass.trace import context_id_to_trace_id, hass_event_context
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]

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
    assert tracing.setup()
    yield exporter
    tracing._tracer = None


def run_callback(event: dict) -> None:
    args = {"name": "my_app", "type": "event", "event": "test"}
    with hass_event_context(event):
        tracing.carry_context(args)
    with tracing.callback_span(args, run_callback):
        pass


# Turned off


@pytest.mark.parametrize("provider", [trace.ProxyTracerProvider(), trace.NoOpTracerProvider()])
def test_off_without_a_configured_provider(monkeypatch: pytest.MonkeyPatch, provider: trace.TracerProvider) -> None:
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    assert not tracing.setup()
    args = {"name": "my_app", "type": "event"}
    tracing.carry_context(args)
    assert args == {"name": "my_app", "type": "event"}
    shared = tracing.callback_span(args, run_callback)
    assert shared is tracing.service_span("default", "light", "turn_on")
    assert shared is hass_event_context({"context": {"id": CONTEXT_ID}})


def test_off_when_the_sdk_is_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    provider = TracerProvider()
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: provider)
    assert not tracing.setup()


def test_works_without_opentelemetry_installed() -> None:
    code = (
        "import sys; sys.modules['opentelemetry'] = None\n"
        "import appdaemon.threads, appdaemon.services, appdaemon.plugins.hass.hassplugin\n"
        "from appdaemon import tracing\n"
        "assert not tracing.setup()\n"
        "with tracing.service_span('a', 'b', 'c'): pass\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)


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


# Credentials in URLs


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("/api/appdaemon/x?api_password=hunter2", "/api/appdaemon/x?api_password=REDACTED"),
        ("http://h/app/x?a=1&token=abc&b=2", "http://h/app/x?a=1&token=REDACTED&b=2"),
        ("api_password=hunter2&a=1", "api_password=REDACTED&a=1"),
        ("/x?my_token=keep", "/x?my_token=keep"),
    ],
)
def test_credentials_are_redacted_from_urls(spans: InMemorySpanExporter, url: str, expected: str) -> None:
    attributes = dict.fromkeys(tracing._URL_ATTRIBUTES, url)
    trace.get_tracer("http").start_span("GET", attributes=attributes).end()
    assert set(spans.get_finished_spans()[0].attributes.values()) == {expected}
