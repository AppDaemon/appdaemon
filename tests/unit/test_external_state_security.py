import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from appdaemon.events import Events
from appdaemon.http import HTTP
from appdaemon.models.config import AppConfig
from appdaemon.state import State
from appdaemon.stream.state_security import external_change, external_event, external_state

pytestmark = [pytest.mark.ci, pytest.mark.unit]


def test_external_state_removes_admin_arguments_without_modifying_internal_state():
    entity = {"state": "idle", "attributes": {"args": {"nested": ["resolved-secret"]}, "totalcallbacks": 3}}
    state = {"admin": {"app.fixture": entity}, "default": {"sensor.fixture": entity}}
    result = external_state(state)
    assert result["admin"]["app.fixture"]["attributes"] == {"args": {}, "totalcallbacks": 3}
    assert result["default"]["sensor.fixture"]["attributes"]["args"]["nested"] == ["resolved-secret"]
    assert entity["attributes"]["args"]["nested"] == ["resolved-secret"]
    assert external_state(entity, "admin", "app.fixture")["attributes"] == {"args": {}, "totalcallbacks": 3}
    assert external_state(state["admin"], "admin")["app.fixture"]["attributes"] == {"args": {}, "totalcallbacks": 3}


@pytest.mark.parametrize("kind", ["upsert", "namespace"])
def test_external_live_change_removes_arguments(kind):
    entity = {"state": "idle", "attributes": {"args": {"credential": "resolved-secret"}}}
    value = entity if kind == "upsert" else {"app.fixture": entity}
    result = external_change({"kind": kind, "namespace": "admin", "value": value})
    assert "resolved-secret" not in repr(result)
    assert "resolved-secret" in repr(value)


@pytest.mark.parametrize("domain", ["scheduler_callback", "state_callback", "event_callback", "log_callback"])
def test_callback_argument_values_are_redacted_from_external_representations(domain):
    entity_id = f"{domain}.fixture"
    arguments = {"message": "synthetic-credential", "config": {"nested": "synthetic-credential"}, "retry": 3}
    entity = {"state": "active", "attributes": {"kwargs": arguments}}
    namespace = {entity_id: entity}
    event = {"namespace": "admin", "event_type": "state_changed", "data": {"entity_id": entity_id, "new_state": entity}}
    results = [
        external_state(entity, "admin", entity_id),
        external_state(namespace, "admin")[entity_id],
        external_state({"admin": namespace})["admin"][entity_id],
        external_change({"namespace": "admin", "kind": "upsert", "entity_id": entity_id, "value": entity})["value"],
        external_change({"namespace": "admin", "kind": "namespace", "value": namespace})["value"][entity_id],
        external_event(event)["data"]["new_state"],
    ]
    for result in results:
        assert result["attributes"]["kwargs"] == {
            "message": {"type": "string"}, "config": {"type": "object"}, "retry": {"type": "number"}
        }
        assert "synthetic-credential" not in repr(result)
    assert entity["attributes"]["kwargs"] == arguments
    assert external_state(entity, "admin", "sensor.fixture") is entity


@pytest.mark.asyncio
async def test_rest_callback_arguments_are_redacted():
    entity_id = "scheduler_callback.fixture"
    entity = {"state": "active", "attributes": {"kwargs": {"message": "synthetic-credential"}}}
    state = State.__new__(State)
    state.state = {"admin": {entity_id: entity}}
    http = HTTP.__new__(HTTP)
    http.AD = SimpleNamespace(state=state, apps_enabled=False)
    http.logger = MagicMock()
    http.is_authorized = AsyncMock(return_value=True)
    request = MagicMock()
    request.get.return_value = False
    request.match_info = {"namespace": "admin", "entity": entity_id}
    with patch("appdaemon.http._authorize_request", new_callable=AsyncMock):
        for endpoint in (http.get_state, http.get_namespace, http.get_entity):
            response = await endpoint(request)
            assert response.status == 200
            assert "synthetic-credential" not in response.text
            assert '"message": {"type": "string"}' in response.text
    assert entity["attributes"]["kwargs"]["message"] == "synthetic-credential"


@pytest.mark.parametrize(
    "event_type,data",
    [
        ("state_changed", {"entity_id": "app.fixture", "old_state": {"attributes": {"args": {"x": "resolved-secret"}}}, "new_state": {"attributes": {"args": {"x": "resolved-secret"}}}}),
        ("__AD_ENTITY_ADDED", {"entity_id": "app.fixture", "state": {"attributes": {"args": {"x": "resolved-secret"}}}}),
        ("app_created", {"app": "fixture", "nested": {"x": "resolved-secret"}}),
        ("app_edited", {"app": "fixture", "nested": {"x": "resolved-secret"}}),
    ],
)
def test_external_events_remove_arguments(event_type, data):
    event = {"namespace": "admin", "event_type": event_type, "data": data}
    assert "resolved-secret" not in repr(external_event(event))
    assert "resolved-secret" in repr(event)


@pytest.mark.parametrize("event_type,key", [("__AD_ENTITY_ADDED", "state"), ("state_changed", "new_state")])
def test_external_events_retain_only_allowlisted_identity(event_type, key):
    original = {"attributes": {"args": {"class": "SecretValue", "credential": "resolved-secret"}}}
    event = {"namespace": "admin", "event_type": event_type, "data": {"entity_id": "app.fixture", key: original}}
    identities = {"app.fixture": {"class": "Hello", "module": "hello"}}
    result = external_event(event, identities)
    assert result["data"][key]["attributes"]["args"] == identities["app.fixture"]
    assert "resolved-secret" not in repr(result)
    assert original["attributes"]["args"]["class"] == "SecretValue"


def test_redaction_does_not_copy_internal_argument_objects():
    class Uncopyable:
        def __deepcopy__(self, memo):
            raise RuntimeError("internal value must not be copied")

    entity = {"attributes": {"args": {"object": Uncopyable()}}}
    event = {"namespace": "admin", "event_type": "state_changed", "data": {"new_state": entity}}
    assert external_event(event)["data"]["new_state"]["attributes"] == {"args": {}}
    assert "args" in entity["attributes"]


@pytest.mark.asyncio
async def test_internal_debug_logs_do_not_publish_application_arguments():
    entity = {"state": "idle", "attributes": {"args": {"credential": "resolved-secret"}}}
    event = {
        "event_type": "state_changed",
        "data": {"entity_id": "app.fixture", "old_state": entity, "new_state": entity},
    }
    ad = SimpleNamespace(callbacks=SimpleNamespace(callbacks_lock=asyncio.Lock(), callbacks={}))
    state = State.__new__(State)
    state.AD = ad
    state.logger = MagicMock()
    state.state = {"admin": {"app.fixture": entity}}
    await state.process_state_callbacks("admin", event)
    state.parse_state("admin", "app.fixture", args={"credential": "resolved-secret"})
    assert "resolved-secret" not in repr(state.logger.debug.call_args_list)
    events = Events.__new__(Events)
    events.AD = ad
    events.logger = MagicMock()
    await events.process_event_callbacks("admin", event)
    assert "resolved-secret" not in repr(events.logger.debug.call_args_list)
    assert entity["attributes"]["args"]["credential"] == "resolved-secret"


@pytest.mark.asyncio
async def test_rest_state_endpoints_redact_arguments(tmp_path):
    path = tmp_path / "apps.yaml"
    path.write_text("fixture:\n  module: hello\n  class: Hello\n  credential: !secret fixture_secret\n  literal: private-literal\n")
    cfg = AppConfig.model_validate(
        {
            "name": "fixture",
            "module": "hello",
            "class": "Hello",
            "config_path": path,
            "credential": "resolved-secret",
            "literal": "private-literal",
        }
    )
    entity = {"state": "idle", "attributes": {"args": cfg.args}}
    state = State.__new__(State)
    state.state = {"admin": {"app.fixture": entity}}
    http = HTTP.__new__(HTTP)
    http.AD = SimpleNamespace(
        state=state,
        run_in_executor=AsyncMock(side_effect=asyncio.to_thread),
        apps_enabled=True,
        app_management=SimpleNamespace(
            app_config=SimpleNamespace(root={"fixture": cfg}),
            dependency_manager=SimpleNamespace(app_config_files={path}),
            logger=logging.getLogger(__name__),
        ),
    )
    http.logger = MagicMock()
    http.is_authorized = AsyncMock(return_value=True)
    request = MagicMock()
    request.get.return_value = False
    request.match_info = {"namespace": "admin", "entity": "app.fixture"}
    with patch("appdaemon.http._authorize_request", new_callable=AsyncMock):
        for endpoint in (http.get_state, http.get_namespace, http.get_entity):
            response = await endpoint(request)
            assert response.status == 200
            assert "resolved-secret" not in response.text
            assert "private-literal" not in response.text
            assert '"class": "Hello"' in response.text
            assert '"module": "hello"' in response.text
    assert entity["attributes"]["args"]["credential"] == "resolved-secret"
