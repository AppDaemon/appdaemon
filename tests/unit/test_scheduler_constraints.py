from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from appdaemon.adapi import ADAPI
from appdaemon.models.config.app import AppConfig


@pytest.mark.asyncio
async def test_run_every_passes_constraint_kwargs_to_scheduler():
    api = object.__new__(ADAPI)
    api.logger = SimpleNamespace(debug=lambda *args, **kwargs: None, warning=lambda *args, **kwargs: None)
    api.name = "test_app"
    api._managed_id = "generation"
    api.config_model = AppConfig(name="test_app", module="test_module", **{"class": "TestApp"})
    api.AD = SimpleNamespace(
        app_management=SimpleNamespace(
            objects={
                "test_app": SimpleNamespace(id="generation", retiring=False),
            }
        ),
        sched=SimpleNamespace(
            get_next_period=AsyncMock(
                return_value=datetime(2026, 1, 1, 12, tzinfo=UTC)
            ),
            insert_schedule=AsyncMock(return_value="handle"),
        )
    )

    handle = await ADAPI.run_every.__wrapped__(
        api,
        lambda **kwargs: None,
        "now",
        timedelta(seconds=10),
        constrain_input_boolean="input_boolean.test",
        msg="callback payload",
    )

    assert handle == "handle"
    call = api.AD.sched.insert_schedule.await_args
    assert call.kwargs["callback_kwargs"] == {
        "constrain_input_boolean": "input_boolean.test",
        "msg": "callback payload",
    }
    assert call.kwargs["callback"].keywords in (None, {})
