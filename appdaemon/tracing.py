"""Optional OpenTelemetry tracing of callbacks and service calls.

AppDaemon doesn't configure tracing itself. It uses the tracer provider of the process, which is usually set up by running
AppDaemon with ``opentelemetry-instrument``. Without one, nothing here imports or calls OpenTelemetry, and every function
returns immediately.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from hashlib import sha256
from time import monotonic
from typing import TYPE_CHECKING, Any

from .version import __version__

if TYPE_CHECKING:
    from opentelemetry.trace import Tracer

TRACE_CONTEXT_KEY = "_appdaemon_trace_context"
"""Key in the callback args for the trace context and the time the callback was queued"""
ORIGIN_ATTRIBUTES_KEY = "appdaemon-origin-attributes"
"""Key in the trace context for attributes that describe where an event came from"""

_OFF: AbstractContextManager[None] = nullcontext()
_SECRET_PARAMS = re.compile(r"(?<![^?&])(api_password|token)=[^&#]*")
_URL_ATTRIBUTES = ("http.target", "http.url", "url.query", "url.full")

_tracer: Tracer | None = None
_redacted_provider: Any = None


def setup() -> bool:
    """Turns tracing on if the process has a tracer provider, and returns whether it's on."""
    global _tracer
    _tracer = None
    try:
        from opentelemetry import trace
    except ImportError:
        return False

    provider = trace.get_tracer_provider()
    if isinstance(provider, (trace.ProxyTracerProvider, trace.NoOpTracerProvider)):
        return False
    tracer = trace.get_tracer("appdaemon", __version__)
    if isinstance(tracer, trace.NoOpTracer):  # OTEL_SDK_DISABLED
        return False

    _redact_urls(provider)
    _tracer = tracer
    return True


def enabled() -> bool:
    return _tracer is not None


def _redact_urls(provider: Any) -> None:
    """Keeps the credentials AppDaemon accepts in query strings out of the spans of the HTTP instrumentation."""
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
    """Stores the current trace context in the args of a callback, because it doesn't follow them through a queue."""
    if _tracer is None:
        return
    from opentelemetry import context

    args[TRACE_CONTEXT_KEY] = (context.get_current(), monotonic())


def callback_span(args: dict[str, Any], func: Callable) -> AbstractContextManager[Any]:
    """Span for running a callback, in the trace stored by :py:func:`carry_context`."""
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


def service_span(namespace: str, domain: str, service: str) -> AbstractContextManager[Any]:
    """Span for a service call. Leaves out the service data, which can hold anything."""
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
    """Context for processing an event that came from another system.

    Args:
        *carriers: Where to look for a W3C ``traceparent``, in order. Anything that isn't a mapping is skipped.
        trace_id: Trace to use if there's no valid ``traceparent``. Callbacks start their own traces without either.
        attributes: Added to the spans of the callbacks for the event.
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
            # There's no span to be the parent, but it takes one for callbacks to share the trace
            span_id = int.from_bytes(sha256(trace_id.to_bytes(16, "big")).digest()[:8], "big")
            parent = trace.SpanContext(trace_id, span_id, is_remote=True, trace_flags=trace.TraceFlags(trace.TraceFlags.SAMPLED))
            ctx = trace.set_span_in_context(trace.NonRecordingSpan(parent), ctx)

    if attributes:
        ctx = context.set_value(ORIGIN_ATTRIBUTES_KEY, attributes, ctx)
    return _use_context(ctx)
