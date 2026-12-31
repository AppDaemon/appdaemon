import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from appdaemon.models.config import AppConfig
from appdaemon.models.internal.app_management import ManagedObject
from appdaemon.stream.adstream import MutationError
from appdaemon.stream.app_inspection import configuration, inventory, legacy_app_identities

pytestmark = [pytest.mark.ci, pytest.mark.unit, pytest.mark.asyncio]


async def test_inventory_and_unresolved_configuration(tmp_path):
    apps_dir = tmp_path / "apps"
    apps_dir.mkdir()
    path = apps_dir / "apps.yaml"
    path.write_text("running:\n  module: hello\n  class: Hello\n  nested:\n    credential: !secret fixture_secret\n    list: [one, two]\ndisabled:\n  module: other\n  class: Other\n  disable: true\n")
    running = AppConfig.model_validate(
        {
            "name": "running",
            "module": "hello",
            "class": "Hello",
            "config_path": path,
            "nested": {"credential": "resolved-secret", "list": ["one", "two"]},
        }
    )
    disabled = AppConfig.model_validate({"name": "disabled", "module": "other", "class": "Other", "disable": True, "config_path": path})
    obj = ManagedObject(type="app", object=SimpleNamespace(config_model=running), pin_app=True, running=True, module_path=apps_dir / "hello.py")
    manager = SimpleNamespace(
        app_config=SimpleNamespace(root={"running": running, "disabled": disabled}),
        objects={"running": obj},
        get_app_dependency_status=lambda _name: {"state": "not_applicable", "blocked_by": []},
        logger=logging.getLogger(__name__),
    )
    ad = SimpleNamespace(apps_enabled=True, app_management=manager, config_dir=tmp_path, app_dir=apps_dir, run_in_executor=asyncio.to_thread)

    result = await inventory(ad)
    assert [app["name"] for app in result] == ["running", "disabled"]
    assert result[1]["disabled"] is True and result[1]["running"] is None
    assert result[0]["config_revision"] == running._lifecycle_revision
    assert result[0]["lifecycle_busy"] is False
    assert result[0]["dependency_status"] == {"state": "not_applicable", "blocked_by": []}
    assert result[0]["source_path"] == {"full": str(apps_dir / "hello.py"), "display": "apps/hello.py"}
    assert "resolved-secret" not in repr(result)

    detail = await configuration(ad, {"app": "running"})
    assert detail["configuration"]["nested"] == {"credential": "!secret fixture_secret", "list": ["one", "two"]}
    assert detail["loaded_comparison"] == "unknown"
    assert "resolved-secret" not in repr(detail)
    assert obj.object.config_model.nested["credential"] == "resolved-secret"
    assert "_lifecycle_revision" not in running.model_dump()

    path.write_text(path.read_text().replace("hello\n", "changed\n", 1))
    assert (await inventory(ad))[0]["module"] == "changed"
    assert (await configuration(ad, {"app": "running"}))["loaded_comparison"] == "different"
    path.unlink()
    assert (await inventory(ad))[0]["module"] is None
    with pytest.raises(MutationError, match="unavailable"):
        await configuration(ad, {"app": "running"})


async def test_dependency_status_reports_all_unavailable_runtime_apps_only():
    from appdaemon.app_management import AppManagement
    from appdaemon.runtime_dependencies import RuntimeDependencyObserver

    configs = {
        name: AppConfig.model_validate(
            {
                "name": name,
                "module": "fixture",
                "class": "Fixture",
                **({"dependencies": ["first", "second"]} if name == "dependent" else {}),
                **({"disable": True} if name == "disabled" else {}),
            }
        )
        for name in (
            "dependent",
            "first",
            "second",
            "manual",
            "failed",
            "stopped",
            "disabled",
        )
    }
    manager = object.__new__(AppManagement)
    manager.dependency_manager = SimpleNamespace(
        app_deps=SimpleNamespace(
            app_config=SimpleNamespace(root=configs),
            dep_graph={
                "dependent": {"first", "second", "unrelated_module"},
                "first": set(),
                "second": set(),
                "manual": {"first"},
                "failed": {"first"},
                "stopped": set(),
                "disabled": {"first"},
            },
        )
    )
    manager.objects = {name: ManagedObject(type="app", object=None, pin_app=True) for name in configs}
    manager.objects["first"].running = True
    manager.manually_stopped_apps = {"manual"}
    manager.runtime_dependencies = RuntimeDependencyObserver()
    manager.AD = SimpleNamespace(
        state=SimpleNamespace(state={"admin": {"app.failed": {"state": "initialize_error"}}}),
        plugins=SimpleNamespace(plugin_objs={}),
    )

    assert manager.get_app_dependency_status("dependent") == {
        "state": "blocked",
        "blocked_by": [{"kind": "application", "name": "second"}],
    }
    manager.objects["first"].running = False
    assert manager.get_app_dependency_status("dependent") == {
        "state": "blocked",
        "blocked_by": [
            {"kind": "application", "name": "first"},
            {"kind": "application", "name": "second"},
        ],
    }
    assert manager.get_app_dependency_status("manual") == {
        "state": "not_applicable",
        "blocked_by": [],
    }
    assert manager.get_app_dependency_status("stopped") == {
        "state": "clear",
        "blocked_by": [],
    }
    assert manager.get_app_dependency_status("failed") == {
        "state": "not_applicable",
        "blocked_by": [],
    }
    assert manager.get_app_dependency_status("disabled") == {
        "state": "not_applicable",
        "blocked_by": [],
    }


async def test_configuration_rejects_replaced_definition_during_read(tmp_path):
    path = tmp_path / "apps.yaml"
    old = AppConfig.model_validate({"name": "app", "module": "a", "class": "A", "config_path": path})
    new = AppConfig.model_validate({"name": "app", "module": "b", "class": "B", "config_path": path})
    manager = SimpleNamespace(app_config=SimpleNamespace(root={"app": old}), logger=logging.getLogger(__name__))
    ad = SimpleNamespace(apps_enabled=True, app_management=manager, run_in_executor=asyncio.to_thread)

    async def replaced(*_args):
        manager.app_config.root["app"] = new
        return {path: {"app": {"module": "a", "class": "A"}}}

    with patch.object(ad, "run_in_executor", replaced), pytest.raises(MutationError, match="changed"):
        await configuration(ad, {"app": "app"})


async def test_legacy_identity_projection_uses_only_literal_unresolved_identifiers(tmp_path):
    path = tmp_path / "apps.yaml"
    path.write_text("normal:\n  module: hello\n  class: Hello\n  literal: synthetic-private-value\nreferenced:\n  module: !secret module_secret\n  class: !secret class_secret\n")
    normal = AppConfig.model_validate(
        {
            "name": "normal",
            "module": "hello",
            "class": "Hello",
            "config_path": path,
            "literal": "synthetic-private-value",
        }
    )
    referenced = AppConfig.model_validate(
        {
            "name": "referenced",
            "module": "resolved-secret-module",
            "class": "resolved-secret-class",
            "config_path": path,
        }
    )
    manager = SimpleNamespace(
        app_config=SimpleNamespace(root={"normal": normal, "referenced": referenced}),
        dependency_manager=SimpleNamespace(app_config_files={path}),
        logger=logging.getLogger(__name__),
    )
    ad = SimpleNamespace(apps_enabled=True, app_management=manager, run_in_executor=asyncio.to_thread)
    identities = await legacy_app_identities(ad)
    assert identities == {"app.normal": {"module": "hello", "class": "Hello"}, "app.referenced": {}}
    assert "secret" not in repr(identities)
    assert "synthetic-private-value" not in repr(identities)
    assert referenced.class_name == "resolved-secret-class"
    manager.app_config.root = {"referenced": referenced}
    assert await legacy_app_identities(ad) == {"app.referenced": {}}
    manager.dependency_manager.app_config_files.clear()
    assert await legacy_app_identities(ad) == {}
