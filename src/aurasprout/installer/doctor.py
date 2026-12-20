"""Unified AuraSprout diagnostics service (Contract 4.3 pinned envelope)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from auraseed.mvenv.manager import MvenvManager

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.mvenv_graph import compute_relink_drift
from aurasprout.installer.pip_audit import audit_shadow_installs
from aurasprout.installer.registry import InstalledAppsRegistry
from aurasprout.launcher_preflight import check_editable_deps_drift

__all__ = [
    "DoctorReport",
    "doctor_exit_code",
    "run_doctor",
]


@dataclass
class DoctorReport:
    """Unified 3-stage diagnostics report matching Contract 4.3.

    Note the intentional casing split preserved on the wire:
    - ``runtime`` and ``profiles`` use ``snake_case``.
    - ``pip_audit`` is the untouched ``camelCase`` payload from
      :func:`aurasprout.installer.pip_audit.audit_shadow_installs`.
    """

    schema_version: int = 1
    runtime: Dict[str, Any] = field(default_factory=dict)
    profiles: List[Dict[str, Any]] = field(default_factory=list)
    pip_audit: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "runtime": dict(self.runtime),
            "profiles": [dict(p) for p in self.profiles],
            "pip_audit": dict(self.pip_audit),
        }


def _collect_profile_names(
    registry: InstalledAppsRegistry,
    mvenv_manager: MvenvManager,
) -> List[str]:
    names: Set[str] = set()
    for rec in mvenv_manager.list_venvs():
        if rec.name:
            names.add(rec.name)
    for app_rec in registry.list_all():
        if app_rec.mvenv_name:
            names.add(app_rec.mvenv_name)
    root_path = getattr(mvenv_manager, "root_path", None)
    if isinstance(root_path, Path) and root_path.is_dir():
        for child in root_path.iterdir():
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and (child / "registry.json").is_file()
            ):
                names.add(child.name)
    return sorted(names)


def doctor_exit_code(report: DoctorReport) -> int:
    """Return ``0`` when clean, or ``1`` on shadow installs, drift, or hash mismatch.

    ``editable_deps_hash_ok`` being ``None`` (non-editable wheel/standalone install)
    is NOT a failure.
    """
    summary = report.pip_audit.get("summary") if isinstance(report.pip_audit, dict) else None
    shadow_count = int((summary or {}).get("shadowCount") or 0)
    total_drift = sum(int(p.get("relink_drift") or 0) for p in report.profiles)
    hash_drifted = report.runtime.get("editable_deps_hash_ok") is False
    return 1 if (shadow_count > 0 or total_drift > 0 or hash_drifted) else 0


def run_doctor(
    *,
    paths: Optional[SproutPaths] = None,
    mvenv_manager: Optional[MvenvManager] = None,
    catalog_manager: Optional[SproutCatalogManager] = None,
    sources_registry: Optional[CatalogSourcesRegistry] = None,
    registry: Optional[InstalledAppsRegistry] = None,
    app_name: Optional[str] = None,
    offline: Optional[bool] = None,
) -> DoctorReport:
    """Run all three diagnostic stages and return a Contract 4.3 :class:`DoctorReport`."""
    resolved_paths = paths or SproutPaths()
    resolved_mvenv_mgr = mvenv_manager or MvenvManager()
    resolved_catalog_mgr = catalog_manager or SproutCatalogManager(paths=resolved_paths)
    resolved_sources_reg = sources_registry or CatalogSourcesRegistry(paths=resolved_paths)
    resolved_registry = registry or InstalledAppsRegistry(paths=resolved_paths)

    # Stage 1: runtime diagnostics + editable dependency SHA-256 check
    editable_ok = check_editable_deps_drift("aurasprout")

    profile_names = _collect_profile_names(resolved_registry, resolved_mvenv_mgr)
    relink_drift_by_profile = {
        name: compute_relink_drift(resolved_registry, resolved_mvenv_mgr, name)
        for name in profile_names
    }

    snapshot = resolved_mvenv_mgr.get_runtime_diagnostics(
        offline=offline,
        relink_drift_by_profile=relink_drift_by_profile,
    )
    runtime_dict = snapshot.to_runtime_dict()
    runtime_dict["editable_deps_hash_ok"] = editable_ok
    warnings: List[str] = list(runtime_dict.get("warnings") or [])
    if editable_ok is False:
        warnings.append(
            "Editable install dependency stamp for 'aurasprout' is missing or drifted from pyproject.toml."
        )

    # Stage 2: generational MVenv profiles & relink drift
    profiles_list = [p.to_dict() for p in snapshot.profiles]
    for prof in profiles_list:
        drift = int(prof.get("relink_drift") or 0)
        if drift > 0:
            warnings.append(
                f"Profile '{prof.get('profile_name')}' has {drift} app(s) with relink drift."
            )
    runtime_dict["warnings"] = warnings

    # Stage 3: untouched camelCase shadow pip audit payload
    pip_report = audit_shadow_installs(
        app_name=app_name,
        mvenv_manager=resolved_mvenv_mgr,
        catalog_manager=resolved_catalog_mgr,
        sources_registry=resolved_sources_reg,
        registry=resolved_registry,
    )

    return DoctorReport(
        schema_version=1,
        runtime=runtime_dict,
        profiles=profiles_list,
        pip_audit=pip_report.to_dict(),
    )
