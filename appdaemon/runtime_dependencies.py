"""Bounded runtime observation of application and plugin dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from threading import RLock
from typing import Iterable, Literal


@dataclass(frozen=True)
class RuntimeRelationship:
    source_app: str
    source_generation: str
    config_revision: str
    kind: Literal["observed_app", "observed_plugin", "declared_plugin", "legacy_namespace"]
    target: str
    provenance: str


class RuntimeDependencyObserver:
    """Retain a bounded, last-known view of runtime dependencies.

    Observations never alter the authoritative application dependency graph.
    """

    MAX_RELATIONS = 4096

    def __init__(self) -> None:
        self._lock = RLock()
        self._relationships: dict[tuple[str, str, str, str], RuntimeRelationship] = {}

    def record_app_relationship(
        self,
        app_name: str,
        generation: str,
        config_revision: str,
        target_app: str,
        *,
        provenance: str,
    ) -> None:
        relationship = RuntimeRelationship(
            source_app=app_name,
            source_generation=generation,
            config_revision=config_revision,
            kind="observed_app",
            target=target_app,
            provenance=provenance,
        )
        self._put(
            (app_name, generation, "observed_app", target_app),
            relationship,
        )

    def record_plugin_relationship(
        self,
        app_name: str,
        generation: str,
        config_revision: str,
        plugin_name: str,
        *,
        provenance: str,
    ) -> None:
        relationship = RuntimeRelationship(
            source_app=app_name,
            source_generation=generation,
            config_revision=config_revision,
            kind="observed_plugin",
            target=plugin_name,
            provenance=provenance,
        )
        self._put(
            (app_name, generation, "observed_plugin", plugin_name),
            relationship,
        )

    def record_declared_plugins(
        self,
        app_name: str,
        generation: str,
        config_revision: str,
        plugin_names: Iterable[str],
    ) -> None:
        for plugin_name in plugin_names:
            relationship = RuntimeRelationship(
                source_app=app_name,
                source_generation=generation,
                config_revision=config_revision,
                kind="declared_plugin",
                target=plugin_name,
                provenance="plugin_dependencies",
            )
            self._put(
                (app_name, generation, "declared_plugin", plugin_name),
                relationship,
            )

    def record_legacy_namespace(
        self,
        app_name: str,
        generation: str,
        config_revision: str,
        namespace: str,
        plugin_name: str,
    ) -> None:
        relationship = RuntimeRelationship(
            source_app=app_name,
            source_generation=generation,
            config_revision=config_revision,
            kind="legacy_namespace",
            target=plugin_name,
            provenance=f"namespace:{namespace}",
        )
        self._put(
            (app_name, generation, "legacy_namespace", plugin_name),
            relationship,
        )

    def _put(
        self,
        key: tuple[str, str, str, str],
        relationship: RuntimeRelationship,
    ) -> None:
        with self._lock:
            self._relationships[key] = relationship
            if len(self._relationships) > self.MAX_RELATIONS:
                oldest = next(iter(self._relationships))
                self._relationships.pop(oldest, None)

    def invalidate_app(self, app_name: str, *, config_revision: str | None = None) -> None:
        with self._lock:
            for key, relationship in list(self._relationships.items()):
                if relationship.source_app != app_name:
                    continue
                if config_revision is not None and relationship.config_revision != config_revision:
                    continue
                self._relationships.pop(key, None)

    def invalidate_generation(self, app_name: str, generation: str) -> None:
        with self._lock:
            for key, relationship in list(self._relationships.items()):
                if relationship.source_app == app_name and relationship.source_generation == generation:
                    self._relationships.pop(key, None)

    def app_plugin_relationships(self, app_name: str) -> list[RuntimeRelationship]:
        with self._lock:
            return sorted(
                (
                    relationship
                    for relationship in self._relationships.values()
                    if relationship.source_app == app_name
                    and relationship.kind in {"observed_plugin", "declared_plugin", "legacy_namespace"}
                ),
                key=lambda relationship: (relationship.kind, relationship.target),
            )

    def plugin_apps(self, plugin_name: str) -> set[str]:
        with self._lock:
            return {
                relationship.source_app
                for relationship in self._relationships.values()
                if relationship.target == plugin_name
            }

    def app_relationships(self, app_name: str) -> list[RuntimeRelationship]:
        with self._lock:
            return [
                relationship
                for relationship in self._relationships.values()
                if relationship.source_app == app_name
                and relationship.kind == "observed_app"
            ]
