"""Internal round-trip YAML editing with Core-loader validation."""

import hashlib
import hmac
import os
import secrets
import stat
import tempfile
from collections.abc import Sequence
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from pydantic import ValidationError

from appdaemon.models.config.app import AllAppConfig
from appdaemon.models.config.yaml import MainConfig
from appdaemon.utils.file import read_config_file
from appdaemon.utils.file.snapshot import capture_sources, sources_changed
from appdaemon.utils.file.yaml import YamlSecretContext, yaml_secret_context


class YamlDocumentError(Exception):
    """A safe, non-sensitive failure while editing a YAML configuration document."""

    def __init__(self, message: str, *, errors: list[dict[str, Any]] | None = None):
        super().__init__(message)
        self.errors = errors or []


@dataclass(frozen=True)
class YamlDocument:
    path: Path
    revision: str
    content: bytes = field(repr=False)
    app_config: bool = False
    recovery_path: Path | None = None
    source_snapshot: dict[Path, bytes] = field(default_factory=dict, repr=False, compare=False)


class YamlDocumentManager:
    def __init__(
        self,
        *,
        secret_context: YamlSecretContext | None = None,
        config_dir: Path | None = None,
    ):
        self._secret_context = secret_context
        self._config_dir = config_dir
        self._revision_key = secrets.token_bytes(32)

    def open(self, path: Path, *, app_config: bool = False) -> YamlDocument:
        requested_path = Path(path).absolute()
        if requested_path.is_symlink() or requested_path.suffix.lower() not in {".yaml", ".yml"}:
            raise YamlDocumentError("A regular YAML configuration file is required")
        path = requested_path.resolve()
        if not path.is_file():
            raise YamlDocumentError("A regular YAML configuration file is required")
        try:
            content = path.read_bytes()
            self._parse(content)
        except (OSError, UnicodeError, ValueError):
            raise YamlDocumentError("YAML document could not be read") from None
        sources = self._validate(path, content, app_config)
        if sources_changed({source: data for source, data in sources.items() if source != path}):
            raise YamlDocumentError("Configuration sources changed during validation")
        try:
            if path.is_symlink() or path.read_bytes() != content:
                raise YamlDocumentError("Configuration revision changed during validation")
        except OSError:
            raise YamlDocumentError("Configuration revision changed during validation") from None
        return YamlDocument(path, self._revision(path, content, sources), content, app_config, source_snapshot=sources)

    def open_toml(self, path: Path) -> YamlDocument:
        """Inspect a legacy source without changing its representation."""
        path = Path(path).absolute()
        if path.is_symlink() or path.suffix.lower() != ".toml" or not path.is_file():
            raise YamlDocumentError("A regular TOML configuration file is required")
        try:
            content = path.read_bytes()
            sources = self._validate(path, content, False)
            if sources_changed(sources):
                raise YamlDocumentError("Configuration sources changed during validation")
        except OSError:
            raise YamlDocumentError("TOML document could not be read") from None
        return YamlDocument(path, self._revision(path, content, sources), content, source_snapshot=sources)

    def create_yaml(self, source: YamlDocument, content: bytes) -> YamlDocument:
        """Create a YAML counterpart atomically without replacing any existing file."""
        target = source.path.with_suffix(".yaml")
        if target.exists() or target.is_symlink():
            raise YamlDocumentError("The YAML conversion target already exists")
        self._parse(content)
        sources = self._validate(target, content, False)
        self._check_current_file(source)
        if sources_changed(source.source_snapshot):
            raise YamlDocumentError("Configuration sources changed; reload before converting")
        descriptor, name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        temporary = Path(name)
        created = False
        try:
            with os.fdopen(descriptor, "wb") as stream:
                os.fchmod(stream.fileno(), stat.S_IMODE(source.path.stat().st_mode))
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            self._check_current_file(source)
            if sources_changed({path: data for path, data in sources.items() if path != target}):
                raise YamlDocumentError("Configuration sources changed during validation")
            os.link(temporary, target)
            created = True
            self._sync_directory(target.parent)
        except FileExistsError:
            raise YamlDocumentError("The YAML conversion target already exists") from None
        except OSError:
            message = "YAML was created but durability could not be confirmed" if created else "Unable to create YAML configuration"
            raise YamlDocumentError(message) from None
        finally:
            temporary.unlink()
        return self.open(target)

    def set_value(
        self,
        document: YamlDocument,
        path: Sequence[str | int],
        value: Any,
        *,
        expected_revision: str,
    ) -> YamlDocument:
        return self._edit(document, path, value, expected_revision=expected_revision)

    def delete_value(
        self,
        document: YamlDocument,
        path: Sequence[str | int],
        *,
        expected_revision: str,
    ) -> YamlDocument:
        return self._edit(document, path, None, expected_revision=expected_revision, delete=True)

    def _edit(
        self,
        document: YamlDocument,
        path: Sequence[str | int],
        value: Any,
        *,
        expected_revision: str,
        delete: bool = False,
    ) -> YamlDocument:
        prepared = self.prepare(
            document, [(path, value, delete)], expected_revision=expected_revision,
        )
        return self.save_prepared(document, prepared)

    def prepare(
        self,
        document: YamlDocument,
        edits: Sequence[tuple[Sequence[str | int], Any, bool]],
        *,
        expected_revision: str,
    ) -> YamlDocument:
        """Validate a complete edit batch without writing or applying it."""
        if (
            not hmac.compare_digest(document.revision, expected_revision)
            or not hmac.compare_digest(
                self._revision(document.path, document.content, document.source_snapshot),
                document.revision,
            )
        ):
            raise YamlDocumentError("Configuration revision is stale")
        self._check_current_file(document)
        original_external_sources = {source: data for source, data in document.source_snapshot.items() if source != document.path.resolve()}
        if sources_changed(original_external_sources):
            raise YamlDocumentError("Configuration sources changed; reload before editing")

        data = self._parse(document.content)
        if not isinstance(data, CommentedMap):
            raise YamlDocumentError("YAML configuration must be a mapping")
        for path, value, delete in edits:
            if not path:
                raise YamlDocumentError("The requested YAML field does not exist")
            current = data
            for key in path[:-1]:
                if self._shared_aliases(data, current):
                    raise YamlDocumentError("Editing a shared YAML alias is not supported")
                if isinstance(current, CommentedMap) and (key not in current or current[key] is None) and not delete:
                    current[key] = CommentedMap()
                try:
                    current = current[key]
                except (KeyError, IndexError, TypeError):
                    raise YamlDocumentError("The requested YAML field does not exist") from None
            parent = current
            if self._shared_aliases(data, parent):
                raise YamlDocumentError("Editing a shared YAML alias is not supported")
            key = path[-1]
            try:
                if delete:
                    del parent[key]
                else:
                    parent[key] = deepcopy(value)
            except (KeyError, IndexError, TypeError):
                raise YamlDocumentError("The requested YAML field does not exist") from None

        content = self._serialize(data)
        sources = self._validate(document.path, content, document.app_config)
        if sources_changed({source: data for source, data in sources.items() if source != document.path.resolve()}):
            raise YamlDocumentError("Configuration sources changed during validation")
        return YamlDocument(
            document.path, document.revision, content, document.app_config,
            source_snapshot=sources,
        )

    def save_prepared(self, document: YamlDocument, prepared: YamlDocument) -> YamlDocument:
        """Commit one validated edit batch, retaining a restricted recovery copy."""
        if document.path != prepared.path or document.revision != prepared.revision:
            raise YamlDocumentError("Configuration revision is stale")
        self._check_current_file(document)
        if sources_changed({source: data for source, data in document.source_snapshot.items() if source != document.path}):
            raise YamlDocumentError("Configuration sources changed; reload before editing")
        recovery_path = self._write_recovery(document.path, document.content)
        self._atomic_replace(
            document.path,
            prepared.content,
            expected_content=document.content,
            source_snapshot=prepared.source_snapshot,
        )
        return YamlDocument(
            document.path,
            self._revision(document.path, prepared.content, prepared.source_snapshot),
            prepared.content,
            document.app_config,
            recovery_path,
            prepared.source_snapshot,
        )

    def _parse(self, content: bytes) -> Any:
        yaml = YAML(typ="rt")
        yaml.version = (1, 1)
        yaml.preserve_quotes = True
        yaml.allow_duplicate_keys = False
        try:
            data = yaml.load(content.decode("utf-8"))
        except Exception:
            raise YamlDocumentError("YAML document could not be parsed") from None
        return CommentedMap() if data is None else data

    def _serialize(self, data: Any) -> bytes:
        yaml = YAML(typ="rt")
        yaml.version = (1, 1)
        yaml.preserve_quotes = True
        yaml.allow_duplicate_keys = False
        stream = StringIO()
        try:
            yaml.dump(data, stream)
            return stream.getvalue().encode("utf-8")
        except Exception:
            raise YamlDocumentError("YAML document could not be serialized") from None

    def _validate(self, path: Path, content: bytes, app_config: bool) -> dict[Path, bytes]:
        context = self._secret_context
        if context is None and not app_config:
            context = YamlSecretContext(path)
        elif app_config and context is not None:
            context = YamlSecretContext(context.main_file)
        secret_scope = yaml_secret_context(context) if context is not None else nullcontext()
        try:
            with capture_sources({path: content}) as sources, secret_scope:
                if app_config and context is not None:
                    main_config = read_config_file(context.main_file)
                    MainConfig.model_validate(self._normalize_main_config(main_config, context.main_file))
                config = read_config_file(path, app_config=app_config)
                if app_config:
                    AllAppConfig.model_validate(config or {})
                else:
                    MainConfig.model_validate(self._normalize_main_config(config, path))
        except ValidationError as error:
            errors = [
                {"path": list(item["loc"]), "code": item["type"], "message": "Invalid configuration value"}
                for item in error.errors(include_input=False, include_context=False, include_url=False)
            ]
            raise YamlDocumentError("Configuration validation failed", errors=errors) from None
        except Exception:
            raise YamlDocumentError("Configuration validation failed") from None
        return sources

    def _normalize_main_config(self, config: Any, path: Path) -> dict[str, Any]:
        if not isinstance(config, dict):
            raise ValueError("Main configuration must be a mapping")
        for key, value in config.items():
            if value is None:
                config[key] = {}
        if not isinstance(config.get("appdaemon"), dict):
            raise ValueError("Main configuration requires an appdaemon mapping")
        config["appdaemon"].update(
            {
                "config_dir": self._config_dir if self._config_dir is not None else path.parent,
                "config_file": path,
                "write_toml": False,
            }
        )
        if not isinstance(config["appdaemon"].get("module_debug"), dict):
            config["appdaemon"]["module_debug"] = {}
        if isinstance(config.get("hadashboard"), dict):
            config["hadashboard"].update(
                {
                    "config_dir": self._config_dir if self._config_dir is not None else path.parent,
                    "config_file": path,
                    "dashboard": True,
                    "profile_dashboard": False,
                }
            )
        return config

    def _revision(self, path: Path, content: bytes, sources: dict[Path, bytes]) -> str:
        message = bytearray(str(path.resolve()).encode("utf-8") + b"\0" + content)
        for source, source_content in sorted(sources.items(), key=lambda item: str(item[0])):
            message.extend(b"\0" + str(source).encode("utf-8") + b"\0" + source_content)
        return hmac.new(self._revision_key, message, hashlib.sha256).hexdigest()

    def _check_current_file(self, document: YamlDocument) -> None:
        try:
            if document.path.is_symlink() or document.path.read_bytes() != document.content:
                raise YamlDocumentError("Configuration revision is stale")
        except OSError:
            raise YamlDocumentError("Configuration revision is stale") from None

    def _resolve_parent(self, data: Any, path: Sequence[str | int]) -> Any:
        current = data
        try:
            for key in path[:-1]:
                current = current[key]
        except (KeyError, IndexError, TypeError):
            raise YamlDocumentError("The requested YAML field does not exist") from None
        return current

    def _shared_aliases(self, root: Any, target: Any) -> bool:
        counts: dict[int, int] = {}

        def visit(value: Any, ancestors: set[int]) -> None:
            if not isinstance(value, (CommentedMap, CommentedSeq, dict, list)):
                return
            identity = id(value)
            counts[identity] = counts.get(identity, 0) + 1
            if identity in ancestors:
                return
            next_ancestors = ancestors | {identity}
            children = value.values() if isinstance(value, (CommentedMap, dict)) else value
            for child in children:
                visit(child, next_ancestors)

        visit(root, set())
        return counts.get(id(target), 0) > 1

    def _write_recovery(self, path: Path, content: bytes) -> Path:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.recovery-", dir=path.parent)
        temporary = Path(temporary_name)
        recovery = path.with_name(f".{path.name}.recovery-{secrets.token_hex(8)}")
        try:
            with os.fdopen(descriptor, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, recovery)
            self._sync_directory(path.parent)
            return recovery
        except OSError:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise YamlDocumentError("Unable to create a restricted recovery copy") from None

    def _atomic_replace(
        self,
        path: Path,
        content: bytes,
        *,
        expected_content: bytes,
        source_snapshot: dict[Path, bytes],
    ) -> None:
        before = path.stat()
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(temporary_name)
        replaced = False
        try:
            with os.fdopen(descriptor, "wb") as stream:
                current_owner = os.fstat(stream.fileno())
                chown = getattr(os, "fchown", None)
                if chown is not None and (current_owner.st_uid, current_owner.st_gid) != (before.st_uid, before.st_gid):
                    chown(stream.fileno(), before.st_uid, before.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(before.st_mode))
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if sources_changed({source: data for source, data in source_snapshot.items() if source != path.resolve()}):
                raise YamlDocumentError("Configuration sources changed during validation")
            self._check_path_unchanged(path, before, expected_content)
            os.replace(temporary, path)
            replaced = True
            self._sync_directory(path.parent)
        except YamlDocumentError:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            raise
        except OSError:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            if replaced:
                raise YamlDocumentError("Configuration was replaced but durability could not be confirmed") from None
            raise YamlDocumentError("Unable to atomically save configuration") from None

    def _check_path_unchanged(self, path: Path, before: os.stat_result, expected_content: bytes) -> None:
        try:
            after = path.stat()
            unchanged = (
                not path.is_symlink()
                and path.is_file()
                and (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns, after.st_size) == (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns, before.st_size)
                and path.read_bytes() == expected_content
            )
        except OSError:
            unchanged = False
        if not unchanged:
            raise YamlDocumentError("Configuration revision is stale")

    def _sync_directory(self, directory: Path) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
