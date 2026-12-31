import asyncio
import logging
import os
import uuid
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from appdaemon.app_management import LifecycleRequestRejected, _lifecycle_path
from appdaemon.http import HTTP
from appdaemon.models.config import AppConfig, MainConfig
from appdaemon.models.config.http import HTTPConfig
from appdaemon.models.internal.app_management import UpdateActions, UpdateMode
from appdaemon.utils.log_context import log_event_processing
from pydantic import HttpUrl

from tests.conftest import ConfiguredAppDaemonFunc

APP_NAME = "generation_lifecycle_app"
OTHER_APP = "generation_lifecycle_other_app"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_executor_preserves_log_context_and_generation(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        managed = ad.app_management.objects[APP_NAME]
        registered = []
        add_future = ad.futures.add_future

        def capture_future(app_name, future, objectid=None):
            if app_name == APP_NAME:
                registered.append((future, objectid))
            return add_future(app_name, future, objectid)

        monkeypatch.setattr(ad.futures, "add_future", capture_future)
        levels = (logging.DEBUG, logging.DEBUG)
        token = log_event_processing.set(levels)
        try:
            assert await managed.object.run_in_executor(log_event_processing.get) == levels
        finally:
            log_event_processing.reset(token)
        assert registered[-1][1] == managed.id

        await ad.app_management.restart_app(APP_NAME)
        with pytest.raises(RuntimeError, match="no longer active"):
            await managed.object.run_in_executor(log_event_processing.get)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_retiring_generation_cannot_clean_replacement(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        old = apps.objects[APP_NAME]
        http = HTTP(
            ad,
            MainConfig(
                appdaemon=ad.config,
                http=HTTPConfig(url=HttpUrl("http://127.0.0.1:5050")),
            ),
        )
        monkeypatch.setattr(http, "stream_update", AsyncMock())
        ad.http = http

        async def callback(*_args, **_kwargs):
            return "ok", 200

        old.object.register_service("generation/test", callback)
        old_future = asyncio.get_running_loop().create_future()
        ad.futures.add_future(APP_NAME, old_future, old.id)
        await old.object.listen_event(callback, "generation-lifecycle-event")
        await old.object.listen_state(callback)
        await old.object.listen_log(callback)
        await old.object.run_in(callback, 600)
        await old.object.register_endpoint(callback, "generation-endpoint")
        await old.object.register_route(callback, "generation-route")

        entered = asyncio.Event()
        resume = asyncio.Event()
        calls = 0

        async def terminate(_self):
            nonlocal calls
            calls += 1
            if calls == 1:
                entered.set()
                await resume.wait()

        monkeypatch.setattr(type(old.object), "terminate", terminate, raising=False)
        old_stop = asyncio.create_task(apps.stop_app(APP_NAME))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            with pytest.raises(RuntimeError, match="generation is no longer active"):
                await ad.services.call_service(
                    "default",
                    "generation",
                    "test",
                    raise_errors=True,
                )
            assert not await apps.stop_app(APP_NAME, delete=True)
            assert await apps._terminate_app_transition(APP_NAME, delete=True)
            assert old_future.cancelled()

            assert await apps.create_app_object(APP_NAME) is not None
            await apps._start_app_transition(APP_NAME)
            replacement = apps.objects[APP_NAME]
            assert replacement is not old and replacement.running

            replacement.object.register_service("generation/test", callback)
            assert await ad.services.call_service(
                "default",
                "generation",
                "test",
                raise_errors=True,
            ) == ("ok", 200)
            replacement_future = asyncio.get_running_loop().create_future()
            ad.futures.add_future(APP_NAME, replacement_future, replacement.id)
            await replacement.object.listen_event(callback, "generation-lifecycle-event")
            await replacement.object.listen_state(callback)
            await replacement.object.listen_log(callback)
            await replacement.object.run_in(callback, 600)
            await replacement.object.register_endpoint(callback, "generation-endpoint")
            await replacement.object.register_route(callback, "generation-route")

            with pytest.raises(RuntimeError, match="no longer active"):
                await old.object.listen_event(callback, "late-generation-event")
            with pytest.raises(RuntimeError, match="no longer active"):
                old.object.register_service("generation/late", callback)
        finally:
            resume.set()
            await old_stop
            http.executor.shutdown(wait=True)

        assert apps.objects.get(APP_NAME) is replacement
        assert APP_NAME in ad.callbacks.callbacks
        assert APP_NAME in ad.sched.schedule
        assert ad.services.list_app_services(APP_NAME)
        assert all(entry["id"] == replacement.id for entry in ad.callbacks.callbacks[APP_NAME].values())
        assert next(iter(http.app_endpoints[APP_NAME].values()))["objectid"] == replacement.id
        assert next(iter(http.app_routes[APP_NAME].values()))["objectid"] == replacement.id
        assert not replacement_future.cancelled()
        assert replacement.running
        assert await apps.get_state(APP_NAME) == "idle"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_derived_apis_share_the_app_generation(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "BaseHelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert apps.objects[APP_NAME].running
        app = apps.objects[APP_NAME].object
        mqtt = SimpleNamespace(api_module="appdaemon.plugins.mqtt.mqttapi", api_class="Mqtt", namespace="default", namespaces=[])
        monkeypatch.setitem(ad.plugins.config, "MQTT", mqtt)

        async def callback(*_args, **_kwargs):
            pass

        derived = [app.get_ad_api(), await app.get_plugin_api("MQTT")]
        for api in derived:
            await api.listen_event(callback, "derived-api-event")

        await apps.restart_app(APP_NAME)

        for api in derived:
            with pytest.raises(RuntimeError, match="no longer active"):
                await api.listen_event(callback, "late-derived-api-event")


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_restart_constructs_a_fresh_application_instance(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        old = apps.objects[APP_NAME]
        old.object.stale_instance_value = object()

        await apps.restart_app(APP_NAME)

        replacement = apps.objects[APP_NAME]
        assert replacement is not old
        assert replacement.id != old.id
        assert not hasattr(replacement.object, "stale_instance_value")
        assert replacement.running
        restart = next(operation for operation in reversed(apps.lifecycle_operations) if operation.requested == "restart")
        assert restart.status == "succeeded"
        assert restart.generation == old.id
        assert restart.result_generation == replacement.id


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_external_lifecycle_operations_preserve_identity_and_manual_stop(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management

        async def submit(action: str, generation: str | None):
            completed = asyncio.Event()

            async def no_op() -> None:
                pass

            async def on_complete(_operation) -> None:
                completed.set()

            operation = await apps.submit_lifecycle_operation(
                APP_NAME,
                action,
                generation,
                apps.app_config.root[APP_NAME]._lifecycle_revision,
                uuid.uuid4().hex,
                before_execute=no_op,
                on_accepted=no_op,
                on_complete=on_complete,
            )
            await asyncio.wait_for(completed.wait(), timeout=2)
            return operation

        original = apps.objects[APP_NAME]
        stopped = await submit("stop", original.id)
        assert stopped.status == "succeeded"
        assert not original.running and original.manually_stopped

        started = await submit("start", original.id)
        assert started.status == "succeeded"
        assert original.running and not original.manually_stopped
        assert APP_NAME not in apps.manually_stopped_apps

        restarted = await submit("restart", original.id)
        replacement = apps.objects[APP_NAME]
        assert restarted.status == "succeeded"
        assert replacement is not original
        assert restarted.result_generation == replacement.id
        assert APP_NAME not in apps.manually_stopped_apps
        assert apps.get_lifecycle_operation(restarted.id) is restarted


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_administrative_lifecycle_orders_and_restores_dependency_closure(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dependent = "generation_lifecycle_dependent"
    transitive = "generation_lifecycle_transitive"
    unrelated = "generation_lifecycle_unrelated"
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        dependent: {
            "module": "hello",
            "class": "HelloWorld",
            "dependencies": [APP_NAME],
        },
        transitive: {
            "module": "hello",
            "class": "HelloWorld",
            "dependencies": [dependent],
        },
        unrelated: {"module": "hello", "class": "HelloWorld"},
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        initial = {name: apps.objects[name] for name in app_cfgs}
        transitions: list[tuple[str, str]] = []

        async def initialize(app):
            transitions.append(("start", app.name))

        async def terminate(app):
            transitions.append(("stop", app.name))

        monkeypatch.setattr(type(initial[APP_NAME].object), "initialize", initialize)
        monkeypatch.setattr(type(initial[APP_NAME].object), "terminate", terminate, raising=False)

        async def operate(requested: str):
            completed = asyncio.Event()

            async def no_op() -> None:
                pass

            async def on_complete(_operation) -> None:
                completed.set()

            plan = apps.get_lifecycle_impact(APP_NAME, requested)
            operation = await apps.submit_lifecycle_operation(
                APP_NAME,
                requested,
                apps.objects[APP_NAME].id if APP_NAME in apps.objects else None,
                apps.app_config.root[APP_NAME]._lifecycle_revision,
                uuid.uuid4().hex,
                impact_revision=plan["impact_revision"],
                before_execute=no_op,
                on_accepted=no_op,
                on_complete=on_complete,
            )
            await asyncio.wait_for(completed.wait(), timeout=2)
            return operation

        stop_plan = apps.get_lifecycle_impact(APP_NAME, "stop")
        assert stop_plan["to_stop"] == [transitive, dependent]
        stopped = await operate("stop")
        assert stopped.status == "succeeded"
        assert transitions == [
            ("stop", transitive),
            ("stop", dependent),
            ("stop", APP_NAME),
        ]
        assert apps.is_app_running(unrelated)
        assert not apps.is_app_running(dependent)
        assert not apps.is_app_running(transitive)

        transitions.clear()
        start_plan = apps.get_lifecycle_impact(APP_NAME, "start")
        assert start_plan["to_restore"] == [dependent, transitive]
        started = await operate("start")
        assert started.status == "succeeded"
        assert transitions == [
            ("start", APP_NAME),
            ("start", dependent),
            ("start", transitive),
        ]
        assert apps.objects[dependent] is not initial[dependent]
        assert apps.objects[transitive] is not initial[transitive]
        assert apps.objects[unrelated] is initial[unrelated]

        before_restart = {name: apps.objects[name] for name in (APP_NAME, dependent, transitive, unrelated)}
        transitions.clear()
        restarted = await operate("restart")
        assert restarted.status == "succeeded"
        assert transitions == [
            ("stop", transitive),
            ("stop", dependent),
            ("stop", APP_NAME),
            ("start", APP_NAME),
            ("start", dependent),
            ("start", transitive),
        ]
        assert all(apps.objects[name] is not before_restart[name] for name in (APP_NAME, dependent, transitive))
        assert apps.objects[unrelated] is before_restart[unrelated]


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("action", "fail_shared", "scan_during_initialize"),
    [("start", False, False), ("restart", False, False), ("start", True, False), ("start", False, True)],
)
async def test_restoration_completes_during_concurrent_scanner_pass(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    fail_shared: bool,
    scan_during_initialize: bool,
) -> None:
    prerequisite = "restore_race_prerequisite"
    left = "restore_race_left"
    right = "restore_race_right"
    shared = "restore_race_shared"
    leaf = "restore_race_leaf"
    unrelated = "restore_race_unrelated"
    dependencies = {
        APP_NAME: [],
        prerequisite: [],
        left: [APP_NAME, prerequisite],
        right: [APP_NAME, prerequisite],
        shared: [left, right],
        leaf: [shared, right],
        unrelated: [],
    }
    configs = {name: {"module": "hello", "class": "HelloWorld", "dependencies": deps} for name, deps in dependencies.items()}

    async with configured_appdaemon(app_cfgs=configs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        initial = {name: apps.objects[name] for name in configs}

        async def submit(action: str):
            completed = asyncio.Event()

            async def no_op() -> None:
                pass

            async def on_complete(_operation) -> None:
                completed.set()

            plan = apps.get_lifecycle_impact(APP_NAME, action)
            operation = await apps.submit_lifecycle_operation(
                APP_NAME,
                action,
                apps.objects[APP_NAME].id if APP_NAME in apps.objects else None,
                apps.app_config.root[APP_NAME]._lifecycle_revision,
                uuid.uuid4().hex,
                impact_revision=plan["impact_revision"],
                before_execute=no_op,
                on_accepted=no_op,
                on_complete=on_complete,
            )
            return operation, completed

        if action == "start":
            stopped, stop_complete = await submit("stop")
            await asyncio.wait_for(stop_complete.wait(), timeout=5)
            assert stopped.status == "succeeded"

        primary_started = asyncio.Event()
        proceed = asyncio.Event()
        scanner_entered = asyncio.Event()
        scanner_release = asyncio.Event()
        original_transition = apps._run_lifecycle_transition
        original_stop_apps = apps._stop_apps
        initialized: list[str] = []
        original_initialize = apps.initialize_app

        async def record_initialize(name: str) -> None:
            if name == APP_NAME and scan_during_initialize:
                primary_started.set()
                await proceed.wait()
            if name == shared and fail_shared:
                raise RuntimeError("intentional initialization failure")
            await original_initialize(name)
            if name != unrelated:
                initialized.append(name)

        async def pause_after_primary(name, requested, **kwargs):
            transition = await original_transition(name, requested, **kwargs)
            if name == APP_NAME and requested == action and not scan_during_initialize:
                primary_started.set()
                await proceed.wait()
            return transition

        async def pause_scanner(*args, **kwargs):
            scanner_entered.set()
            await scanner_release.wait()
            return await original_stop_apps(*args, **kwargs)

        monkeypatch.setattr(apps, "initialize_app", record_initialize)
        monkeypatch.setattr(apps, "_run_lifecycle_transition", pause_after_primary)
        monkeypatch.setattr(apps, "_stop_apps", pause_scanner)
        started, start_complete = await submit(action)
        scanner = None
        try:
            await asyncio.wait_for(primary_started.wait(), timeout=5)
            if scan_during_initialize:
                apps.deferred_app_starts.update({left, right})
            update_actions = UpdateActions()
            update_actions.apps.reload.add(unrelated)
            scanner = asyncio.create_task(apps.check_app_updates(update_actions=update_actions))
            await asyncio.wait_for(scanner_entered.wait(), timeout=5)
            assert apps._scanner_reserved_apps == {unrelated}
            if scan_during_initialize:
                scanner_release.set()
                await asyncio.wait_for(scanner, timeout=5)
                assert all(not apps.is_app_running(name) for name in (left, right, shared, leaf))
            proceed.set()
            await asyncio.wait_for(start_complete.wait(), timeout=5)
            effects = {effect.app: effect for effect in started.effects}
            assert started.status == ("partial" if fail_shared else "succeeded"), [(effect.app, effect.status, effect.diagnostic) for effect in started.effects]
            assert all(effects[name].status == "succeeded" for name in (APP_NAME, left, right))
            if fail_shared:
                assert effects[shared].status == "failed"
                assert effects[shared].diagnostic == "InitializationFail"
                assert effects[leaf].status == "blocked"
                assert effects[leaf].diagnostic == "DependencyUnavailable"
                assert not apps.is_app_running(shared)
                assert not apps.is_app_running(leaf)
            else:
                assert all(effect.status == "succeeded" for effect in started.effects)
                assert apps.is_app_running(shared)
                assert apps.is_app_running(leaf)
            assert set(initialized) == set(configs) - {unrelated, prerequisite} - ({shared, leaf} if fail_shared else set())
            positions = {name: index for index, name in enumerate(initialized)}
            assert all(positions[dependency] < positions[name] for name in initialized for dependency in dependencies[name] if dependency != prerequisite)
            assert apps.is_app_running(prerequisite)
            assert apps.objects[prerequisite] is initial[prerequisite]
            assert (apps.objects[unrelated] is initial[unrelated]) != scan_during_initialize
            assert all(apps.objects[name] is not initial[name] for name in (left, right, shared))
            if not fail_shared:
                assert apps.objects[leaf] is not initial[leaf]
            assert (apps.objects[APP_NAME] is initial[APP_NAME]) == (action == "start")
        finally:
            proceed.set()
            scanner_release.set()
            if scanner is not None:
                await asyncio.wait_for(scanner, timeout=5)
        assert apps.is_app_running(unrelated)
        assert apps.objects[unrelated] is not initial[unrelated]
        assert apps.is_app_running(shared) is not fail_shared
        assert apps.is_app_running(leaf) is not fail_shared
        if not fail_shared:
            assert not ({left, right, shared, leaf} & apps.deferred_app_starts)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_dependency_restore_waits_for_all_prerequisites(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    other_dependency = "generation_lifecycle_other_dependency"
    dependent = "generation_lifecycle_multi_dependency"
    app_cfgs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        other_dependency: {"module": "hello", "class": "HelloWorld"},
        dependent: {
            "module": "hello",
            "class": "HelloWorld",
            "dependencies": [APP_NAME, other_dependency],
        },
    }

    async with configured_appdaemon(app_cfgs=app_cfgs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management

        async def operate(app_name: str, requested: str):
            completed = asyncio.Event()

            async def no_op() -> None:
                pass

            async def on_complete(_operation) -> None:
                completed.set()

            plan = apps.get_lifecycle_impact(app_name, requested)
            operation = await apps.submit_lifecycle_operation(
                app_name,
                requested,
                apps.objects[app_name].id if app_name in apps.objects else None,
                apps.app_config.root[app_name]._lifecycle_revision,
                uuid.uuid4().hex,
                impact_revision=plan["impact_revision"],
                before_execute=no_op,
                on_accepted=no_op,
                on_complete=on_complete,
            )
            await asyncio.wait_for(completed.wait(), timeout=2)
            return operation

        assert (await operate(APP_NAME, "stop")).status == "succeeded"
        assert (await operate(other_dependency, "stop")).status == "succeeded"

        plan = apps.get_lifecycle_impact(APP_NAME, "start")
        assert dependent not in plan["to_restore"]
        assert {
            "app": dependent,
            "blocked_by": [other_dependency],
        } in plan["conditional_restore"]
        started = await operate(APP_NAME, "start")
        assert started.status == "partial"
        assert any(effect.app == dependent and effect.status == "blocked" and effect.diagnostic == "DependenciesUnavailable" for effect in started.effects)
        assert not apps.is_app_running(dependent)

        assert (await operate(other_dependency, "start")).status == "succeeded"
        assert apps.is_app_running(dependent)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_administrative_stop_survives_scanner_cycles_and_restores_eligible_dependents(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    prerequisite = "manual_stop_alarm_prerequisite"
    alarm = "Alarm"
    second_prerequisite = "manual_stop_alarm_second_prerequisite"
    independent = "manual_stop_independent_app"
    direct = [f"manual_stop_direct_{index}" for index in range(9)]
    transitive = [f"manual_stop_transitive_{index}" for index in range(9)]
    source = tmp_path / "manual_stop_lifecycle.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)

    definitions = {
        prerequisite: {"module": source.stem, "class": "HelloWorld"},
        alarm: {
            "module": source.stem,
            "class": "HelloWorld",
            "dependencies": [prerequisite],
        },
        second_prerequisite: {"module": source.stem, "class": "HelloWorld"},
        independent: {"module": source.stem, "class": "HelloWorld"},
        **{
            name: {
                "module": source.stem,
                "class": "HelloWorld",
                "dependencies": [alarm] + ([second_prerequisite] if index == 0 else []),
            }
            for index, name in enumerate(direct)
        },
        **{
            name: {
                "module": source.stem,
                "class": "HelloWorld",
                "dependencies": [direct[index]],
            }
            for index, name in enumerate(transitive)
        },
        "manual_stop_disabled_dependent": {
            "module": source.stem,
            "class": "HelloWorld",
            "dependencies": [alarm],
            "disable": True,
        },
    }
    config = tmp_path / "apps.yaml"
    config.write_text(yaml.safe_dump(definitions))
    app_configs = {name: {**definition, "config_path": config} for name, definition in definitions.items()}

    async with configured_appdaemon(
        app_cfgs=app_configs,
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        assert all(apps.is_app_running(name) for name in [prerequisite, alarm, second_prerequisite, *direct, *transitive, independent])
        initial = {
            name: apps.objects[name]
            for name in [
                prerequisite,
                alarm,
                second_prerequisite,
                *direct,
                *transitive,
                independent,
            ]
        }
        initial_mtime = apps.config_filecheck.mtimes[config]

        async def operate(app_name: str, action: str):
            managed = apps.objects.get(app_name)
            app_config = apps.app_config.root[app_name]
            impact = apps.get_lifecycle_impact(app_name, action)
            completed = asyncio.Event()

            async def no_op() -> None:
                pass

            async def on_complete(_operation) -> None:
                completed.set()

            operation = await apps.submit_lifecycle_operation(
                app_name,
                action,
                managed.id if managed is not None else None,
                app_config._lifecycle_revision,
                uuid.uuid4().hex,
                impact_revision=impact["impact_revision"],
                origin="Admin stream",
                before_execute=no_op,
                on_accepted=no_op,
                on_complete=on_complete,
            )
            await asyncio.wait_for(completed.wait(), timeout=5)
            return operation

        caplog.set_level(logging.INFO, logger="AppDaemon")
        caplog.clear()
        assert (await operate(independent, "stop")).status == "succeeded"
        stop_plan = apps.get_lifecycle_impact(alarm, "stop")
        assert set(stop_plan["to_stop"]) == set(direct + transitive)
        stopped = await operate(alarm, "stop")
        assert stopped.status == "succeeded"
        assert all(effect.status == "succeeded" for effect in stopped.effects)
        assert any("Administrative application stop requested for 'Alarm'" in record.getMessage() for record in caplog.records)
        assert sum("because prerequisite 'Alarm' is unavailable" in record.getMessage() for record in caplog.records) == len(direct + transitive)

        affected = [alarm, *direct, *transitive]
        assert all(not apps.is_app_running(name) for name in affected)
        assert apps.objects[alarm] is initial[alarm]
        assert not apps.objects[alarm].running
        assert all(name not in apps.objects for name in [*direct, *transitive])
        assert alarm in apps.manually_stopped_apps
        assert independent in apps.manually_stopped_apps
        assert all(apps.dependency_stopped_by.get(name) for name in direct + transitive)
        assert "manual_stop_disabled_dependent" not in apps.objects
        assert (await operate(second_prerequisite, "stop")).status == "succeeded"

        changed = dict(definitions)
        changed[direct[1]] = {**definitions[direct[1]], "revision": 1}
        config.write_text(yaml.safe_dump(changed))
        os.utime(config, (initial_mtime + 1, initial_mtime + 1))
        caplog.clear()
        await apps.check_app_updates()
        restarted_by_scan = [name for name in affected if apps.is_app_running(name)]
        assert not restarted_by_scan, f"Scanner restarted {restarted_by_scan}:\n{caplog.text}"

        await apps.check_app_updates()
        await apps.check_app_updates(
            plugin_ns=initial[alarm].object.namespace,
            mode=UpdateMode.PLUGIN_RESTART,
        )
        restarted_by_recovery = [name for name in affected if apps.is_app_running(name)]
        assert not restarted_by_recovery, f"Scanner recovery restarted {restarted_by_recovery}:\n{caplog.text}"
        assert all(not apps.is_app_running(name) for name in affected)
        assert apps.objects[alarm] is initial[alarm]
        assert independent in apps.manually_stopped_apps
        assert apps.objects[independent] is initial[independent]
        assert not apps.objects[independent].running
        assert not apps.is_app_running(second_prerequisite)
        assert apps.objects[second_prerequisite] is initial[second_prerequisite]

        started = await operate(alarm, "start")
        assert started.status == "partial"
        assert any(effect.app == direct[0] and effect.status == "blocked" and effect.diagnostic == "DependenciesUnavailable" for effect in started.effects)
        assert apps.is_app_running(alarm)
        assert apps.objects[alarm].id == initial[alarm].id
        for index in range(1, len(direct)):
            assert apps.is_app_running(direct[index])
            assert apps.is_app_running(transitive[index])
            assert apps.objects[direct[index]] is not initial[direct[index]]
            assert apps.objects[transitive[index]] is not initial[transitive[index]]
        assert not apps.is_app_running(direct[0])
        assert not apps.is_app_running(transitive[0])
        assert any("prerequisites remain unavailable" in record.getMessage() for record in caplog.records)
        assert "manual_stop_disabled_dependent" not in apps.objects
        assert independent in apps.manually_stopped_apps
        assert apps.objects[independent] is initial[independent]
        assert not apps.objects[independent].running

        second_started = await operate(second_prerequisite, "start")
        assert second_started.status == "succeeded"
        assert apps.is_app_running(direct[0])
        assert apps.is_app_running(transitive[0])
        assert apps.objects[direct[0]] is not initial[direct[0]]
        assert apps.objects[transitive[0]] is not initial[transitive[0]]
        assert not apps.is_app_running(independent)
        assert not apps.is_app_running("manual_stop_disabled_dependent")
        assert apps.objects[independent] is initial[independent]
        assert apps.objects[prerequisite] is initial[prerequisite]
        assert apps.objects[second_prerequisite].id == initial[second_prerequisite].id


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_external_lifecycle_rejects_stale_config_and_conflicting_requests(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        managed = apps.objects[APP_NAME]
        original_config = apps.app_config.root[APP_NAME]
        completed = asyncio.Event()

        async def replace_config() -> None:
            apps.app_config.root[APP_NAME] = AppConfig.model_validate(original_config.model_dump(by_alias=True))

        async def no_op() -> None:
            pass

        async def on_complete(_operation) -> None:
            completed.set()

        stale = await apps.submit_lifecycle_operation(
            APP_NAME,
            "stop",
            managed.id,
            original_config._lifecycle_revision,
            uuid.uuid4().hex,
            before_execute=replace_config,
            on_accepted=no_op,
            on_complete=on_complete,
        )
        await asyncio.wait_for(completed.wait(), timeout=2)
        assert stale.status == "stale"
        assert managed.running

        entered = asyncio.Event()
        release = asyncio.Event()
        completed.clear()

        async def pause_execution() -> None:
            entered.set()
            await release.wait()

        active = await apps.submit_lifecycle_operation(
            APP_NAME,
            "stop",
            managed.id,
            apps.app_config.root[APP_NAME]._lifecycle_revision,
            uuid.uuid4().hex,
            before_execute=pause_execution,
            on_accepted=no_op,
            on_complete=on_complete,
        )
        await asyncio.wait_for(entered.wait(), timeout=2)
        with pytest.raises(LifecycleRequestRejected, match="Another lifecycle operation"):
            await apps.submit_lifecycle_operation(
                APP_NAME,
                "stop",
                managed.id,
                apps.app_config.root[APP_NAME]._lifecycle_revision,
                uuid.uuid4().hex,
                before_execute=no_op,
                on_accepted=no_op,
                on_complete=on_complete,
            )
        assert active.status == "pending"
        release.set()
        await asyncio.wait_for(completed.wait(), timeout=2)
        assert active.status == "succeeded"
        assert not managed.running and managed.manually_stopped


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_failed_termination_blocks_replacement_generation(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        retiring = apps.objects[APP_NAME]

        async def fail_termination(_self):
            raise RuntimeError("termination failed")

        monkeypatch.setattr(type(retiring.object), "terminate", fail_termination, raising=False)

        assert not await apps.stop_app(APP_NAME, delete=True)
        assert apps.objects[APP_NAME] is retiring
        assert retiring.retiring
        assert retiring.running
        assert apps.lifecycle_operations[-1].status == "failed"

        await apps.restart_app(APP_NAME)
        assert apps.objects[APP_NAME] is retiring
        assert retiring.running
        restart = next(operation for operation in reversed(apps.lifecycle_operations) if operation.requested == "restart")
        assert restart.status == "blocked"
        monkeypatch.undo()


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_observable_lifecycle_cycle_is_rejected(
    configured_appdaemon: ConfiguredAppDaemonFunc,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        current = apps.objects[APP_NAME]
        token = _lifecycle_path.set((APP_NAME, "nested_app"))
        try:
            await apps.restart_app(APP_NAME)
        finally:
            _lifecycle_path.reset(token)

        restart = next(operation for operation in reversed(apps.lifecycle_operations) if operation.requested == "restart")
        assert restart.status == "conflict"
        assert restart.diagnostic == "LifecycleCycleError"
        assert apps.objects[APP_NAME] is current


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_independent_lifecycle_operations_do_not_wait_for_each_other_or_scanner(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configs = {
        APP_NAME: {"module": "hello", "class": "HelloWorld"},
        OTHER_APP: {"module": "hello", "class": "HelloWorld"},
    }
    async with configured_appdaemon(app_cfgs=configs) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        for app_name in configs:
            assert await apps.stop_app(app_name, delete=True)

        entered = {name: asyncio.Event() for name in configs}
        release = {name: asyncio.Event() for name in configs}
        original_initialize = apps.initialize_app

        async def gated_initialize(app_name: str) -> None:
            entered[app_name].set()
            await release[app_name].wait()
            await original_initialize(app_name)

        monkeypatch.setattr(apps, "initialize_app", gated_initialize)
        starts = [asyncio.create_task(apps._start_configured_app(app_name)) for app_name in configs]
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in entered.values())),
            timeout=1,
        )
        for event in release.values():
            event.set()
        await asyncio.gather(*starts)
        assert all(apps.is_app_running(app_name) for app_name in configs)

        assert await apps.stop_app(APP_NAME, delete=True)
        assert await apps.stop_app(OTHER_APP)
        assert not apps._scanner_active
        scanner_entered = asyncio.Event()
        scanner_release = asyncio.Event()
        original_stop_apps = apps._stop_apps

        async def pause_scanner(*args, **kwargs):
            scanner_entered.set()
            await scanner_release.wait()
            return await original_stop_apps(*args, **kwargs)

        monkeypatch.setattr(apps, "_stop_apps", pause_scanner)
        scanner = asyncio.create_task(apps.check_app_updates())
        try:
            await asyncio.wait_for(scanner_entered.wait(), timeout=1)
            await asyncio.wait_for(apps._start_configured_app(OTHER_APP), timeout=1)
            assert apps.is_app_running(OTHER_APP)
        finally:
            scanner_release.set()
            await asyncio.wait_for(scanner, timeout=3)


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_overlapping_scanner_requests_run_one_plan_at_a_time(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        entered = asyncio.Event()
        release = asyncio.Event()
        active_passes = 0
        maximum_active_passes = 0
        original_pass = apps._run_app_update_pass

        async def track_pass(request):
            nonlocal active_passes, maximum_active_passes
            active_passes += 1
            maximum_active_passes = max(maximum_active_passes, active_passes)
            try:
                if not entered.is_set():
                    entered.set()
                    await release.wait()
                return await original_pass(request)
            finally:
                active_passes -= 1

        monkeypatch.setattr(apps, "_run_app_update_pass", track_pass)
        first = asyncio.create_task(apps.check_app_updates())
        await asyncio.wait_for(entered.wait(), timeout=1)
        second = asyncio.create_task(apps.check_app_updates())
        await asyncio.sleep(0)
        assert not second.done()
        assert len(apps._pending_scanner_requests) == 1

        release.set()
        await asyncio.gather(first, second)
        assert maximum_active_passes == 1
        assert not apps._scanner_active


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_cancelled_scanner_plan_releases_queued_requests(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        entered = asyncio.Event()
        release = asyncio.Event()
        original_pass = apps._run_app_update_pass

        async def pause_first_pass(request):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await original_pass(request)

        monkeypatch.setattr(apps, "_run_app_update_pass", pause_first_pass)
        first = asyncio.create_task(apps.check_app_updates())
        await asyncio.wait_for(entered.wait(), timeout=1)
        second = asyncio.create_task(apps.check_app_updates())
        await asyncio.sleep(0)
        assert not second.done()

        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, timeout=3)
        assert not apps._scanner_active


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_scanner_replans_after_generation_changes_during_planning(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "scanner_generation_plan.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_config = {"module": source.stem, "class": "HelloWorld"}
    config.write_text(yaml.safe_dump({APP_NAME: app_config}))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**app_config, "config_path": config}},
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        initial = apps.objects[APP_NAME]
        initial_mtime = apps.config_filecheck.mtimes[config]
        config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "revision": 1}}))
        os.utime(config, (initial_mtime + 1, initial_mtime + 1))

        planning = asyncio.Event()
        release = asyncio.Event()
        original_handle_sequence = apps._handle_sequence_change

        async def pause_after_config_plan(*args, **kwargs):
            await original_handle_sequence(*args, **kwargs)
            if not planning.is_set():
                planning.set()
                await release.wait()

        monkeypatch.setattr(apps, "_handle_sequence_change", pause_after_config_plan)
        scanner = asyncio.create_task(apps.check_app_updates())
        try:
            await asyncio.wait_for(planning.wait(), timeout=1)
            assert await apps.stop_app(APP_NAME, delete=True)
            assert await apps.create_app_object(APP_NAME) is not None
            await apps.start_app(APP_NAME)
            replacement = apps.objects[APP_NAME]
            assert replacement is not initial and replacement.running
        finally:
            release.set()
            await asyncio.wait_for(scanner, timeout=3)

        assert apps.objects[APP_NAME] is replacement
        assert replacement.running


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("change", ["config", "source"])
@pytest.mark.asyncio(loop_scope="session")
async def test_scanner_replans_when_inputs_change_during_a_plan(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    source = tmp_path / "scanner_plan_app.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_config = {"module": source.stem, "class": "HelloWorld"}
    config.write_text(yaml.safe_dump({APP_NAME: app_config}))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**app_config, "config_path": config}},
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        original = apps.objects[APP_NAME]

        if change == "config":
            initial_mtime = apps.config_filecheck.mtimes[config]
            config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "revision": 1}}))
            os.utime(config, (initial_mtime + 1, initial_mtime + 1))
        else:
            initial_mtime = apps.python_filecheck.mtimes[source]
            source.write_text(source.read_text() + "\n# scanner plan revision 1\n")
            os.utime(source, (initial_mtime + 1, initial_mtime + 1))

        scanner_entered = asyncio.Event()
        scanner_release = asyncio.Event()
        original_stop_apps = apps._stop_apps
        stop_results: list[bool] = []
        original_stop = apps.stop_app

        async def pause_first_stop(*args, **kwargs):
            if not scanner_entered.is_set():
                scanner_entered.set()
                await scanner_release.wait()
            return await original_stop_apps(*args, **kwargs)

        async def count_stop(app_name: str, *, delete: bool = False) -> bool:
            result = await original_stop(app_name, delete=delete)
            stop_results.append(result)
            return result

        monkeypatch.setattr(apps, "_stop_apps", pause_first_stop)
        monkeypatch.setattr(apps, "stop_app", count_stop)
        scanner = asyncio.create_task(apps.check_app_updates())
        try:
            await asyncio.wait_for(scanner_entered.wait(), timeout=1)
            if change == "config":
                latest_config = {**app_config, "revision": 2}
                config.write_text(yaml.safe_dump({APP_NAME: latest_config}))
                os.utime(config, (initial_mtime + 2, initial_mtime + 2))
            else:
                source.write_text(source.read_text() + "\n# scanner plan revision 2\n")
                os.utime(source, (initial_mtime + 2, initial_mtime + 2))
        finally:
            scanner_release.set()
            await asyncio.wait_for(scanner, timeout=3)

        replacement = apps.objects[APP_NAME]
        assert stop_results == [True]
        assert replacement is not original
        assert replacement.running
        if change == "config":
            assert apps.app_config.root[APP_NAME].revision == 2


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_manual_stop_conflicts_with_a_reserved_scanner_transition(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "scanner_conflict_app.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_config = {"module": source.stem, "class": "HelloWorld"}
    config.write_text(yaml.safe_dump({APP_NAME: app_config}))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**app_config, "config_path": config}},
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        original = apps.objects[APP_NAME]
        initial_mtime = apps.config_filecheck.mtimes[config]
        config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "revision": 1}}))
        os.utime(config, (initial_mtime + 1, initial_mtime + 1))

        scanner_entered = asyncio.Event()
        scanner_release = asyncio.Event()
        original_stop_apps = apps._stop_apps
        stop_results: list[bool] = []
        original_stop = apps.stop_app

        async def pause_scanner(*args, **kwargs):
            scanner_entered.set()
            await scanner_release.wait()
            return await original_stop_apps(*args, **kwargs)

        async def count_stop(app_name: str, *, delete: bool = False) -> bool:
            result = await original_stop(app_name, delete=delete)
            stop_results.append(result)
            return result

        monkeypatch.setattr(apps, "_stop_apps", pause_scanner)
        monkeypatch.setattr(apps, "stop_app", count_stop)
        scanner = asyncio.create_task(apps.check_app_updates())
        try:
            await asyncio.wait_for(scanner_entered.wait(), timeout=1)
            assert not await apps.stop_app(APP_NAME)
            assert apps.lifecycle_operations[-1].status == "conflict"
        finally:
            scanner_release.set()
            await asyncio.wait_for(scanner, timeout=3)

        replacement = apps.objects[APP_NAME]
        assert stop_results == [False, True]
        assert replacement is not original
        assert replacement.running
        assert not replacement.manually_stopped


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.parametrize("failure", ["termination", "cleanup"])
@pytest.mark.asyncio(loop_scope="session")
async def test_scanner_update_does_not_replace_an_app_after_stop_failure(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    source = tmp_path / "scanner_failed_stop.py"
    copyfile(Path(__file__).parents[1] / "conf/apps/hello.py", source)
    config = tmp_path / "apps.yaml"
    app_config = {"module": source.stem, "class": "HelloWorld"}
    config.write_text(yaml.safe_dump({APP_NAME: app_config}))

    async with configured_appdaemon(
        app_cfgs={APP_NAME: {**app_config, "config_path": config}},
        extra_ad_cfg={"app_dir": tmp_path},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        retiring = apps.objects[APP_NAME]
        initial_mtime = apps.config_filecheck.mtimes[config]
        config.write_text(yaml.safe_dump({APP_NAME: {**app_config, "revision": 1}}))
        os.utime(config, (initial_mtime + 1, initial_mtime + 1))

        if failure == "termination":

            async def fail_termination():
                raise RuntimeError("termination failed")

            monkeypatch.setattr(retiring.object, "terminate", fail_termination, raising=False)
        else:
            original_clear = ad.callbacks.clear_callbacks

            def fail_cleanup(*_args, **_kwargs):
                raise RuntimeError("cleanup failed")

            monkeypatch.setattr(ad.callbacks, "clear_callbacks", fail_cleanup)

        await apps.check_app_updates()

        if failure == "termination":
            monkeypatch.setattr(retiring.object, "terminate", None, raising=False)
        else:
            monkeypatch.setattr(ad.callbacks, "clear_callbacks", original_clear)

        assert apps.objects[APP_NAME] is retiring
        assert retiring.running
        assert retiring.retiring
        assert apps.lifecycle_operations[-1].status == "failed"


@pytest.mark.ci
@pytest.mark.functional
@pytest.mark.asyncio(loop_scope="session")
async def test_cleanup_failure_is_reported_after_other_resources_are_cleaned(
    configured_appdaemon: ConfiguredAppDaemonFunc,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with configured_appdaemon(
        app_cfgs={APP_NAME: {"module": "hello", "class": "HelloWorld"}},
    ) as (ad, _):
        await ad.utility.app_update_event.wait()
        apps = ad.app_management
        managed = apps.objects[APP_NAME]

        async def callback(*_args, **_kwargs):
            pass

        await managed.object.listen_event(callback, "cleanup-failure-event")
        await managed.object.run_in(callback, 600)
        managed.object.register_service("cleanup/failure", callback)
        pending = asyncio.get_running_loop().create_future()
        ad.futures.add_future(APP_NAME, pending, managed.id)
        original_clear = ad.callbacks.clear_callbacks

        async def fail_callback_cleanup(*_args, **_kwargs):
            raise RuntimeError("callback cleanup failed")

        monkeypatch.setattr(ad.callbacks, "clear_callbacks", fail_callback_cleanup)

        assert not await apps.stop_app(APP_NAME, delete=True)
        assert apps.objects[APP_NAME] is managed
        assert managed.retiring
        assert pending.cancelled()
        assert APP_NAME not in ad.sched.schedule
        assert not ad.services.list_app_services(APP_NAME)
        assert apps.lifecycle_operations[-1].status == "failed"
        monkeypatch.setattr(ad.callbacks, "clear_callbacks", original_clear)
