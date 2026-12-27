"""Context used to prevent log-event processing from producing more log events."""

from contextvars import ContextVar

log_event_processing: ContextVar[bool] = ContextVar("appdaemon_log_event_processing", default=False)
log_event_app: ContextVar[str | None] = ContextVar("appdaemon_log_event_app", default=None)
LOG_EVENT_CONTEXT_KEY = "_appdaemon_log_event_processing"
