"""Regression reproductions for app callbacks during plugin reconnects."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from appdaemon.app_management import AppManagement
from appdaemon.models.internal.app_management import LoadingActions, ManagedObject, UpdateActions

pytestmark = [
    pytest.mark.ci,
    pytest.mark.unit,
]


def test_stopped_app_instance_is_not_dispatched():
    app_management = object.__new__(AppManagement)
    old_app = object()
    old_object_id = "old-instance"
    app_management.objects = {
        "example": ManagedObject(
            type="app",
            object=old_app,
            pin_app=False,
            id=old_object_id,
            running=False,
        )
    }

    assert app_management.get_app_instance("example", old_object_id) is None
    app_management.objects["example"].running = True
    assert app_management.get_app_instance("example", old_object_id) is old_app


@pytest.mark.asyncio
async def test_plugin_app_stop_removes_managed_object():
    app_management = object.__new__(AppManagement)
    app_management.logger = MagicMock()
    app_management.dependency_manager = MagicMock()
    app_management.dependency_manager.app_deps.rev_graph = {"example": set()}
    app_management.objects = {}
    app_management.stop_app = AsyncMock(return_value=True)

    update_actions = UpdateActions()
    update_actions.apps = LoadingActions(term={"example"})

    await app_management._stop_apps(update_actions)

    app_management.stop_app.assert_awaited_once_with("example", delete=True)
