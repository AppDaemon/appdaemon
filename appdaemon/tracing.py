"""Optional OpenTelemetry tracing of callbacks and service calls.

When it's off, OpenTelemetry isn't imported and every function returns immediately.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from hashlib import sha256
from time import monotonic
from typing import TYPE_CHECKING, Any

from .version import __version__

if TYPE_CHECKING:
    from logging import Logger

    from opentelemetry.trace import Tracer

    from .models.config.appdaemon import TracingConfig

TRACE_CONTEXT_KEY = "_appdaemon_trace_context"
"""Callback arg with the trace context and the time the callback was queued"""
ORIGIN_ATTRIBUTES_KEY = "appdaemon-origin-attributes"
"""Trace context value with attributes that describe where an event came from"""

_OFF: AbstractContextManager[None] = nullcontext()
_SECRET_PARAMS = re.compile(r"(?<![^?&])(api_password|token)=[^&#]*")
_URL_ATTRIBUTES = ("http.target", "http.url", "url.query", "url.full")

_tracer: Tracer | None = None
_redacted_provider: Any = None


def setup(config: TracingConfig | None, logger: Logger) -> bool:
    """Turns tracing on or off, and returns whether it's on."""
    global _tracer
    _tracer = None
    if config is None or not config.enabled:
        return False

    try:
        from opentelemetry import trace

        provider = trace.get_tracer_provider()
        if isinstance(provider, trace.ProxyTracerProvider):
            provider = _create_provider(config)
    except ImportError as e:
        logger.error('Tracing is off because a package is missing (%s). Install it with: pip install "appdaemon[otel]"', e.name)
        return False

    tracer = provider.get_tracer("appdaemon", __version__)
    if isinstance(tracer, trace.NoOpTracer):  # OTEL_SDK_DISABLED
        return False

    _redact_urls(provider)
    _tracer = tracer
    return True


def _create_provider(config: TracingConfig) -> Any:
    """Sets up exporting and HTTP instrumentation for the whole process."""
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
    from opentelemetry.instrumentation.aiohttp_server import AioHttpServerInstrumentor
    from opentelemetry.instrumentation.requests import RequestsInstrumentor
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    resource = Resource.create()
    if str(resource.attributes.get(SERVICE_NAME, "unknown_service")).startswith("unknown_service"):
        resource = resource.merge(Resource({SERVICE_NAME: "appdaemon"}))

    # The exporter doesn't add the path itself when given an endpoint
    endpoint = f"{config.endpoint.rstrip('/')}/v1/traces" if config.endpoint else None
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    trace.set_tracer_provider(provider)

    # Skip frequent health checks and long-lived streams
    os.environ.setdefault("OTEL_PYTHON_AIOHTTP_SERVER_EXCLUDED_URLS", "/livez$,/readyz$,/stream$")
    for instrumentor in (AioHttpServerInstrumentor, AioHttpClientInstrumentor, RequestsInstrumentor):
        instrumentor().instrument(tracer_provider=provider)
    return provider


def enabled() -> bool:
    return _tracer is not None


def _redact_urls(provider: Any) -> None:
    """Removes AppDaemon's credentials from the URLs in spans."""
    global _redacted_provider
    if provider is _redacted_provider or not hasattr(provider, "add_span_processor"):
        return

    from opentelemetry.sdk.trace import SpanProcessor

    class RedactURLs(SpanProcessor):
        def on_start(self, span, parent_context=None) -> None:
            for name in _URL_ATTRIBUTES:
                value = (span.attributes or {}).get(name)
                if isinstance(value, str) and "=" in value:
                    span.set_attribute(name, _SECRET_PARAMS.sub(r"\1=REDACTED", value))

    provider.add_span_processor(RedactURLs())
    _redacted_provider = provider


def carry_context(args: dict[str, Any]) -> None:
    """Stores the trace context in the callback args, because it's lost in the queue otherwise."""
    if _tracer is None:
        return
    from opentelemetry import context

    args[TRACE_CONTEXT_KEY] = (context.get_current(), monotonic())


def callback_span(args: dict[str, Any], func: Callable) -> AbstractContextManager[Any]:
    """Span for a callback, in the trace stored by :py:func:`carry_context`."""
    if _tracer is None:
        return _OFF

    function = getattr(func, "__name__", type(func).__name__)
    parent, queued = args.get(TRACE_CONTEXT_KEY, (None, None))
    attributes = {
        "appdaemon.app": args["name"],
        "appdaemon.callback.function": function,
        "appdaemon.callback.type": args["type"],
    }
    if queued is not None:
        attributes["appdaemon.callback.queue_time"] = monotonic() - queued
    for key in ("entity", "event"):
        if isinstance(value := args.get(key), str):
            attributes[f"appdaemon.{key}"] = value
    if parent is not None:
        attributes.update(parent.get(ORIGIN_ATTRIBUTES_KEY, {}))
    return _tracer.start_as_current_span(f"{args['name']}.{function}", context=parent, attributes=attributes)


def record_error(error: Exception) -> None:
    """Marks the current span as failed, for an error that's handled inside it."""
    if _tracer is None:
        return
    from opentelemetry import trace

    span = trace.get_current_span()
    span.record_exception(error)
    span.set_status(trace.StatusCode.ERROR, f"{type(error).__name__}: {error}")


def log_fields() -> dict[str, str]:
    """IDs of the current trace and span, for the JSON logs."""
    if _tracer is None:
        return {}
    from opentelemetry import trace

    span = trace.get_current_span().get_span_context()
    if not span.is_valid:
        return {}
    return {"trace_id": trace.format_trace_id(span.trace_id), "span_id": trace.format_span_id(span.span_id)}


def service_span(namespace: str, domain: str, service: str) -> AbstractContextManager[Any]:
    """Span for a service call, without its data."""
    if _tracer is None:
        return _OFF
    return _tracer.start_as_current_span(
        f"service {domain}/{service}",
        attributes={
            "appdaemon.namespace": namespace,
            "appdaemon.service.domain": domain,
            "appdaemon.service.name": service,
        },
    )


@contextmanager
def _use_context(ctx: Any):
    from opentelemetry import context

    token = context.attach(ctx)
    try:
        yield
    finally:
        context.detach(token)


def event_context(
    *carriers: Any,
    trace_id: int | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> AbstractContextManager[None]:
    """Trace context for an event from another system.

    Args:
        *carriers: Mappings to look for a ``traceparent`` in, in order.
        trace_id: Used if there's no valid ``traceparent``.
        attributes: Added to the spans of the event's callbacks.
    """
    if _tracer is None:
        return _OFF

    from opentelemetry import context, trace
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    ctx = context.Context()
    for carrier in carriers:
        if not isinstance(carrier, Mapping):
            continue
        headers = {k: v for k in ("traceparent", "tracestate") if isinstance(v := carrier.get(k), str)}
        found = TraceContextTextMapPropagator().extract(headers, context=ctx)
        if trace.get_current_span(found).get_span_context().is_valid:
            ctx = found
            break
    else:
        if trace_id:
            # Joining a trace takes a parent span, so make up an ID for one
            span_id = int.from_bytes(sha256(trace_id.to_bytes(16, "big")).digest()[:8], "big")
            parent = trace.SpanContext(trace_id, span_id, is_remote=True, trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED))
            ctx = trace.set_span_in_context(trace.NonRecordingSpan(parent), ctx)

    if attributes:
        ctx = context.set_value(ORIGIN_ATTRIBUTES_KEY, attributes, ctx)
    return _use_context(ctx)
