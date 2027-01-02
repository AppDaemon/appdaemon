"""Optional OpenTelemetry tracing of apps, and sending of their logs.

When it's off, OpenTelemetry isn't imported and every function returns immediately.
"""

from __future__ import annotations

import atexit
import logging
import os
import re
import threading
import traceback
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from hashlib import sha256
from time import monotonic
from typing import TYPE_CHECKING, Any

from .version import __version__

if TYPE_CHECKING:
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import ReadableSpan
    from opentelemetry.trace import SpanContext, Tracer

    from .models.config.appdaemon import TracingConfig

TRACE_CONTEXT_KEY = "_appdaemon_trace_context"
"""Callback arg with the trace context and the time the callback was queued"""
ORIGIN_ATTRIBUTES_KEY = "appdaemon-origin-attributes"
"""Trace context value with attributes that describe where an event came from"""

LINK_KEY = "appdaemon-link"
"""Trace context value with the span that set a timer"""
INITIALIZE_KEY = "appdaemon-initialize"
"""Trace context value that's set while an app starts"""

_OFF: AbstractContextManager[None] = nullcontext()
# Any character of the names can be percent-encoded
_SECRET_NAMES = "|".join("".join(f"(?:{c}|%(?i:{ord(c):02x}))" for c in name) for name in ("api_password", "token"))
_SECRET_PARAMS = re.compile(rf"(?<![^?&])({_SECRET_NAMES})=[^&#\s]*")
_URL_ATTRIBUTES = ("http.target", "http.url", "url.query", "url.full")

SHUTDOWN_TIMEOUT = 5
"""Seconds to wait for the last traces and logs to be sent, in case the receiver is down"""

_tracer: Tracer | None = None
_sampler: Any = None
_providers: list[Any] = []
_log_handler: logging.Handler | None = None
_redacted_provider: Any = None


def setup(config: TracingConfig | None, logger: logging.Logger) -> bool:
    """Turns tracing on or off, and returns whether it's on."""
    global _tracer, _sampler, _log_handler
    _tracer = _log_handler = None
    if config is None or not config.enabled:
        return False

    try:
        from opentelemetry import trace

        provider = trace.get_tracer_provider()
        is_new = isinstance(provider, trace.ProxyTracerProvider)
        if is_new:
            provider = _create_provider(config)
        tracer = provider.get_tracer("appdaemon", __version__)
        if isinstance(tracer, trace.NoOpTracer):  # OTEL_SDK_DISABLED
            return False

        log_handler = _create_log_handler(config) if config.logs else None
        # Done last, so that nothing is sent if any of the above fails
        if is_new:
            try:
                _instrument(provider)
            except Exception:
                provider.shutdown()  # Some of it may already be traced
                raise
            trace.set_tracer_provider(provider)
            _shut_down_at_exit(provider)
        else:
            _redact_urls(provider)
    except ImportError as e:
        logger.error('Tracing is off because a package is missing (%s). Install it with: pip install "appdaemon[otel]"', e.name)
        return False
    except Exception as e:  # Such as an invalid OTEL_* variable
        logger.error("Tracing is off because it couldn't be set up: %s", e)
        return False

    _tracer, _sampler, _log_handler = tracer, getattr(provider, "sampler", None), log_handler
    return True


def _shut_down_at_exit(provider: Any) -> None:
    if not _providers:
        atexit.register(_shut_down)
    _providers.append(provider)


def _shut_down() -> None:
    """Sends what's left. OpenTelemetry's own shutdown can take a minute if the receiver is down."""
    threads = [threading.Thread(target=provider.shutdown, daemon=True) for provider in _providers]
    for thread in threads:
        thread.start()
    deadline = monotonic() + SHUTDOWN_TIMEOUT
    for thread in threads:
        thread.join(max(0, deadline - monotonic()))


def _resource() -> Resource:
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource

    resource = Resource.create()
    if str(resource.attributes.get(SERVICE_NAME, "unknown_service")).startswith("unknown_service"):
        resource = resource.merge(Resource({SERVICE_NAME: "appdaemon"}))
    return resource


def _endpoint(config: TracingConfig, path: str) -> str | None:
    # The exporters don't add the path themselves when given an endpoint
    return f"{config.endpoint.rstrip('/')}/v1/{path}" if config.endpoint else None


def _create_provider(config: TracingConfig) -> Any:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    class RedactingExporter(OTLPSpanExporter):
        def export(self, spans):
            return super().export([_redact_span(span) for span in spans])

    provider = TracerProvider(resource=_resource(), shutdown_on_exit=False)
    provider.add_span_processor(BatchSpanProcessor(RedactingExporter(endpoint=_endpoint(config, "traces"))))
    return provider


def _instrument(provider: Any) -> None:
    """Traces HTTP requests in the whole process."""
    from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
    from opentelemetry.instrumentation.aiohttp_server import AioHttpServerInstrumentor
    from opentelemetry.instrumentation.requests import RequestsInstrumentor

    # Skip frequent health checks and long-lived streams
    os.environ.setdefault("OTEL_PYTHON_AIOHTTP_SERVER_EXCLUDED_URLS", "/livez$,/readyz$,/stream$")
    for instrumentor in (AioHttpServerInstrumentor, AioHttpClientInstrumentor, RequestsInstrumentor):
        instrumentor().instrument(tracer_provider=provider)


def _create_log_handler(config: TracingConfig) -> LogHandler:
    from opentelemetry import logs
    from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.logs.export import BatchLogRecordProcessor

    provider = logs.get_logger_provider()
    if not isinstance(provider, LoggerProvider):  # Nothing else has set one up
        provider = LoggerProvider(resource=_resource(), shutdown_on_exit=False)
        provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(endpoint=_endpoint(config, "logs"))))
        logs.set_logger_provider(provider)
        _shut_down_at_exit(provider)
    return LogHandler(provider)


class LogHandler(logging.Handler):
    """Sends log messages over OpenTelemetry, with the trace they were logged in."""

    def __init__(self, provider: Any) -> None:
        super().__init__()
        self.provider = provider

    def emit(self, record: logging.LogRecord) -> None:
        from opentelemetry import context
        from opentelemetry.logs import LogRecord, SeverityNumber

        try:
            self.format(record)  # Fills in message, appname and exc_text
            attributes = {"appdaemon.app": record.appname}
            if record.exc_info and record.exc_info[0]:
                attributes["exception.type"] = record.exc_info[0].__name__
                attributes["exception.message"] = _redact(str(record.exc_info[1]))
            if record.exc_text:
                attributes["exception.stacktrace"] = _redact(record.exc_text)
            self.provider.get_logger(record.name).emit(
                LogRecord(
                    timestamp=int(record.created * 1e9),
                    context=context.get_current(),
                    severity_text=record.levelname,
                    severity_number=SeverityNumber(min(max(record.levelno // 10, 1), 5) * 4 + 1),
                    body=_redact(record.message),
                    attributes=attributes,
                )
            )
        except Exception:
            self.handleError(record)


def log_handler() -> logging.Handler | None:
    """Handler that sends log messages, if that's turned on."""
    return _log_handler


def enabled() -> bool:
    return _tracer is not None


def _redact(text: str) -> str:
    """Removes AppDaemon's credentials from any URLs in the text."""
    return _SECRET_PARAMS.sub(r"\1=REDACTED", text)


def _redact_span(span: ReadableSpan) -> ReadableSpan:
    """Copy of a span without AppDaemon's credentials, which can also be in the errors of HTTP requests."""
    from opentelemetry.sdk.trace import Event, ReadableSpan
    from opentelemetry.trace import Status

    def redact(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
        return {k: _redact(v) if isinstance(v, str) else v for k, v in (attributes or {}).items()}

    return ReadableSpan(
        name=span.name,
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=redact(span.attributes),
        events=[Event(event.name, redact(event.attributes), event.timestamp) for event in span.events],
        links=span.links,
        kind=span.kind,
        status=Status(span.status.status_code, _redact(span.status.description)) if span.status.description else span.status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


def _redact_urls(provider: Any) -> None:
    """Removes AppDaemon's credentials from the URLs in spans, when something else exports them."""
    global _redacted_provider
    if provider is _redacted_provider or not hasattr(provider, "add_span_processor"):
        return

    from opentelemetry.sdk.trace import SpanProcessor

    class RedactURLs(SpanProcessor):
        def on_start(self, span, parent_context=None) -> None:
            for name in _URL_ATTRIBUTES:
                value = (span.attributes or {}).get(name)
                if isinstance(value, str) and "=" in value:
                    span.set_attribute(name, _redact(value))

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
    return _OFF if _tracer is None else _callback_span(_tracer, args, func)


@contextmanager
def _callback_span(tracer: Tracer, args: dict[str, Any], func: Callable):
    from opentelemetry.context import Context

    function = getattr(func, "__name__", type(func).__name__)
    parent, queued = args.get(TRACE_CONTEXT_KEY, (Context(), None))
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
    attributes.update(parent.get(ORIGIN_ATTRIBUTES_KEY, {}))
    links = _links(parent.get(LINK_KEY))

    # These only describe this callback, not any others that it triggers
    context = Context({k: v for k, v in parent.items() if k not in (ORIGIN_ATTRIBUTES_KEY, LINK_KEY, INITIALIZE_KEY)})
    with _use_context(context), tracer.start_as_current_span(f"{args['name']}.{function}", attributes=attributes, links=links) as span:
        yield span


def _links(span_context: SpanContext | None) -> list[Any]:
    from opentelemetry.trace import Link

    return [Link(span_context)] if span_context is not None else []


def current_span() -> SpanContext | None:
    """The current span, to link to later."""
    if _tracer is None:
        return None
    from opentelemetry import trace

    span_context = trace.get_current_span().get_span_context()
    return span_context if span_context.is_valid else None


def timer_context(set_by: SpanContext | None) -> AbstractContextManager[None]:
    """Starts a new trace for a timer's callback, linked to the span that set the timer."""
    if _tracer is None or set_by is None:
        return _OFF
    from opentelemetry import context

    return _use_context(context.set_value(LINK_KEY, set_by, context.Context()))


def initialize_span(app_name: str) -> AbstractContextManager[Any]:
    """Span for starting an app. Errors are recorded with :py:func:`record_error`."""
    return _OFF if _tracer is None else _initialize_span(_tracer, app_name)


@contextmanager
def _initialize_span(tracer: Tracer, app_name: str):
    from opentelemetry import context

    span = tracer.start_as_current_span(
        f"{app_name}.initialize",
        attributes={"appdaemon.app": app_name},
        record_exception=False,
        set_status_on_exception=False,
    )
    with _use_context(context.set_value(INITIALIZE_KEY, True)), span:
        yield


def task_context() -> AbstractContextManager[None]:
    """Keeps a task that's created while an app starts out of that trace, because it can run for as long as the app."""
    if _tracer is None:
        return _OFF
    from opentelemetry import context

    return _use_context(context.Context()) if context.get_value(INITIALIZE_KEY) else _OFF


def sequence_span(name: str, app_name: str, loop: bool) -> AbstractContextManager[Any]:
    """Span for one run through a sequence's steps.

    A looping sequence can run forever, so each run gets its own trace, linked to whatever started the sequence.
    """
    if _tracer is None:
        return _OFF
    from opentelemetry.context import Context

    return _tracer.start_as_current_span(
        name,
        context=Context() if loop else None,
        links=_links(current_span()) if loop else None,
        attributes={"appdaemon.app": app_name},
    )


def record_error(error: Exception) -> None:
    """Marks the current span as failed, for an error that's handled inside it."""
    if _tracer is None:
        return
    from opentelemetry import trace

    span = trace.get_current_span()
    message = _redact(str(error))
    stacktrace = _redact("".join(traceback.format_exception(error)))
    span.record_exception(error, {"exception.message": message, "exception.stacktrace": stacktrace})
    span.set_status(trace.StatusCode.ERROR, f"{type(error).__name__}: {message}")


def mark_service_failed(reason: str) -> None:
    """Marks the current service call as failed, for a failure that doesn't raise an error."""
    if _tracer is None:
        return
    from opentelemetry import trace

    span = trace.get_current_span()
    if "appdaemon.service.name" in (getattr(span, "attributes", None) or {}):
        span.set_status(trace.StatusCode.ERROR, reason)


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
            sampled = _sampler is None or _sampler.should_sample(ctx, trace_id, "event").decision.is_sampled()
            flags = trace.TraceFlags(trace.TraceFlags.SAMPLED if sampled else trace.TraceFlags.DEFAULT)
            parent = trace.SpanContext(trace_id, span_id, is_remote=True, trace_flags=flags)
            ctx = trace.set_span_in_context(trace.NonRecordingSpan(parent), ctx)

    if attributes:
        ctx = context.set_value(ORIGIN_ATTRIBUTES_KEY, attributes, ctx)
    return _use_context(ctx)
