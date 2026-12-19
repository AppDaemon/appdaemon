import asyncio
import logging as stdlib_logging
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.logging import Logging

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def _make_logging() -> Logging:
    logging = object.__new__(Logging)
    logging.AD = MagicMock()
    logging.AD.callbacks = SimpleNamespace(callbacks={}, callbacks_lock=asyncio.Lock())
    logging.AD.threading.determine_thread.return_value = (True, 0)
    logging.AD.threading.dispatch_worker = AsyncMock(return_value=False)
    logging.AD.app_management.objects = {
        "all_logs": SimpleNamespace(id="all_logs"),
        "main_log": SimpleNamespace(id="main_log"),
    }
    logging.AD.state.add_entity = AsyncMock()
    return logging


@pytest.mark.asyncio
async def test_listen_log_defaults_to_all_log_types_and_preserves_explicit_filter():
    logging = _make_logging()

    def callback(**kwargs):
        pass

    await logging.add_log_callback(
        namespace="admin",
        name="all_logs",
        callback=callback,
        level="WARNING",
    )
    await logging.add_log_callback(
        namespace="admin",
        name="main_log",
        callback=callback,
        level="WARNING",
        log="main_log",
    )

    for log_type in ("main_log", "error_log"):
        await logging.process_log_callbacks(
            "admin",
            {"data": {"level": "WARNING", "log_type": log_type}},
        )

    assert [call.args[0] for call in logging.AD.threading.dispatch_worker.await_args_list] == [
        "all_logs",
        "main_log",
        "all_logs",
    ]


@pytest.mark.asyncio
async def test_log_levels_preserve_object_identity_with_independent_kwargs():
    logging = _make_logging()
    obj = threading.RLock()
    nested = {"object": obj}
    handles = await logging.add_log_callback(
        namespace="admin",
        name="all_logs",
        callback=lambda **kwargs: None,
        level="WARNING",
        nested=nested,
    )

    callbacks = [logging.AD.callbacks.callbacks["all_logs"][handle] for handle in handles]
    assert {callback["kwargs"]["level"] for callback in callbacks} == {"WARNING", "ERROR", "CRITICAL"}
    assert len({id(callback["kwargs"]) for callback in callbacks}) == 3
    assert len({id(callback["kwargs"]["nested"]) for callback in callbacks}) == 3
    assert all(callback["kwargs"]["nested"]["object"] is obj for callback in callbacks)


def test_log_subscription_handler_accepts_debug_records():
    logging = _make_logging()
    logger = MagicMock()
    logging.config = {
        "main_log": {
            "name": "main_log",
            "logger": logger,
            "formatter": MagicMock(),
        }
    }
    logging.AD.module_debug.root = {}

    logging.register_ad(logging.AD)

    subscription_handler = logger.addHandler.call_args.args[0]
    assert subscription_handler.level == stdlib_logging.NOTSET
