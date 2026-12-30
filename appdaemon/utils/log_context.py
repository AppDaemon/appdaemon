"""Context used to prevent log-event processing from producing more log events."""

from contextvars import Context, ContextVar, copy_context
from logging import INFO

log_event_processing: ContextVar[tuple[int, int] | None] = ContextVar("appdaemon_log_event_processing", default=None)
"""Lowest and highest level in the chain of messages whose log events led to the current code"""
log_event_app: ContextVar[str | None] = ContextVar("appdaemon_log_event_app", default=None)
LOG_EVENT_CONTEXT_KEY = "_appdaemon_log_event_processing"


def executor_context() -> Context:
    """Returns the context for work in another thread, which only counts as processing a log event if a message below
    ``INFO`` led to it. Otherwise its messages can be about anything, including other apps."""
    context = copy_context()
    if (levels := log_event_processing.get()) and levels[0] >= INFO:
        context.run(log_event_processing.set, None)
    return context
