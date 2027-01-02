import asyncio
import hashlib
import json
import logging
from importlib.metadata import EntryPoint, PackagePath
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from appdaemon.extensions import (
    ExtensionConfig,
    ExtensionContext,
    ExtensionManager,
    ExtensionRecord,
    PendingHTTPRoute,
)
from appdaemon.http import HTTP
from appdaemon.storage import Storage

pytestmark = [pytest.mark.ci, pytest.mark.unit]


def inspection_ad(tmp_path, text="appdaemon: {}\nextensions:\n  example:\n    enabled: true\n"):
    ad = fake_ad(tmp_path)
    ad.config_file = str(tmp_path / "appdaemon.yaml")
    Path(ad.config_file).write_bytes(text.encode())
    ad.storage = Storage(tmp_path)
    ad.extensions = make_manager(ad, [])
    ad.extensions.extension_config = {"example": ExtensionConfig(enabled=True)}
    ad.extensions.records = {"example": ExtensionRecord(id="example", name="Example", version="1", status="active")}
    return ad


@pytest.mark.parametrize(
    "text",
    [
        "# owner comment\nappdaemon: {}\n...",
        "appdaemon: {}\nextensions: {}\n",
        "appdaemon: {}\nextensions: {example: {other: value}}\n",
        "appdaemon: {}\nextensions:\n  example:\n    # preserved comment\n    other: !secret value\n",
        "appdaemon: {}\r\nextensions:\r\n  example:\r\n    enabled: false # owner comment\r\n    other: !env_var PRIVATE\r\n",
    ],
)
def test_extension_intent_edits_preserve_unrelated_yaml(text):
    import yaml
    from appdaemon.stream.extension_management import _change_enabled
    from appdaemon.utils.file.yaml import _RoundTripLoader

    changed = _change_enabled(text, "example", True)
    before = yaml.load(text, Loader=_RoundTripLoader)
    after = yaml.load(changed, Loader=_RoundTripLoader)
    assert after["extensions"]["example"]["enabled"] is True
    after["extensions"]["example"].pop("enabled")
    if "extensions" not in before:
        after.pop("extensions")
    elif "example" not in before["extensions"]:
        after["extensions"].pop("example")
    else:
        before["extensions"]["example"].pop("enabled", None)
    assert before == after
    for line in text.splitlines():
        if "enabled:" not in line and line not in {"extensions: {}", "appdaemon: {}\nextensions:"} and "extensions: {" not in line:
            assert line in changed
    assert changed.count("\r\n") == changed.count("\n") if "\r\n" in text else "\r" not in changed


@pytest.mark.parametrize(
    "text",
    [
        "extensions: {example: {enabled: true, enabled: false}}",
        "extensions: {example: {enabled: 'false'}}",
        "base: &settings {enabled: true}\nextensions: {example: *settings}",
        "base: &flag true\nextensions: {example: {enabled: *flag}}",
        "extensions: &extensions {example: {enabled: true}}",
        "extensions: {example: &settings {enabled: true}}",
        "extensions: {example: !secret SETTINGS}",
        "extensions: {example: {<<: {enabled: true}}}",
    ],
)
def test_extension_intent_rejects_ambiguous_provenance(text):
    from appdaemon.stream.adstream import MutationError
    from appdaemon.stream.extension_management import _change_enabled

    with pytest.raises(MutationError):
        _change_enabled(text, "example", False)


@pytest.mark.asyncio
async def test_extension_inventory_separates_runtime_and_persisted_intent(tmp_path):
    from appdaemon.stream.extension_management import _persist, inventory

    ad = inspection_ad(tmp_path)
    for status in ("discovered", "disabled", "failed", "incompatible"):
        ad.extensions.records[status] = ExtensionRecord(id=status, name=status, version="1", status=status)
    snapshot = await inventory(ad, frozenset())
    resources = ad.extensions.active_contexts
    acknowledged = _persist(ad, "example", False, snapshot["config_revision"])
    changed = await inventory(ad, frozenset())
    row = next(item for item in changed["extensions"] if item["id"] == "example")
    assert row["status"] == "active" and row["configured_enabled"] is False
    assert row["restart_required"] is True and acknowledged["runtime_changed"] is False
    assert ad.extensions.active_contexts is resources
    assert ad.extensions.extension_config["example"].enabled is True
    assert {item["status"] for item in changed["extensions"]} == {"active", "discovered", "disabled", "failed", "incompatible"}
    restored = _persist(ad, "example", True, changed["config_revision"])
    assert restored["restart_required"] is False


@pytest.mark.asyncio
async def test_extension_inventory_adds_and_removes_only_authoritative_configuration(tmp_path):
    from appdaemon.stream.extension_management import inventory

    ad = inspection_ad(tmp_path)
    ad.extensions.extension_config["missing"] = ExtensionConfig(enabled=True)
    path = Path(ad.config_file)
    path.write_text("extensions: {missing: {enabled: true}}\n")
    snapshot = await inventory(ad, frozenset())
    assert [item["id"] for item in snapshot["extensions"]] == ["example", "missing"]
    assert snapshot["extensions"][1]["status"] == "not_discovered"
    path.write_text("extensions: {}\n")
    assert [item["id"] for item in (await inventory(ad, frozenset()))["extensions"]] == ["example"]
    path.write_text("extensions: !secret SETTINGS\n")
    unavailable = await inventory(ad, frozenset())
    assert unavailable["configuration_available"] is False and unavailable["config_revision"] is None


def test_extension_intent_preserves_mode_and_rejects_detected_concurrent_edits(tmp_path, monkeypatch):
    from appdaemon.stream import extension_management as module
    from appdaemon.stream.adstream import MutationError

    ad = inspection_ad(tmp_path)
    path = Path(ad.config_file)
    path.chmod(0o600)
    revision = hashlib.sha256(path.read_bytes()).hexdigest()
    module._persist(ad, "example", False, revision)
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(MutationError, match="Configuration changed"):
        module._persist(ad, "example", True, revision)
    revision = hashlib.sha256(path.read_bytes()).hexdigest()
    external = path.read_bytes() + b"# concurrent owner edit\n"
    monkeypatch.setattr(module.os, "fsync", lambda descriptor: path.write_bytes(external))
    with pytest.raises(MutationError, match="Configuration changed"):
        module._persist(ad, "example", True, revision)
    assert path.read_bytes() == external
    assert sorted(item.name for item in tmp_path.iterdir()) == ["appdaemon.yaml"]


@pytest.mark.asyncio
async def test_extension_enablement_authorizes_and_protects_admin(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from appdaemon.authorization import AuthenticationRequired, AuthorizationDenied
    from appdaemon.stream import extension_management as module
    from appdaemon.stream.adstream import MutationError

    ad = inspection_ad(tmp_path)
    ad.auth = object()
    handler = SimpleNamespace(AD=ad, auth_context=SimpleNamespace(method="session"), source="test")
    payload = {"extension": "example", "enabled": False, "config_revision": hashlib.sha256(Path(ad.config_file).read_bytes()).hexdigest()}
    denied = AsyncMock(side_effect=AuthorizationDenied("Administrator required"))
    monkeypatch.setattr(module, "authorize", denied)
    with pytest.raises(AuthorizationDenied):
        await module.set_enabled(handler, payload)
    assert b"enabled: true" in Path(ad.config_file).read_bytes()
    authorized = AsyncMock()
    monkeypatch.setattr(module, "authorize", authorized)
    result = await module.set_enabled(handler, payload)
    assert result["configured_enabled"] is False and result["runtime_changed"] is False
    authorized.assert_awaited_once()
    with pytest.raises(MutationError, match="cannot disable itself"):
        await module.set_enabled(handler, {**payload, "extension": "admin"})
    handler.auth_context.method = "legacy.authenticated"
    with pytest.raises(AuthenticationRequired):
        await module.set_enabled(handler, payload)


@pytest.mark.asyncio
async def test_extension_enablement_cancellation_keeps_write_reservation(tmp_path, monkeypatch):
    import threading
    from unittest.mock import AsyncMock

    from appdaemon.stream import extension_management as module

    ad = inspection_ad(tmp_path)
    ad.auth = object()
    handler = SimpleNamespace(AD=ad, auth_context=SimpleNamespace(method="session"), source="test")
    payload = {"extension": "example", "enabled": False, "config_revision": hashlib.sha256(Path(ad.config_file).read_bytes()).hexdigest()}
    started = threading.Event()
    released = threading.Event()
    persist = module._persist

    def writing(*args):
        started.set()
        assert released.wait(3)
        return persist(*args)

    monkeypatch.setattr(module, "authorize", AsyncMock())
    monkeypatch.setattr(module, "_persist", writing)
    task = asyncio.create_task(module.set_enabled(handler, payload))
    assert await asyncio.to_thread(started.wait, 3)
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert ad.extensions.configuration_lock.locked() and not task.done()
    released.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not ad.extensions.configuration_lock.locked()
    assert b"enabled: false" in Path(ad.config_file).read_bytes()


def test_extension_details_allowlist_metadata_and_owned_routes(tmp_path):
    from appdaemon.extensions import ExtensionManifest, NavigationContribution
    from appdaemon.stream.extension_management import details

    ad = inspection_ad(tmp_path)
    record = ad.extensions.records["example"]
    record.error = "credentials: secret"
    record.diagnostic = "ActivationFailed:start:RuntimeError"
    record.manifest = ExtensionManifest(
        id="example",
        manifest_version=1,
        metadata={
            "author": "Author",
            "license": "Apache-2.0",
            "password": "secret",
            "homepage": "https://example.test/project?token=secret",
            "repository": "https://user:secret@example.test/project",
        },
        navigation=(
            NavigationContribution(id="allowed", label="Allowed", path="/", group="Extensions", order=0),
            NavigationContribution(id="restricted", label="Restricted", path="/private", group="Extensions", order=0, capabilities=frozenset({"state.write"})),
        ),
    )
    distribution = FakeDistribution(tmp_path)
    distribution.requires = ["requests>=2", "private-package @ https://user:secret@example.test/file.whl"]
    record.entry_point = EntryPoint(name="example", value="example:extension", group="appdaemon.extensions")._for(distribution)
    ad.extensions.committed_routes = {("GET", "/example/"): "example", ("GET", "/other/"): "other"}
    result = details(ad, {"extension": "example"}, frozenset({"state.read"}))
    assert "secret" not in json.dumps(result) and "credentials" not in json.dumps(result)
    assert result["links"] == [{"label": "homepage", "url": "https://example.test/project"}]
    assert result["routes"] == [{"method": "GET", "path": "/example/"}]
    assert [item["id"] for item in result["navigation"]] == ["allowed"]
    assert result["python_dependencies"][1] == {"name": "private-package", "specifier": ""}
    assert result["registered_capabilities"] is None


@pytest.mark.asyncio
async def test_failed_extension_discovery_retains_safe_stable_inventory(tmp_path, monkeypatch):
    from appdaemon.stream.extension_management import inventory

    ad = inspection_ad(tmp_path)
    entry = EntryPoint(name="broken", value="broken:extension", group="appdaemon.extensions")._for(FakeDistribution(tmp_path))
    monkeypatch.setattr("appdaemon.extensions.importlib.metadata.entry_points", lambda **kwargs: [entry])
    def failed(entry_point):
        raise ValueError("credential=fixture-private")
    monkeypatch.setattr(ad.extensions, "_discover_entry_point", failed)
    ad.extensions._discover()
    first = await inventory(ad, frozenset())
    row = next(item for item in first["extensions"] if item["id"].startswith("discovery:"))
    assert row["status"] == "failed" and row["diagnostic"] == "DiscoveryFailed:ValueError"
    assert not row["mutable"] and row["open_path"] is None
    assert "fixture-private" not in json.dumps(first)
    ad.extensions._discover()
    assert [item["id"] for item in (await inventory(ad, frozenset()))["extensions"]] == [item["id"] for item in first["extensions"]]


@pytest.mark.asyncio
async def test_extension_lifecycle_logging(monkeypatch, tmp_path, caplog):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    ad.http.app = web.Application()
    manager = make_manager(ad, [])
    manager.extension_config = {
        "enabled": ExtensionConfig(enabled=True, password="config-secret"),
        "broken": ExtensionConfig(enabled=True),
    }

    class Extension:
        async def initialize(self, context):
            async def status(request):
                return web.Response()

            context.register_http_endpoint("GET", "/enabled/status", status, auth="none")

        async def start(self):
            pass

        async def stop(self):
            pass

    class TestEntry:
        def __init__(self, name, manifest, extension=None):
            self.name = name
            self.module = name
            self.value = f"{name}:extension"
            self.dist = FakeDistribution(tmp_path / name)
            self.extension = extension
            package = self.dist.root / name
            package.mkdir(parents=True)
            (package / "manifest.toml").write_text(manifest, encoding="utf-8")
            if name == "enabled":
                (package / "dist").mkdir()
                (package / "dist" / "index.html").write_text("ok", encoding="utf-8")

        def load(self):
            assert self.extension is not None, "Inactive extension was loaded"
            return self.extension

    entries = [
        TestEntry(
            "enabled",
            '[extension]\nid="enabled"\nmanifest_version=1\n'
            '[web]\npath="/enabled"\ndirectory="dist"\n',
            Extension(),
        ),
        TestEntry("disabled", '[extension]\nid="disabled"\nmanifest_version=1\n'),
        TestEntry(
            "incompatible",
            '[extension]\nid="incompatible"\nmanifest_version=1\ncompatible_appdaemon=">=999"\n',
        ),
        TestEntry("broken", '[extension]\nid="broken"\nmanifest_version=99\n'),
    ]
    monkeypatch.setattr("appdaemon.extensions.importlib.metadata.entry_points", lambda **kwargs: entries)
    caplog.set_level(logging.DEBUG, logger=manager.logger.name)

    manager._discover()
    await manager.activate_all()
    await manager.stop()

    messages = [(record.levelno, record.getMessage()) for record in caplog.records]
    assert (logging.INFO, "Discovered AppDaemon extension enabled 0.1.0") in messages
    assert (logging.INFO, "Discovered AppDaemon extension disabled 0.1.0") in messages
    assert (logging.INFO, "AppDaemon extension disabled is disabled") in messages
    assert (logging.INFO, "Initializing AppDaemon extension enabled") in messages
    assert (logging.INFO, "Activated AppDaemon extension enabled 0.1.0 at /enabled") in messages
    assert (logging.INFO, "Stopping AppDaemon extension enabled") in messages
    assert (logging.INFO, "AppDaemon extensions: 4 discovered, 1 active, 1 disabled, 2 failed") in messages
    assert any(level == logging.WARNING and "incompatible" in message for level, message in messages)
    assert any(level == logging.ERROR and "broken" in message for level, message in messages)
    assert any(level == logging.DEBUG and "manifest" in message.lower() for level, message in messages)
    assert any(level == logging.DEBUG and "route" in message.lower() for level, message in messages)
    assert "config-secret" not in caplog.text


@pytest.mark.asyncio
async def test_extension_failure_logs_do_not_expose_config(monkeypatch, tmp_path, caplog):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    manager = make_manager(ad, [])

    class Extension:
        async def initialize(self, context):
            def cleanup():
                raise RuntimeError("callback-secret")

            context.add_cleanup(cleanup)
            raise RuntimeError(context.config["password"])

        async def stop(self):
            raise RuntimeError("cleanup-secret")

    class Entry:
        @staticmethod
        def load():
            return Extension()

    record = ExtensionRecord(id="test", name="Test", version="1", status="discovered", entry_point=Entry())
    manager.records = {"test": record}
    manager.extension_config = {"test": ExtensionConfig(enabled=True, password="config-secret")}
    caplog.set_level(logging.DEBUG)

    await manager.activate_all()

    assert record.status == "failed"
    assert any(item.levelno == logging.ERROR and "test" in item.getMessage() for item in caplog.records)
    assert "during initialization (RuntimeError)" in caplog.text
    assert "config-secret" not in caplog.text
    assert "cleanup-secret" not in caplog.text
    assert "callback-secret" not in caplog.text
    assert "1 discovered, 0 active, 0 disabled, 1 failed" in caplog.text


@pytest.mark.asyncio
async def test_extension_empty_startup_summary(monkeypatch, tmp_path, caplog):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    monkeypatch.setattr("appdaemon.extensions.importlib.metadata.entry_points", lambda **kwargs: [])
    caplog.set_level(logging.INFO, logger=manager.logger.name)

    manager._discover()
    await manager.activate_all()

    assert "0 discovered, 0 active, 0 disabled, 0 failed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_missing_configured_extension_warning(monkeypatch, tmp_path, caplog, enabled):
    ad = fake_ad(tmp_path)
    monkeypatch.setattr("appdaemon.extensions.importlib.metadata.entry_points", lambda **kwargs: [])
    caplog.set_level(logging.WARNING, logger="_extensions")

    manager = ExtensionManager(ad, {"missing_extension": {"enabled": enabled, "password": "secret-value"}})
    await manager.activate_all()

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    if enabled:
        assert len(warnings) == 1
        assert "missing_extension" in warnings[0]
        assert "discover" in warnings[0].lower()
    else:
        assert warnings == []
    assert "secret-value" not in caplog.text
    assert manager.records == {}


def test_discovered_incompatible_extension_is_not_reported_missing(monkeypatch, tmp_path, caplog):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    manager.extension_config = {
        "installed": ExtensionConfig(enabled=True),
        "missing_a": ExtensionConfig(enabled=True),
        "missing_b": ExtensionConfig(enabled=True),
        "missing_disabled": ExtensionConfig(enabled=False),
    }

    class TestEntry:
        name = "installed"
        value = "installed:extension"
        dist = FakeDistribution(tmp_path)

    monkeypatch.setattr("appdaemon.extensions.importlib.metadata.entry_points", lambda **kwargs: [TestEntry()])
    monkeypatch.setattr(
        manager,
        "_discover_entry_point",
        lambda ep: ExtensionRecord(id="installed", name="Installed", version="1", status="incompatible"),
    )
    caplog.set_level(logging.WARNING, logger=manager.logger.name)

    manager._discover()

    assert "installed" in manager.records
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "missing_a" in warnings[0]
    assert "missing_b" in warnings[1]
    assert all("installed" not in message and "missing_disabled" not in message for message in warnings)


@pytest.mark.asyncio
async def test_extension_summary_uses_appdaemon_main_log(monkeypatch, tmp_path, make_logging, capsys):
    ad = fake_ad(tmp_path)
    ad.module_debug = type("ModuleDebug", (), {"root": {}})()
    ad.loglevel = "INFO"
    ad.sched = None
    ad.logging = make_logging({"main_log": {"filename": "STDOUT"}})
    ad.logging.AD = ad
    monkeypatch.setattr("appdaemon.extensions.importlib.metadata.entry_points", lambda **kwargs: [])

    manager = ExtensionManager(ad)
    await manager.activate_all()

    assert "AppDaemon extensions: 0 discovered, 0 active, 0 disabled, 0 failed" in capsys.readouterr().out


class FakeMetadata(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class FakeDistribution:
    def __init__(self, root: Path, files: list[str] | None = None, direct_url: dict | None = None):
        self.root = root
        self.files = [PackagePath(path) for path in (files or [])]
        self.metadata = FakeMetadata(
            {
                "Name": "appdaemon-extension-test",
                "Summary": "Test extension",
            }
        )
        self.version = "0.1.0"
        self.requires = []
        self._direct_url = direct_url

    def locate_file(self, path):
        return self.root / str(path)

    def read_text(self, filename):
        if filename == "direct_url.json" and self._direct_url is not None:
            return json.dumps(self._direct_url)
        return None


def fake_ad(tmp_path):
    class FakeLogging:
        def get_child(self, name):
            return logging.getLogger(name)

    class FakeHTTP:
        async def is_authorized(self, request):
            return True

    class FakeAD:
        loop = None
        config_dir = tmp_path
        http = FakeHTTP()
        logging = FakeLogging()

        def own_task(self, task):
            return task

        async def run_in_executor(self, function, *args, **kwargs):
            return await asyncio.to_thread(function, *args, **kwargs)

    return FakeAD()


def storage_context(tmp_path, extension_id="example", name="Example"):
    ad = fake_ad(tmp_path)
    ad.storage = Storage(tmp_path)
    record = ExtensionRecord(id=extension_id, name=name, version="1", status="active")
    return ExtensionContext(ad, record, ExtensionConfig(), ad.http, tmp_path / "extensions" / extension_id)


@pytest.mark.asyncio
async def test_extension_preference_registration_follows_activation_lifecycle(tmp_path):
    import asyncio

    from appdaemon.auth import AuthManager, CredentialSafetyError, PreferenceDefinition

    ad = fake_ad(tmp_path)
    ad.storage = Storage(tmp_path)
    ad.auth = AuthManager(ad.storage)
    ad.loop = asyncio.get_running_loop()
    ad.http.app = web.Application()
    manager = make_manager(ad, [])

    class Extension:
        fail_start = True

        async def initialize(self, context):
            context.register_user_preferences({"compact": PreferenceDefinition(bool)})

        async def start(self):
            if self.fail_start:
                raise RuntimeError("synthetic startup failure")

    class Entry:
        @staticmethod
        def load():
            return Extension()

    record = ExtensionRecord(id="3dashboard", name="Dashboard", version="1", status="discovered", entry_point=Entry())
    await manager._activate(record)
    assert record.status == "failed"
    with pytest.raises(CredentialSafetyError, match="Unregistered"):
        ad.auth._preference_definitions("3dashboard")

    Extension.fail_start = False
    await manager._activate(record)
    assert record.status == "active"
    assert "compact" in ad.auth._preference_definitions("3dashboard")
    await manager.stop()
    with pytest.raises(CredentialSafetyError, match="Unregistered"):
        ad.auth._preference_definitions("3dashboard")


def test_managed_extension_storage_is_lazy_and_uses_stable_identity(tmp_path):
    context = storage_context(tmp_path, "example", "Original name")
    assert not (tmp_path / ".storage").exists()
    assert context.config_dir == tmp_path.resolve()
    assert context.storage_dir == tmp_path / ".storage" / "extensions" / "example"
    (context.storage_dir / "resource").write_text("persistent")
    renamed = storage_context(tmp_path, "example", "New display name")
    assert (renamed.storage_dir / "resource").read_text() == "persistent"
    assert context.shared_storage_dir == renamed.shared_storage_dir == tmp_path / ".storage" / "extensions" / "shared"
    assert not (tmp_path / ".storage" / "extensions" / "other").exists()


@pytest.mark.asyncio
async def test_managed_storage_survives_extension_disable_and_restart(tmp_path):
    ad = fake_ad(tmp_path)
    ad.storage = Storage(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    ad.http = None
    observed = []

    class Extension:
        async def initialize(self, context):
            path = context.storage_dir / "resource"
            if path.exists():
                observed.append(path.read_text())
            else:
                path.write_text("persistent")

    class Entry:
        @staticmethod
        def load():
            return Extension()

    manager = make_manager(ad, [])
    record = ExtensionRecord(id="example", name="Example", version="1", status="discovered", entry_point=Entry())
    manager.records = {"example": record}
    await manager.activate_all()
    assert record.status == "active"
    await manager.stop()

    record.status = "disabled"
    await manager.activate_all()
    assert not manager.active_instances
    assert (tmp_path / ".storage/extensions/example/resource").read_text() == "persistent"

    record.status = "discovered"
    record.name = "Renamed"
    await manager.activate_all()
    assert observed == ["persistent"]
    await manager.stop()


@pytest.mark.parametrize("extension_id", ["shared", "Shared", "../escape", "/absolute", "a/b", ".", "", "a\\b"])
def test_invalid_managed_storage_identifiers_do_not_create_directories(tmp_path, extension_id):
    context = storage_context(tmp_path, extension_id)
    with pytest.raises(ValueError, match="Invalid extension identifier"):
        _ = context.storage_dir
    assert not (tmp_path / ".storage").exists()


@pytest.mark.parametrize("component", ["extensions", "example"])
def test_managed_storage_rejects_symlink_components(tmp_path, component):
    context = storage_context(tmp_path)
    root = tmp_path / ".storage"
    root.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    if component == "example":
        (root / "extensions").mkdir()
        link = root / "extensions" / "example"
    else:
        link = root / "extensions"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        _ = context.storage_dir
    assert not list(target.iterdir())


def test_managed_storage_reports_conflicts_and_permission_errors(tmp_path, monkeypatch):
    context = storage_context(tmp_path)
    root = tmp_path / ".storage"
    root.mkdir()
    (root / "extensions").write_text("conflict")
    with pytest.raises(RuntimeError, match="Cannot create extension storage directory"):
        _ = context.shared_storage_dir
    (root / "extensions").unlink()

    def denied(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "mkdir", denied)
    with pytest.raises(RuntimeError, match="Cannot create extension storage directory.*denied"):
        _ = context.storage_dir


def test_shared_identifier_is_reserved_at_discovery(tmp_path):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    package = tmp_path / "example"
    package.mkdir()
    (package / "manifest.toml").write_text('[extension]\nid="shared"\nmanifest_version=1\n')
    entry = EntryPoint(name="example", value="example:extension", group="appdaemon.extensions")
    entry = entry._for(FakeDistribution(tmp_path))
    with pytest.raises(ValueError, match="reserved"):
        manager._discover_entry_point(entry)


def make_manager(ad, entry_points):
    manager = ExtensionManager.__new__(ExtensionManager)
    manager.ad = ad
    import logging

    manager.logger = logging.getLogger("extensions-test")
    manager.records = {}
    manager.active_instances = {}
    manager.active_contexts = {}
    manager._failed_retirements = {}
    manager.extension_config = {}
    manager.pending_static_handlers = {}
    manager.committed_routes = {}
    manager.discovery_failures = {}
    manager.configuration_lock = asyncio.Lock()
    return manager


def test_editable_direct_url_manifest_fallback_without_import(tmp_path):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    source_root = tmp_path / "source"
    package_dir = source_root / "src" / "appdaemon_extension_test"
    package_dir.mkdir(parents=True)
    (package_dir / "manifest.toml").write_text(
        '[extension]\nid="test"\nmanifest_version=1\n',
        encoding="utf-8",
    )
    dist = FakeDistribution(
        source_root,
        files=[],
        direct_url={"url": source_root.as_uri(), "dir_info": {"editable": True}},
    )
    ep = EntryPoint("test", "appdaemon_extension_test:extension", "appdaemon.extensions")._for(dist)

    located = manager._locate_manifest(ep)

    assert located == (package_dir / "manifest.toml").resolve()


def test_manifest_validation_rejects_directory_traversal(tmp_path):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    package_root = tmp_path / "test-package"
    asset_root = package_root / "dist"
    asset_root.mkdir(parents=True)
    (asset_root / "index.html").write_text("ok", encoding="utf-8")
    record = ExtensionRecord(
        id="test",
        name="Test",
        version="0.1.0",
        status="discovered",
        package_root=package_root,
    )
    from appdaemon.extensions import ExtensionManifest, WebManifest

    record.manifest = ExtensionManifest(
        id="test",
        manifest_version=1,
        web=WebManifest(path="/test", directory="../outside"),
    )

    with pytest.raises(ValueError, match="escapes"):
        manager._validate_manifest(record)


def test_navigation_validation_and_active_filtering(tmp_path):
    from types import SimpleNamespace

    from appdaemon.extensions import ExtensionManifest, WebManifest

    ad = fake_ad(tmp_path)
    ad.auth = SimpleNamespace(list_capabilities=lambda: [{"id": "state.read"}, {"id": "logs.read"}])
    manager = make_manager(ad, [])
    web_manifest = WebManifest("/example", "dist")
    ui = {"navigation": [
        {"id": "second", "label": "Second", "group": "Tools", "path": "/deep", "order": 20, "capabilities": ["state.read", "logs.read"]},
        {"id": "first", "label": "First", "group": "Tools", "path": "/", "order": 10, "icon": "box"},
    ]}
    navigation = manager._parse_navigation(ui, "example", web_manifest)
    manifest = ExtensionManifest(id="example", manifest_version=1, web=web_manifest, navigation=navigation)
    manager.records = {
        "example": ExtensionRecord(id="example", name="Example", version="1", status="active", manifest=manifest),
        "disabled": ExtensionRecord(id="disabled", name="Disabled", version="1", status="disabled", manifest=manifest),
        "failed": ExtensionRecord(id="failed", name="Failed", version="1", status="failed", manifest=manifest),
        "discovered": ExtensionRecord(id="discovered", name="Pending", version="1", status="discovered", manifest=manifest),
    }
    assert manager._parse_navigation(None, "example", web_manifest) == ()
    assert manager.ui_navigation(frozenset({"state.read"})) == [
        {"id": "example:first", "label": "First", "group": "Tools", "path": "/example/", "order": 10, "icon": "box"}
    ]
    assert [item["id"] for item in manager.ui_navigation(frozenset({"state.read", "logs.read"}))] == [
        "example:first", "example:second"
    ]
    manager.records["example"].status = "disabled"
    assert manager.ui_navigation(frozenset({"state.read", "logs.read"})) == []


def test_manifest_discovery_parses_navigation_and_rejects_duplicates(tmp_path):
    from types import SimpleNamespace

    ad = fake_ad(tmp_path)
    ad.auth = SimpleNamespace(list_capabilities=lambda: [{"id": "state.read"}])
    manager = make_manager(ad, [])
    package = tmp_path / "example_package"
    (package / "dist").mkdir(parents=True)
    (package / "dist" / "index.html").write_text("ok", encoding="utf-8")
    manifest_path = package / "manifest.toml"
    base = '[extension]\nid="example"\nmanifest_version=1\n[web]\npath="/example"\ndirectory="dist"\n'
    contribution = '[[ui.navigation]]\nid="main"\nlabel="Main"\ngroup="Tools"\npath="/"\ncapabilities=["state.read"]\n'
    dist = FakeDistribution(tmp_path)
    entry = EntryPoint("example", "example_package:extension", "appdaemon.extensions")._for(dist)
    manifest_path.write_text(base, encoding="utf-8")
    assert manager._discover_entry_point(entry).manifest.navigation == ()
    manifest_path.write_text(base + contribution, encoding="utf-8")
    record = manager._discover_entry_point(entry)
    assert record.manifest.navigation[0].capabilities == frozenset({"state.read"})
    manifest_path.write_text(base + contribution + contribution, encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate"):
        manager._discover_entry_point(entry)


@pytest.mark.parametrize("changes", [
    {"path": "../elsewhere"}, {"path": "/../elsewhere"}, {"path": "//other.example/"},
    {"path": "https://other.example/"}, {"path": "/%2e%2e/secret"}, {"path": "/a?b=c"},
    {"path": "/a//b"}, {"id": "../bad"}, {"label": "<script>"}, {"group": "bad\nname"},
    {"icon": "<svg>"}, {"order": True}, {"capabilities": ["unknown"]},
    {"capabilities": ["state.read", "state.read"]}, {"html": "<script>"},
])
def test_navigation_rejects_invalid_metadata(tmp_path, changes):
    from types import SimpleNamespace

    from appdaemon.extensions import WebManifest

    ad = fake_ad(tmp_path)
    ad.auth = SimpleNamespace(list_capabilities=lambda: [{"id": "state.read"}])
    manager = make_manager(ad, [])
    item = {"id": "view", "label": "View", "group": "Tools", "path": "/"}
    item.update(changes)
    with pytest.raises(ValueError):
        manager._parse_navigation({"navigation": [item]}, "example", WebManifest("/example", "dist"))


def test_navigation_requires_web_root_and_unique_ids(tmp_path):
    from types import SimpleNamespace

    from appdaemon.extensions import WebManifest

    ad = fake_ad(tmp_path)
    ad.auth = SimpleNamespace(list_capabilities=list)
    manager = make_manager(ad, [])
    item = {"id": "view", "label": "View", "group": "Tools", "path": "/"}
    with pytest.raises(ValueError):
        manager._parse_navigation({"navigation": [item]}, "example", None)
    with pytest.raises(ValueError):
        manager._parse_navigation({"navigation": [item, item]}, "example", WebManifest("/example", "dist"))
    with pytest.raises(ValueError):
        manager._parse_navigation({"navigation": [item]}, "example", WebManifest("/example/../other", "dist"))


def test_configuration_contributions_are_nested_filtered_and_active_only(tmp_path):
    from types import SimpleNamespace

    from appdaemon.extensions import ExtensionManifest, WebManifest

    ad = fake_ad(tmp_path)
    ad.auth = SimpleNamespace(list_capabilities=lambda: [{"id": "state.read"}, {"id": "logs.read"}])
    manager = make_manager(ad, [])
    web_manifest = WebManifest("/example", "dist")
    ui = {"configuration": {"version": 1, "items": [
        {"id": "root", "label": "Settings", "children": [
            {"id": "general", "label": "General", "labels": {"de": "Allgemein"}, "path": "/general", "capabilities": ["state.read"], "api": [{"path": "/api/config", "methods": ["GET", "POST"]}]},
            {"id": "advanced", "label": "Advanced", "path": "/advanced", "capabilities": ["logs.read"]},
        ]}
    ]}}
    parsed = manager._parse_configuration(ui, "example", web_manifest)
    manifest = ExtensionManifest(id="example", manifest_version=1, web=web_manifest, configuration=parsed)
    manager.records = {"example": ExtensionRecord(id="example", name="Example", version="1", status="active", manifest=manifest)}
    assert manager.ui_configuration(frozenset()) == []
    visible = manager.ui_configuration(frozenset({"state.read"}))
    assert visible[0]["id"] == "example:root"
    assert visible[0]["children"] == [{
        "id": "example:general", "label": "General", "labels": {"de": "Allgemein"},
        "path": "/example/general", "root": "/example",
        "api": [{"path": "/example/api/config", "methods": ["GET", "POST"]}],
        "order": 0, "capabilities": ["state.read"], "children": [],
    }]
    manager.records["example"].status = "disabled"
    assert manager.ui_configuration(frozenset({"state.read", "logs.read"})) == []


def test_invalid_configuration_does_not_disable_extension(tmp_path, caplog):
    from types import SimpleNamespace

    ad = fake_ad(tmp_path)
    ad.auth = SimpleNamespace(list_capabilities=lambda: [{"id": "state.read"}])
    manager = make_manager(ad, [])
    package = tmp_path / "example_package"
    package.mkdir()
    (package / "dist").mkdir()
    (package / "dist" / "index.html").write_text("ok", encoding="utf-8")
    (package / "manifest.toml").write_text(
        '[extension]\nid="example"\nmanifest_version=1\n'
        '[web]\npath="/example"\ndirectory="dist"\n'
        '[[ui.navigation]]\nid="main"\nlabel="Main"\ngroup="Tools"\npath="/"\n'
        '[ui.configuration]\nversion=1\n'
        '[[ui.configuration.items]]\nid="bad"\nlabel="Bad"\npath="/../admin"\n',
        encoding="utf-8",
    )
    entry = EntryPoint("example", "example_package:extension", "appdaemon.extensions")._for(FakeDistribution(tmp_path))
    record = manager._discover_entry_point(entry)
    assert record.manifest.configuration == ()
    assert len(record.manifest.navigation) == 1
    assert record.status == "disabled"
    assert "Ignoring invalid configuration contribution" in caplog.text


@pytest.mark.parametrize("item", [
    {"id": "bad", "label": "Bad", "path": "/../admin"},
    {"id": "bad", "label": "Bad", "path": "//host"},
    {"id": "bad", "label": "Bad", "path": "/%2e%2e/admin"},
    {"id": "bad", "label": "Bad", "children": "invalid"},
    {"id": "bad", "label": "Bad", "path": "/", "capabilities": ["unknown"]},
    {"id": "bad", "label": "Bad", "path": "/", "api": [{"path": "/../admin", "methods": ["GET"]}]},
    {"id": "bad", "label": "Bad", "path": "/", "api": [{"path": "/api", "methods": ["CONNECT"]}]},
    {"id": "bad", "label": "Bad", "api": [{"path": "/api", "methods": ["GET"]}], "children": [{"id": "child", "label": "Child", "path": "/"}]},
    {"id": "bad", "label": "Bad", "children": [{"id": "bad", "label": "Again", "path": "/"}]},
    {"id": "bad", "label": "Bad"},
])
def test_configuration_rejects_malformed_trees(tmp_path, item):
    from types import SimpleNamespace

    from appdaemon.extensions import WebManifest

    ad = fake_ad(tmp_path)
    ad.auth = SimpleNamespace(list_capabilities=lambda: [{"id": "state.read"}])
    manager = make_manager(ad, [])
    with pytest.raises(ValueError):
        manager._parse_configuration({"configuration": {"version": 1, "items": [item]}}, "example", WebManifest("/example", "dist"))


@pytest.mark.asyncio
async def test_public_static_routes_ignore_invalid_credentials_but_protected_routes_do_not(tmp_path):
    from datetime import UTC, datetime, timedelta

    from appdaemon.auth import AuthManager, AuthSession
    from appdaemon.extensions import ExtensionManifest, WebManifest
    from appdaemon.http import AUTH_CONTEXT_KEY
    from appdaemon.http_auth import ManagedHTTPAuth
    from appdaemon.storage import Storage
    from sqlalchemy import update

    ad = fake_ad(tmp_path)
    ad.storage = Storage(tmp_path)
    await ad.storage.initialize()
    ad.auth = AuthManager(ad.storage)
    await ad.auth.initialize()
    await ad.auth.bootstrap_administrator("admin", "first long password")
    _, valid = await ad.auth.login("admin", "first long password")
    _, revoked = await ad.auth.login("admin", "first long password")
    expired_context, expired = await ad.auth.login("admin", "first long password")
    await ad.auth.revoke_session_credential(revoked)
    async with ad.storage.session() as session:
        await session.execute(update(AuthSession).where(AuthSession.id == expired_context.credential_id).values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        await session.commit()
    _, token = await ad.auth.create_access_token((await ad.auth.get_user("admin"))["id"], "scoped", capabilities={"state.read"})

    auth = ManagedHTTPAuth(ad.auth)
    ad.http.app = web.Application(middlewares=[auth.middleware])
    async def is_authorized(request):
        return request.get(AUTH_CONTEXT_KEY) is not None

    async def core_endpoint(request):
        return web.Response(text="protected")

    ad.http.is_authorized = is_authorized
    ad.http.app.router.add_get("/api/appdaemon/auth/csrf", auth.csrf)
    ad.http.app.router.add_post("/api/appdaemon/auth/login", auth.login)
    ad.http.app.router.add_get("/api/appdaemon/auth/me", auth.identity)
    ad.http.app.router.add_get("/core", core_endpoint)
    assets = tmp_path / "dist"
    assets.mkdir()
    (assets / "index.html").write_text("public shell", encoding="utf-8")
    record = ExtensionRecord(
        id="example", name="Example", version="1", status="active", package_root=tmp_path,
        manifest=ExtensionManifest(id="example", manifest_version=1, web=WebManifest("/example", "dist", auth="public")),
    )
    private = ExtensionRecord(
        id="private", name="Private", version="1", status="active", package_root=tmp_path,
        manifest=ExtensionManifest(id="private", manifest_version=1, web=WebManifest("/private", "dist", auth="appdaemon")),
    )
    manager = make_manager(ad, [])

    async def endpoint(request):
        return web.Response(text="protected extension")

    manager._commit_static_and_http_routes(
        record, manager._validate_static_route(record),
        [PendingHTTPRoute("GET", "/example/api/status", endpoint, "appdaemon")],
    )
    manager._commit_static_and_http_routes(private, manager._validate_static_route(private), [])
    async with TestClient(TestServer(ad.http.app)) as client:
        for headers, expected in [
            ({}, 401),
            ({"Cookie": f"ad_session={valid}"}, 200),
            ({"Cookie": f"ad_session={expired}"}, 401),
            ({"Cookie": f"ad_session={revoked}"}, 401),
            ({"Cookie": "ad_session=malformed"}, 401),
            ({"Cookie": f"ad_session={valid}", "Authorization": "Bearer malformed"}, 401),
            ({"Cookie": "ad_session=malformed", "Authorization": f"Bearer {token}"}, 403),
        ]:
            assert (await client.get("/example/", headers=headers)).status == 200
            assert (await client.get("/example/api/status", headers=headers)).status == expected
            assert (await client.get("/private/", headers=headers)).status == (200 if expected in (200, 403) else 401)

        assert (await client.get("/core", headers={"Cookie": "ad_session=malformed"})).status == 401
        csrf = await client.get("/api/appdaemon/auth/csrf", headers={"Cookie": "ad_session=malformed"})
        csrf_token = (await csrf.json())["csrf_token"]
        assert csrf.status == 200
        origin = str(client.make_url("/")).rstrip("/")
        login = await client.post(
            "/api/appdaemon/auth/login",
            headers={"Origin": origin, "Cookie": f"ad_session=malformed; ad_csrf={csrf_token}", "X-CSRF-Token": csrf_token},
            json={"username": "admin", "password": "first long password"},
        )
        assert login.status == 200
        assert (await client.get("/api/appdaemon/auth/me", cookies={"ad_session": login.cookies["ad_session"].value})).status == 200
        assert (await client.post("/api/appdaemon/auth/login", headers={"Cookie": "ad_session=malformed"}, json={"username": "admin", "password": "first long password"})).status == 403
    await ad.auth.dispose()
    await ad.storage.dispose()


def test_extension_context_requires_explicit_endpoint_auth(tmp_path):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").new_event_loop()
    record = ExtensionRecord(id="test", name="Test", version="0.1.0", status="active")
    context = ExtensionContext(
        ad,
        record,
        ExtensionConfig(enabled=True),
        ad.http,
        tmp_path / "extensions" / "test",
    )

    with pytest.raises(ValueError, match="require auth"):
        context.register_http_endpoint("GET", "/test", lambda request: None)

    ad.loop.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["/test", "/nested/web"])
async def test_extension_static_and_authenticated_endpoint_commit(tmp_path, namespace):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    ad.http.app = web.Application()

    package_root = tmp_path / "package"
    assets = package_root / "dist"
    assets.mkdir(parents=True)
    (assets / "index.html").write_text("<h1>Example</h1>", encoding="utf-8")
    (assets / "assets").mkdir()
    (assets / "assets" / "style.css").write_text("h1 { color: red; }", encoding="utf-8")
    (assets / "assets" / "script.js").write_text("console.log('example');", encoding="utf-8")

    from appdaemon.extensions import ExtensionManifest, WebManifest

    class TestEntryPoint:
        value = "test:extension"

        @staticmethod
        def load():
            class Extension:
                async def initialize(self, context):
                    async def status(request):
                        return web.json_response({"status": "active"})

                    context.register_http_endpoint(
                        "GET",
                        f"{namespace}/api/status",
                        status,
                        auth="appdaemon",
                        name="test_status",
                    )

                async def start(self):
                    return None

                async def stop(self):
                    return None

            return Extension()

    record = ExtensionRecord(
        id="test",
        name="Test",
        version="0.1.0",
        status="discovered",
        web_entrypoint=namespace,
        manifest=ExtensionManifest(
            id="test",
            manifest_version=1,
            web=WebManifest(path=namespace, directory="dist", entrypoint="index.html", spa=False, auth="appdaemon"),
        ),
        entry_point=TestEntryPoint(),
        package_root=package_root,
    )

    manager = make_manager(ad, [])
    manager.extension_config = {"test": ExtensionConfig(enabled=True)}
    manager.records = {"test": record}
    await manager._activate(record)

    assert record.status == "active"
    client = TestClient(TestServer(ad.http.app))
    await client.start_server()
    try:
        response = await client.get(f"{namespace}?item=one&item=two&name=hello%20world", allow_redirects=False)
        assert response.status == 302
        assert response.headers["Location"] == f"{namespace}/?item=one&item=two&name=hello%20world"

        response = await client.get(namespace)
        assert response.status == 200
        assert response.url.path == f"{namespace}/"
        assert "Example" in await response.text()

        response = await client.get(f"{namespace}/", allow_redirects=False)
        assert response.status == 200
        assert "Example" in await response.text()

        response = await client.get(f"{namespace}/assets/style.css", allow_redirects=False)
        assert response.status == 200
        assert "color" in await response.text()

        response = await client.get(f"{namespace}/assets/script.js", allow_redirects=False)
        assert response.status == 200
        assert "example" in await response.text()

        response = await client.get(f"{namespace}/api/status", allow_redirects=False)
        assert response.status == 200
        assert await response.json() == {"status": "active"}

        async def unauthorized(request):
            return False

        ad.http.is_authorized = unauthorized
        assert (await client.get(namespace, allow_redirects=False)).status == 401
        record.status = "failed"
        assert (await client.get(namespace, allow_redirects=False)).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_duplicate_extension_identifiers_are_rejected(monkeypatch, tmp_path, caplog):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])

    class FakeDist:
        metadata: ClassVar[dict[str, str]] = {"Name": "duplicate-package"}

    class FakeEntry:
        def __init__(self, value):
            self.value = value
            self.name = "duplicate"
            self.dist = FakeDist()

    eps = [FakeEntry("package_a:extension"), FakeEntry("package_b:extension")]
    monkeypatch.setattr(
        "appdaemon.extensions.importlib.metadata.entry_points",
        lambda **kwargs: eps,
    )

    calls = iter(
        [
            ExtensionRecord(id="duplicate", name="A", version="1", status="discovered", distribution="A"),
            ExtensionRecord(id="duplicate", name="B", version="1", status="discovered", distribution="B"),
        ]
    )
    monkeypatch.setattr(manager, "_discover_entry_point", lambda ep: next(calls))

    caplog.set_level(logging.INFO, logger=manager.logger.name)
    manager._discover()
    await manager.activate_all()

    assert set(manager.records) == {"duplicate"}
    assert manager.records["duplicate"].status == "failed"
    assert "Duplicate" in manager.records["duplicate"].error
    assert "2 discovered, 0 active, 0 disabled, 2 failed" in caplog.text


def test_duplicate_manifest_schema_version_is_rejected(tmp_path):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    package_root = tmp_path / "package"
    package_root.mkdir()
    manifest = package_root / "manifest.toml"
    manifest.write_text('[extension]\nid="test"\nmanifest_version=2\n', encoding="utf-8")

    dist = FakeDistribution(package_root, ["package/manifest.toml"])
    ep = EntryPoint("test", "test:extension", "appdaemon.extensions")._for(dist)

    # Patch manifest lookup to the real temporary file while avoiding package import.
    monkeypatch = __import__("pytest").MonkeyPatch()
    monkeypatch.setattr(manager, "_locate_manifest", lambda _: manifest)
    try:
        with pytest.raises(ValueError, match="Unsupported manifest"):
            manager._discover_entry_point(ep)
    finally:
        monkeypatch.undo()


def test_appdaemon_version_incompatibility(tmp_path):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    record = ExtensionRecord(
        id="test",
        name="Test",
        version="1",
        status="discovered",
        package_root=tmp_path,
        manifest=__import__("appdaemon.extensions", fromlist=["ExtensionManifest"]).ExtensionManifest(
            id="test",
            manifest_version=1,
            compatible_appdaemon=">=99",
        ),
    )

    with pytest.raises(ValueError, match="requires AppDaemon"):
        manager._validate_manifest(record)


def test_missing_asset_directory_is_rejected(tmp_path):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    record = ExtensionRecord(
        id="test",
        name="Test",
        version="1",
        status="discovered",
        package_root=tmp_path,
        manifest=__import__("appdaemon.extensions", fromlist=["ExtensionManifest"]).ExtensionManifest(
            id="test",
            manifest_version=1,
            web=__import__("appdaemon.extensions", fromlist=["WebManifest"]).WebManifest(
                path="/test",
                directory="missing",
            ),
        ),
    )

    with pytest.raises(ValueError, match="Missing extension web asset"):
        manager._validate_manifest(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["initialize", "start"])
async def test_lifecycle_failure_runs_stop_cleanup_and_cancels_tasks(tmp_path, phase):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()

    events = []

    class Entry:
        value = "test:extension"

        def load(self):
            class Extension:
                async def initialize(self, context):
                    events.append("initialize")
                    context.add_cleanup(lambda: events.append("cleanup"))
                    context.create_task(__import__("asyncio").sleep(60), name="extension-owned")
                    if phase == "initialize":
                        raise RuntimeError("initialize failed")

                async def start(self):
                    events.append("start")
                    if phase == "start":
                        raise RuntimeError("start failed")

                async def stop(self):
                    events.append("stop")

            return Extension()

    record = ExtensionRecord(
        id="test",
        name="Test",
        version="1",
        status="discovered",
        entry_point=Entry(),
    )
    manager = make_manager(ad, [])
    manager.extension_config = {"test": ExtensionConfig(enabled=True)}
    await manager._activate(record)

    assert record.status == "failed"
    assert "stop" in events
    assert "cleanup" in events
    assert not manager.active_instances
    assert not manager.active_contexts


@pytest.mark.asyncio
async def test_reverse_order_lifecycle_shutdown(tmp_path):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    manager = make_manager(ad, [])
    events = []

    class Extension:
        def __init__(self, name):
            self.name = name

        async def stop(self):
            events.append(self.name)

    manager.active_instances = {"first": Extension("first"), "second": Extension("second")}
    manager.active_contexts = {
        "first": ExtensionContext(ad, ExtensionRecord(id="first", name="First", version="1", status="active"), ExtensionConfig(), ad.http, tmp_path),
        "second": ExtensionContext(ad, ExtensionRecord(id="second", name="Second", version="1", status="active"), ExtensionConfig(), ad.http, tmp_path),
    }
    manager.records = {
        "first": ExtensionRecord(id="first", name="First", version="1", status="active"),
        "second": ExtensionRecord(id="second", name="Second", version="1", status="active"),
    }

    await manager.stop()

    assert events == ["second", "first"]


@pytest.mark.asyncio
async def test_cancelled_activation_retires_its_partial_context(tmp_path):
    ad = fake_ad(tmp_path)
    ad.loop = asyncio.get_running_loop()
    manager = make_manager(ad, [])
    entered = asyncio.Event()
    events = []

    class Extension:
        async def initialize(self, context):
            context.add_cleanup(lambda: events.append("cleanup"))
            context.create_task(asyncio.sleep(60), name="partial extension work")
            entered.set()
            await asyncio.Event().wait()

        async def stop(self):
            events.append("stop")

    entry = type("Entry", (), {"load": lambda self: Extension()})()
    record = ExtensionRecord(id="partial", name="Partial", version="1", status="discovered", entry_point=entry)
    task = asyncio.create_task(manager._activate(record))
    await asyncio.wait_for(entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["stop", "cleanup"]
    assert not manager.active_contexts
    assert not manager._failed_retirements


@pytest.mark.asyncio
async def test_failed_activation_cleanup_remains_owned_and_blocks_retirement(tmp_path):
    ad = fake_ad(tmp_path)
    ad.loop = asyncio.get_running_loop()
    manager = make_manager(ad, [])

    def fail_cleanup():
        raise RuntimeError("controlled cleanup failure")

    class Extension:
        async def initialize(self, context):
            context.add_cleanup(fail_cleanup)
            raise RuntimeError("controlled activation failure")

        async def stop(self):
            pass

    entry = type("Entry", (), {"load": lambda self: Extension()})()
    record = ExtensionRecord(id="failed", name="Failed", version="1", status="discovered", entry_point=entry)
    await manager._activate(record)
    assert record.status == "failed"
    assert "failed" in manager._failed_retirements
    with pytest.raises(RuntimeError, match="Failed to retire"):
        await manager.stop()
    assert "failed" in manager._failed_retirements


def test_missing_http_configuration_rejects_web_extension(tmp_path):
    ad = fake_ad(tmp_path)
    ad.http = None
    manager = make_manager(ad, [])
    record = ExtensionRecord(
        id="test",
        name="Test",
        version="1",
        status="discovered",
        package_root=tmp_path,
    )

    with pytest.raises(RuntimeError, match="require AppDaemon HTTP"):
        manager._commit_static_and_http_routes(
            record,
            [PendingHTTPRoute("GET", "/test", lambda request: None, "none")],
            [],
        )


def test_overlapping_extension_namespaces_are_rejected(tmp_path):
    ad = fake_ad(tmp_path)
    manager = make_manager(ad, [])
    manager.records = {
        "other": ExtensionRecord(
            id="other",
            name="Other",
            version="1",
            status="active",
            manifest=__import__("appdaemon.extensions", fromlist=["ExtensionManifest"]).ExtensionManifest(
                id="other",
                manifest_version=1,
                web=__import__("appdaemon.extensions", fromlist=["WebManifest"]).WebManifest(
                    path="/test",
                    directory="dist",
                ),
            ),
        )
    }
    record = ExtensionRecord(
        id="test",
        name="Test",
        version="1",
        status="discovered",
        manifest=__import__("appdaemon.extensions", fromlist=["ExtensionManifest"]).ExtensionManifest(
            id="test",
            manifest_version=1,
            web=__import__("appdaemon.extensions", fromlist=["WebManifest"]).WebManifest(
                path="/test/nested",
                directory="dist",
            ),
        ),
    )

    with pytest.raises(ValueError, match="overlaps"):
        manager._validate_namespace_ownership(
            record,
            [PendingHTTPRoute("GET", "/test/nested", lambda request: None, "none")],
            [],
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["/docs", "/docs/example"])
async def test_reserved_documentation_namespace_does_not_stop_core(tmp_path, monkeypatch, caplog, namespace):
    from appdaemon.auth import AuthManager
    from appdaemon.documentation import setup_documentation_routes
    from appdaemon.extensions import ExtensionManifest, WebManifest
    from appdaemon.models.config import MainConfig

    ad = fake_ad(tmp_path)
    ad.loop = asyncio.get_running_loop()
    ad.stopping = False
    ad.logging.get_access = lambda: logging.getLogger("access")
    ad.auth = AuthManager(ad)
    docs = tmp_path / "bundled_docs"
    docs.mkdir()
    (docs / "index.html").write_text("<html>core docs</html>")
    (docs / "DOCUMENTATION_VERSION").write_text("5.0.0")
    monkeypatch.setattr("appdaemon.http.setup_documentation_routes", lambda app, _: setup_documentation_routes(app, docs))
    config = MainConfig.model_validate(
        {
            "appdaemon": {
                "latitude": 0,
                "longitude": 0,
                "elevation": 0,
                "time_zone": "UTC",
                "config_dir": str(tmp_path),
                "config_file": "appdaemon.yaml",
            },
            "http": {"url": "http://127.0.0.1:5050"},
            "api": {},
        }
    )
    ad.http = HTTP(ad, config)
    assets = tmp_path / "extension"
    (assets / "dist").mkdir(parents=True)
    (assets / "dist" / "index.html").write_text("extension")

    class Extension:
        pass

    entry = type("Entry", (), {"load": lambda self: Extension()})()
    conflict = ExtensionRecord(
        id="bad",
        name="Bad",
        version="1",
        status="discovered",
        entry_point=entry,
        package_root=assets,
        manifest=ExtensionManifest(id="bad", manifest_version=1, web=WebManifest(path=namespace, directory="dist")),
    )
    healthy = ExtensionRecord(id="good", name="Good", version="1", status="discovered", entry_point=entry)
    manager = make_manager(ad, [])
    manager.records = {"bad": conflict, "good": healthy}
    await manager.activate_all()
    assert conflict.status == "failed"
    assert healthy.status == "active"
    assert "reserved AppDaemon namespace" in conflict.error
    assert "change the extension web path" in caplog.text
    async with TestClient(TestServer(ad.http.app)) as client:
        assert (await client.get("/docs/index.html")).status == 200
        assert (await client.get("/api/appdaemon")).status == 200
    await manager.stop()


def test_persistent_data_directory_is_not_created(tmp_path):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").new_event_loop()
    record = ExtensionRecord(id="test", name="Test", version="1", status="active")
    context = ExtensionContext(ad, record, ExtensionConfig(enabled=True), ad.http, tmp_path / "extensions" / "test")

    assert context.data_dir == tmp_path / "extensions" / "test"
    assert not context.data_dir.exists()
    ad.loop.close()


@pytest.mark.asyncio
async def test_registry_api_requires_appdaemon_authentication(tmp_path):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    manager = make_manager(ad, [])
    manager.records = {
        "test": ExtensionRecord(id="test", name="Test", version="1", status="active")
    }
    ad.extensions = manager

    class RegistryHTTP:
        AD = ad

        async def is_authorized(self, request):
            return request.authorized

        def get_response(self, request, code, error):
            return web.Response(status=code, text=error)

    fake_http = RegistryHTTP()
    from appdaemon.auth import AuthContext
    from appdaemon.http import AUTH_CONTEXT_KEY

    ad.auth = object()
    authorized_request = type("Request", (dict,), {"authorized": True, "remote": None})(
        {AUTH_CONTEXT_KEY: AuthContext(principal="legacy.authenticated", method="legacy.password")}
    )
    unauthorized_request = type("Request", (), {"authorized": False})()

    authorized = await HTTP.get_extensions(fake_http, authorized_request)
    unauthorized = await HTTP.get_extensions(fake_http, unauthorized_request)

    assert authorized.status == 200
    assert b'"id": "test"' in authorized.body
    assert unauthorized.status == 401


@pytest.mark.asyncio
async def test_authenticated_and_unauthenticated_executable_endpoints(tmp_path):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    ad.http.app = web.Application()
    ad.http.authorized = False

    async def is_authorized(request):
        return ad.http.authorized

    ad.http.is_authorized = is_authorized
    record = ExtensionRecord(
        id="test",
        name="Test",
        version="1",
        status="discovered",
    )
    manager = make_manager(ad, [])

    async def authed(request):
        return web.json_response({"kind": "authenticated"})

    async def open_endpoint(request):
        return web.json_response({"kind": "public"})

    static_routes = []
    executable_routes = [
        PendingHTTPRoute("GET", "/extensions/test/secure", authed, "appdaemon", "secure"),
        PendingHTTPRoute("GET", "/extensions/test/open", open_endpoint, "none", "open"),
    ]
    manager._commit_static_and_http_routes(record, static_routes, executable_routes)
    record.status = "active"

    client = TestClient(TestServer(ad.http.app))
    await client.start_server()
    try:
        assert (await client.get("/extensions/test/secure")).status == 401
        assert (await client.get("/extensions/test/open")).status == 200

        ad.http.authorized = True
        assert (await client.get("/extensions/test/secure")).status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_failed_extension_routes_return_not_found(tmp_path):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    ad.http.app = web.Application()
    record = ExtensionRecord(id="test", name="Test", version="1", status="discovered")
    manager = make_manager(ad, [])

    async def handler(request):
        return web.json_response({"inactive": True})

    manager._commit_static_and_http_routes(
        record,
        [],
        [PendingHTTPRoute("GET", "/extensions/test/status", handler, "none", "status")],
    )
    record.status = "failed"

    client = TestClient(TestServer(ad.http.app))
    await client.start_server()
    try:
        assert (await client.get("/extensions/test/status")).status == 404
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_startup_timeout_marks_extension_failed(tmp_path, caplog):
    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()

    class Entry:
        value = "slow:extension"

        def load(self):
            class Extension:
                async def initialize(self, context):
                    await __import__("asyncio").sleep(1)

            return Extension()

    record = ExtensionRecord(
        id="slow",
        name="Slow",
        version="1",
        status="discovered",
        entry_point=Entry(),
    )
    manager = make_manager(ad, [])
    manager.ACTIVATION_TIMEOUT = 0.01
    caplog.set_level(logging.WARNING, logger=manager.logger.name)
    await manager._activate(record)

    assert record.status == "failed"
    assert "timed out" in record.error.lower() or "cancelled" in record.error.lower()
    assert "Timed out activating AppDaemon extension slow" in caplog.text


@pytest.mark.asyncio
async def test_extension_activation_waits_for_plugins_then_starts_http(tmp_path):
    from appdaemon.utility_loop import Utility

    ad = fake_ad(tmp_path)
    ad.loop = __import__("asyncio").get_running_loop()
    ad.stopping = False
    ad.admin_loop = type("AdminLoop", (), {"start": lambda self: None})()
    order = []

    ad.plugins = type(
        "Plugins",
        (),
        {
            "wait_for_plugins": staticmethod(
                lambda: wait_for_plugins(order)
            )
        },
    )()

    async def wait_for_plugins(order):
        await __import__("asyncio").sleep(0)
        order.append("plugins")

    ad.extensions = type(
        "Extensions",
        (),
        {
            "activate_all": staticmethod(
                lambda: activate_all(order)
            )
        },
    )()

    async def activate_all(order):
        order.append("extensions")

    ad.http = type(
        "HTTP",
        (),
        {
            "has_been_started": False,
            "managed_mode": False,
        },
    )()
    ad.http.exit_context = None
    event = __import__("asyncio").Event()
    event.set()
    ad.http.enter_context = None

    ad.exit_stack = type(
        "ExitStack",
        (),
        {
            "enter_context": lambda self, http: event,
        },
    )()

    utility = Utility.__new__(Utility)
    utility.AD = ad
    utility.logger = logging.getLogger("utility-test")
    utility._init_stats = lambda: init_stats(order)
    utility._register_services = lambda: register_services(order)
    utility.record_progress = lambda: order.append("progress")
    utility._init_stats = staticmethod(lambda: init_stats(order))
    utility._register_services = staticmethod(lambda: register_services(order))

    async def init_stats(order):
        order.append("stats")

    async def register_services(order):
        order.append("services")

    ad.apps_enabled = False
    ad.sched = type("Scheduler", (), {"start": lambda self: order.append("scheduler")})()

    await utility._init_loop()

    assert order[:3] == ["stats", "plugins", "extensions"]
