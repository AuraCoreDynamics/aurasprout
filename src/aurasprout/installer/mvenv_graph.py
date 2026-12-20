"""App-to-MVenv dependency graph resolution and shared-runtime guardrails."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import (
    GenerationState,
    MvenvRecord,
    ProfileGenerationRegistry,
    RuntimeDiagnosticsSnapshot,
)
from auraseed.provision.backend import venv_python_path

from aurasprout.catalog.models import AppManifest, MvenvProfileSpec
from aurasprout.contracts.paths import validate_identifier
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry


def _read_manifest_mvenv_hints(app_rec: InstalledAppRecord) -> Tuple[Optional[str], List[str]]:
    """Return ``(declared_mvenv, compatible_mvenvs)`` from an installed app's manifest."""
    install_root = Path(app_rec.install_path)
    candidates = [
        install_root / "versions" / app_rec.version / "app.manifest.json",
        install_root / "active" / "app.manifest.json",
    ]
    if app_rec.source_path:
        candidates.append(Path(app_rec.source_path) / "app.manifest.json")

    for cand in candidates:
        if cand.is_file():
            try:
                manifest = AppManifest.from_file(cand)
            except (OSError, ValueError):
                continue
            declared = manifest.distribution.managed_venv_name
            if not declared and isinstance(manifest.distribution.custom, dict):
                raw_custom = manifest.distribution.custom.get("mvenv")
                if isinstance(raw_custom, str) and raw_custom.strip():
                    declared = raw_custom.strip()
            if not declared:
                for svc in manifest.services:
                    if svc.python_config and svc.python_config.managed_venv:
                        declared = svc.python_config.managed_venv
                        break
            return declared, list(manifest.distribution.compatible_mvenvs)
    return None, []


def resolve_target_mvenv(
    manifest: AppManifest,
    *,
    explicit_mvenv: Optional[str] = None,
    mvenv_profile: Optional[MvenvProfileSpec] = None,
    mvenv_manager: Optional[MvenvManager] = None,
) -> str:
    """Resolve the target MVenv name for an app using deterministic priority."""
    target_name = explicit_mvenv.strip() if explicit_mvenv else ""
    if not target_name and manifest.distribution.managed_venv_name:
        target_name = manifest.distribution.managed_venv_name.strip()
    if not target_name and isinstance(manifest.distribution.custom, dict):
        custom_mv = manifest.distribution.custom.get("mvenv")
        if isinstance(custom_mv, str) and custom_mv.strip():
            target_name = custom_mv.strip()
    if not target_name:
        for svc in manifest.services:
            if svc.python_config and svc.python_config.managed_venv:
                target_name = svc.python_config.managed_venv.strip()
                break
    if not target_name and mvenv_profile is not None:
        target_name = mvenv_profile.name
    if not target_name and manifest.distribution.compatible_mvenvs:
        if mvenv_manager is not None:
            for cand in manifest.distribution.compatible_mvenvs:
                rec = mvenv_manager.get_venv(cand)
                if rec is not None and Path(rec.python_path).exists():
                    target_name = cand
                    break
        if not target_name:
            target_name = manifest.distribution.compatible_mvenvs[0]
    if not target_name:
        target_name = f"sprout-{manifest.app_id}"
    return validate_identifier(target_name, "mvenv name")


def find_curated_mvenv_for_app(
    app_rec: InstalledAppRecord,
    mvenv_manager: MvenvManager,
    *,
    excluding_mvenv: Optional[str] = None,
    preferred_mvenv: Optional[str] = None,
) -> Optional[str]:
    """Find an existing local curated/compatible MVenv that can serve ``app_rec``."""
    declared, compat = _read_manifest_mvenv_hints(app_rec)
    candidates: List[str] = []
    for cand in [preferred_mvenv, declared, *compat]:
        if cand and cand != excluding_mvenv and cand not in candidates:
            candidates.append(cand)

    # Also check any local mvenv whose metadata.compatibleApps lists this appId
    for rec in mvenv_manager.list_venvs():
        if rec.name == excluding_mvenv or rec.name in candidates:
            continue
        meta_apps = rec.metadata.get("compatibleApps") if isinstance(rec.metadata, dict) else None
        if isinstance(meta_apps, list) and app_rec.app_id in meta_apps:
            candidates.append(rec.name)

    for cand in candidates:
        rec = mvenv_manager.get_venv(cand)
        if rec is not None and Path(rec.python_path).exists():
            return rec.name
    return None


def can_delete_mvenv(
    registry: InstalledAppsRegistry,
    mvenv_name: str,
    *,
    excluding_app_id: Optional[str] = None,
) -> Tuple[bool, List[str]]:
    """Return ``(safe_to_delete, dependent_app_ids)`` for a managed virtual environment."""
    dependents = sorted(
        rec.app_id
        for rec in registry.list_all()
        if rec.mvenv_name == mvenv_name and rec.app_id != excluding_app_id
    )
    return (len(dependents) == 0, dependents)


def check_delete_mvenv_plan(
    registry: InstalledAppsRegistry,
    mvenv_manager: MvenvManager,
    mvenv_name: str,
) -> Dict[str, Any]:
    """Inspect dependent apps for ``mvenv_name`` and resolve alternative existing MVenvs."""
    dependents = sorted(
        (rec for rec in registry.list_all() if rec.mvenv_name == mvenv_name),
        key=lambda r: r.app_id,
    )
    dep_ids = [rec.app_id for rec in dependents]
    resolutions: List[Dict[str, str]] = []
    unresolved: List[str] = []

    for rec in dependents:
        alt = find_curated_mvenv_for_app(rec, mvenv_manager, excluding_mvenv=mvenv_name)
        if alt:
            resolutions.append(
                {"appId": rec.app_id, "fromMvenv": mvenv_name, "toMvenv": alt}
            )
        else:
            unresolved.append(rec.app_id)

    return {
        "safe": len(dependents) == 0,
        "dependents": dep_ids,
        "resolutions": resolutions,
        "unresolved": unresolved,
        "allResolvable": len(unresolved) == 0,
    }


def check_delete_mvenv_safety(
    registry: InstalledAppsRegistry,
    mvenv_manager: MvenvManager,
    mvenv_name: str,
) -> Tuple[bool, List[str], List[str]]:
    """Return ``(allowed_without_force, dependents, auto_relinkable_apps)``."""
    plan = check_delete_mvenv_plan(registry, mvenv_manager, mvenv_name)
    relinkable = [r["appId"] for r in plan["resolutions"]]
    return (plan["safe"], plan["dependents"], relinkable)


def _normalize_exe_path(raw_path: str | Path) -> str:
    # Use abspath (NOT Path.resolve()) so POSIX venv bin/python symlinks are not dereferenced.
    return os.path.normcase(os.path.normpath(os.path.abspath(str(raw_path))))


def _safe_list_generations(
    mvenv_manager: MvenvManager, profile_name: str
) -> Optional[ProfileGenerationRegistry]:
    list_gens = getattr(mvenv_manager, "list_generations", None)
    if not callable(list_gens):
        return None
    gen_reg = list_gens(profile_name)
    return gen_reg if isinstance(gen_reg, ProfileGenerationRegistry) else None


def compute_relink_drift(
    registry: InstalledAppsRegistry,
    mvenv_manager: MvenvManager,
    profile_name: str,
) -> int:
    """Count installed apps bound to ``profile_name`` whose ``python_path`` lags the active generation."""
    gen_reg = _safe_list_generations(mvenv_manager, profile_name)
    if gen_reg is None or not gen_reg.active_generation_id:
        return 0
    active_gen = gen_reg.generations.get(gen_reg.active_generation_id)
    if active_gen is None or not active_gen.path:
        return 0
    expected_py = _normalize_exe_path(venv_python_path(Path(active_gen.path)))
    drift = 0
    for app_rec in registry.list_all():
        if app_rec.mvenv_name != profile_name:
            continue
        if not app_rec.python_path:
            drift += 1
            continue
        if _normalize_exe_path(app_rec.python_path) != expected_py:
            drift += 1
    return drift


def build_profile_diagnostics_list(
    registry: InstalledAppsRegistry,
    mvenv_manager: MvenvManager,
) -> List[Dict[str, Any]]:
    """Build Contract 4.3 ``profiles[*]`` diagnostic entries with live relink drift counts."""
    get_diag = getattr(mvenv_manager, "get_runtime_diagnostics", None)
    if not callable(get_diag):
        return []
    profile_names = {rec.name for rec in mvenv_manager.list_venvs() if rec.name}
    for app_rec in registry.list_all():
        if app_rec.mvenv_name:
            profile_names.add(app_rec.mvenv_name)
    root_path = getattr(mvenv_manager, "root_path", None)
    if isinstance(root_path, Path) and root_path.is_dir():
        for child in root_path.iterdir():
            if (
                child.is_dir()
                and not child.name.startswith(".")
                and (child / "registry.json").is_file()
            ):
                profile_names.add(child.name)
    relink_drift_by_profile = {
        name: compute_relink_drift(registry, mvenv_manager, name)
        for name in sorted(profile_names)
    }
    snapshot = get_diag(relink_drift_by_profile=relink_drift_by_profile)
    if not isinstance(snapshot, RuntimeDiagnosticsSnapshot):
        return []
    return [summary.to_dict() for summary in snapshot.profiles]


def build_app_mvenv_graph(
    registry: InstalledAppsRegistry,
    mvenv_manager: MvenvManager,
    catalog_profiles: Optional[Dict[str, MvenvProfileSpec]] = None,
) -> Dict[str, Any]:
    """Build the full App <-> MVenv dependency graph, including version/update status."""
    profiles = dict(catalog_profiles or {})
    local_venvs: Dict[str, MvenvRecord] = {rec.name: rec for rec in mvenv_manager.list_venvs()}
    installed_apps = registry.list_all()

    apps_by_mvenv: Dict[str, List[str]] = {}
    for app_rec in installed_apps:
        if app_rec.mvenv_name:
            apps_by_mvenv.setdefault(app_rec.mvenv_name, []).append(app_rec.app_id)

    mvenv_nodes: List[Dict[str, Any]] = []
    mvenv_update_map: Dict[str, bool] = {}

    for name in sorted(local_venvs.keys()):
        rec = local_venvs[name]
        linked_apps = sorted(apps_by_mvenv.get(name, []))
        profile = profiles.get(name)
        installed_sha = str(rec.metadata.get("catalogMvenvSha256") or "").strip().lower()
        catalog_sha = str(profile.sha256 or "").strip().lower() if profile else ""
        rec_version = getattr(rec, "version", "1.0.0") or "1.0.0"

        update_available = False
        if profile is not None:
            if rec_version != profile.version:
                update_available = True
            elif catalog_sha and installed_sha and catalog_sha != installed_sha:
                update_available = True

        mvenv_update_map[name] = update_available
        mvenv_node: Dict[str, Any] = {
            "name": name,
            "path": rec.path,
            "pythonPath": rec.python_path,
            "pythonVersion": rec.python_version,
            "version": rec_version,
            "isSovereign": rec.is_sovereign,
            "packageCount": len(rec.packages),
            "sizeBytes": rec.size_bytes,
            "appIds": linked_apps,
            "shared": len(linked_apps) > 1 or profile is not None,
            "orphaned": len(linked_apps) == 0 and profile is None,
            "catalogVersion": profile.version if profile else None,
            "catalogSha256": catalog_sha or None,
            "installedProfileSha256": installed_sha or None,
            "updateAvailable": update_available,
            "compatibleApps": (
                list(profile.compatible_apps)
                if profile
                else list(rec.metadata.get("compatibleApps") or [])
            ),
        }
        gen_reg = _safe_list_generations(mvenv_manager, name)
        if gen_reg is not None:
            active_gen = (
                gen_reg.generations.get(gen_reg.active_generation_id)
                if gen_reg.active_generation_id
                else None
            )
            mvenv_node["activeGenerationId"] = gen_reg.active_generation_id
            mvenv_node["retiredCount"] = sum(
                1
                for g in gen_reg.generations.values()
                if g.state == GenerationState.RETIRED.value
            )
            mvenv_node["tombstonedCount"] = sum(
                1
                for g in gen_reg.generations.values()
                if g.state == GenerationState.TOMBSTONED.value
            )
            mvenv_node["gcDeferredCount"] = sum(
                1 for g in gen_reg.generations.values() if g.gc_deferred
            )
            mvenv_node["relinkDrift"] = compute_relink_drift(registry, mvenv_manager, name)
            mvenv_node["hashEnforced"] = (
                active_gen.hash_enforced if active_gen is not None else True
            )
            mvenv_node["lockMode"] = (
                active_gen.lock_mode if active_gen is not None else "uv-hashed"
            )
        mvenv_nodes.append(mvenv_node)

    app_nodes: List[Dict[str, Any]] = []
    edges: List[Dict[str, Any]] = []

    for app_rec in sorted(installed_apps, key=lambda r: r.app_id):
        declared, compat = _read_manifest_mvenv_hints(app_rec)
        mv_name = app_rec.mvenv_name
        mv_rec = local_venvs.get(mv_name) if mv_name else None

        if not mv_name or mv_rec is None:
            status = "missing_mvenv"
            drifted = True
        elif declared and mv_name != declared and mv_name not in compat:
            status = "drifted"
            drifted = True
        else:
            status = "linked"
            drifted = False

        app_nodes.append(
            {
                "appId": app_rec.app_id,
                "version": app_rec.version,
                "mvenvName": mv_name,
                "mvenvVersion": (getattr(mv_rec, "version", "1.0.0") if mv_rec else None),
                "declaredMvenv": declared,
                "compatibleMvenvs": compat,
                "status": status,
                "mvenvUpdateAvailable": mvenv_update_map.get(mv_name, False),
            }
        )
        if mv_name:
            edges.append(
                {
                    "appId": app_rec.app_id,
                    "mvenvName": mv_name,
                    "binding": "installed",
                    "drifted": drifted,
                }
            )

    available_profiles = [
        {
            "name": prof.name,
            "version": prof.version,
            "description": prof.description,
            "pythonVersion": prof.python_version,
            "preferredPython": prof.preferred_python,
            "sovereign": prof.sovereign,
            "packages": list(prof.packages),
            "constraints": list(prof.constraints),
            "compatibleApps": list(prof.compatible_apps),
            "sha256": prof.sha256,
            "installed": prof.name in local_venvs,
            "updateAvailable": mvenv_update_map.get(prof.name, False),
        }
        for prof in sorted(profiles.values(), key=lambda p: p.name)
    ]

    return {
        "mvenvs": mvenv_nodes,
        "apps": app_nodes,
        "edges": edges,
        "availableProfiles": available_profiles,
    }

