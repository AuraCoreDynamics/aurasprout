"""Persisted, named run definitions for intra-Python contract composition.

A *run definition* records how a root application should be composed at runtime:
automatic (the default, equivalent to having no definition at all) or an explicit
allow-list, plus per-composition exclusions and version pins. It answers
"just because ``aurarouter-gemini`` is registered next to ``aurarouter`` does not
mean this run should load it".

Design constraints:

* Exclusions, allow-lists and pins are scoped to **one definition**, never global.
* Definitions are validated strictly on load and save (unknown keys, bad modes and
  invalid specifiers are errors, not silently ignored) so a typo cannot quietly
  widen what gets composed.
* Storage is a single JSON document written atomically; the location defaults to
  the AuraSprout user root but is always overridable so tests and tools can stay
  fully isolated from the real user state.
* Resolution reuses :func:`resolve_contract_graph`; this module adds policy and
  typo detection only, and knows nothing about AuraGrid.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from aurasprout.contracts.paths import SproutPaths, validate_identifier
from aurasprout.installer.contract_resolver import (
    MODE_AUTO,
    MODE_EXPLICIT,
    ContractConflict,
    ResolutionPolicy,
    RuntimeComposition,
    resolve_contract_graph,
)
from aurasprout.installer.registry import InstalledAppsRegistry

SCHEMA_VERSION = 1
_ALLOWED_KEYS = frozenset(
    {"name", "rootAppId", "mode", "allowApps", "excludeApps", "pins", "description"}
)


class RunDefinitionError(ValueError):
    """Raised for invalid run definitions or a corrupt definitions file."""


@dataclass(frozen=True)
class RunDefinition:
    name: str
    root_app_id: str
    mode: str = MODE_AUTO
    allow_apps: tuple = ()
    exclude_apps: tuple = ()
    pins: Mapping[str, str] = field(default_factory=dict)
    description: str = ""

    def __post_init__(self) -> None:
        validate_identifier(self.name, "run definition name")
        validate_identifier(self.root_app_id, "rootAppId")
        if self.mode not in (MODE_AUTO, MODE_EXPLICIT):
            raise RunDefinitionError(
                f"{self.name}: mode must be '{MODE_AUTO}' or '{MODE_EXPLICIT}', got {self.mode!r}"
            )
        for label, apps in (("allowApps", self.allow_apps), ("excludeApps", self.exclude_apps)):
            for app in apps:
                validate_identifier(app, f"{label} entry")
        overlap = sorted(set(self.allow_apps) & set(self.exclude_apps))
        if overlap:
            raise RunDefinitionError(
                f"{self.name}: apps cannot be both allowed and excluded: {', '.join(overlap)}"
            )
        if self.mode == MODE_AUTO and self.allow_apps:
            raise RunDefinitionError(
                f"{self.name}: allowApps only applies to mode '{MODE_EXPLICIT}'"
            )
        if self.root_app_id in self.exclude_apps:
            raise RunDefinitionError(f"{self.name}: root app {self.root_app_id} cannot be excluded")
        for app, spec in self.pins.items():
            validate_identifier(app, "pins key")
            try:
                SpecifierSet(spec)
            except InvalidSpecifier as exc:
                raise RunDefinitionError(f"{self.name}: invalid pin for {app}: {spec!r}") from exc

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RunDefinition":
        if not isinstance(data, Mapping):
            raise RunDefinitionError("run definition must be an object")
        unknown = sorted(set(data) - _ALLOWED_KEYS)
        if unknown:
            raise RunDefinitionError(f"unknown run definition keys: {', '.join(unknown)}")
        for required in ("name", "rootAppId"):
            if not data.get(required):
                raise RunDefinitionError(f"run definition missing required '{required}'")

        def _str_list(key: str) -> tuple:
            raw = data.get(key) or []
            if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
                raise RunDefinitionError(f"'{key}' must be a list of strings")
            return tuple(sorted({x.strip() for x in raw if x.strip()}))

        pins = data.get("pins") or {}
        if not isinstance(pins, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in pins.items()
        ):
            raise RunDefinitionError("'pins' must map app ids to specifier strings")
        return cls(
            name=str(data["name"]),
            root_app_id=str(data["rootAppId"]),
            mode=str(data.get("mode") or MODE_AUTO),
            allow_apps=_str_list("allowApps"),
            exclude_apps=_str_list("excludeApps"),
            pins=dict(sorted(pins.items())),
            description=str(data.get("description") or ""),
        )

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"name": self.name, "rootAppId": self.root_app_id, "mode": self.mode}
        if self.allow_apps:
            out["allowApps"] = list(self.allow_apps)
        if self.exclude_apps:
            out["excludeApps"] = list(self.exclude_apps)
        if self.pins:
            out["pins"] = dict(self.pins)
        if self.description:
            out["description"] = self.description
        return out

    def to_policy(self) -> ResolutionPolicy:
        return ResolutionPolicy.build(
            mode=self.mode,
            allow_apps=self.allow_apps if self.mode == MODE_EXPLICIT else None,
            exclude_apps=self.exclude_apps,
            pins=self.pins,
        )


class RunDefinitionStore:
    """Atomic JSON store of named :class:`RunDefinition` objects."""

    def __init__(self, path: Optional[Path] = None, paths: Optional[SproutPaths] = None) -> None:
        if path is not None:
            self.path = Path(path)
        else:
            self.path = (paths or SproutPaths()).run_definitions_file

    def _read(self) -> Dict[str, Dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RunDefinitionError(f"cannot read run definitions at {self.path}: {exc}") from exc
        if not isinstance(doc, dict) or doc.get("schemaVersion") != SCHEMA_VERSION:
            raise RunDefinitionError(
                f"{self.path}: unsupported or missing schemaVersion (expected {SCHEMA_VERSION})"
            )
        defs = doc.get("definitions")
        if not isinstance(defs, dict):
            raise RunDefinitionError(f"{self.path}: 'definitions' must be an object")
        return defs

    def _write(self, defs: Mapping[str, Mapping[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        doc = {"schemaVersion": SCHEMA_VERSION, "definitions": dict(sorted(defs.items()))}
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def list(self) -> List[RunDefinition]:
        return [RunDefinition.from_dict(raw) for _, raw in sorted(self._read().items())]

    def get(self, name: str) -> Optional[RunDefinition]:
        raw = self._read().get(validate_identifier(name, "run definition name"))
        return RunDefinition.from_dict(raw) if raw is not None else None

    def save(self, definition: RunDefinition) -> None:
        defs = self._read()
        defs[definition.name] = definition.to_dict()
        self._write(defs)

    def delete(self, name: str) -> bool:
        key = validate_identifier(name, "run definition name")
        defs = self._read()
        if key not in defs:
            return False
        del defs[key]
        self._write(defs)
        return True


def _unknown_app_warnings(
    definition: RunDefinition, comp: RuntimeComposition, known: Iterable[str]
) -> List[ContractConflict]:
    """Flag allow/exclude/pin entries naming apps absent from the registry/catalog (typo guard)."""
    known_set = set(known)
    warnings: List[ContractConflict] = []
    for label, apps in (
        ("allowApps", definition.allow_apps),
        ("excludeApps", definition.exclude_apps),
        ("pins", tuple(definition.pins)),
    ):
        for app in apps:
            if app not in known_set:
                warnings.append(
                    ContractConflict(
                        "unknown-app",
                        app,
                        f"run definition '{definition.name}' {label} names '{app}', which is "
                        "neither installed nor in the supplied catalog manifests (typo?)",
                        severity="warning",
                    )
                )
    return warnings


def resolve_run_definition(
    definition: RunDefinition,
    registry: InstalledAppsRegistry,
    *,
    catalog_manifests: Optional[Iterable[Any]] = None,
) -> RuntimeComposition:
    """Resolve ``definition`` against the registry (and optional catalog manifests)."""
    manifests = list(catalog_manifests or [])
    comp = resolve_contract_graph(
        definition.root_app_id,
        registry,
        catalog_manifests=manifests,
        policy=definition.to_policy(),
    )
    known = {rec.app_id for rec in registry.list_all()}
    for manifest in manifests:
        app_id = manifest.get("appId") if isinstance(manifest, Mapping) else getattr(manifest, "app_id", "")
        if app_id:
            known.add(str(app_id))
    comp.conflicts.extend(_unknown_app_warnings(definition, comp, known))
    return comp
