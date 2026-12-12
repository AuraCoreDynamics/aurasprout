"""Opt-in contract composition and entry-point seeding for app launches."""

from __future__ import annotations

import os
from typing import Dict, Mapping, Optional, Tuple

from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.contract_resolver import (
    RuntimeComposition,
    resolve_contract_graph,
)
from aurasprout.installer.entrypoint_seed import (
    compose_with_entry_points,
    composition_seed_dir,
)
from aurasprout.installer.registry import InstalledAppsRegistry
from aurasprout.installer.run_definitions import (
    RunDefinitionError,
    RunDefinitionStore,
    resolve_run_definition,
)


def should_compose_contracts(
    *,
    compose_contracts: Optional[bool] = None,
    run_def_name: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[bool, Optional[str]]:
    """Determine whether contract composition is opted-in and which run definition applies."""
    src_env = env if env is not None else os.environ
    effective_run_def = (
        run_def_name
        or src_env.get("AURASPROUT_RUN_DEF")
        or os.environ.get("AURASPROUT_RUN_DEF")
        or None
    )
    if effective_run_def is not None:
        effective_run_def = effective_run_def.strip() or None
    if compose_contracts is not None:
        return bool(compose_contracts or effective_run_def), effective_run_def
    raw_flag = (
        src_env.get("AURASPROUT_COMPOSE_CONTRACTS")
        or os.environ.get("AURASPROUT_COMPOSE_CONTRACTS")
        or ""
    ).strip().lower()
    enabled = raw_flag in {"1", "true", "yes", "on"} or effective_run_def is not None
    return enabled, effective_run_def


def compose_launch_env(
    app_id: str,
    base_env: Optional[Dict[str, str]] = None,
    *,
    paths: Optional[SproutPaths] = None,
    run_def_name: Optional[str] = None,
    seed_entry_points_enabled: bool = True,
) -> Tuple[Dict[str, str], RuntimeComposition]:
    """Resolve ``app_id`` contracts, seed ``dist-info`` shims, and return composed env."""
    resolved_paths = paths or SproutPaths()
    registry = InstalledAppsRegistry(paths=resolved_paths)
    if run_def_name:
        store = RunDefinitionStore(paths=resolved_paths)
        definition = store.get(run_def_name)
        if definition is None:
            raise RunDefinitionError(f"Unknown run definition: {run_def_name!r}")
        comp = resolve_run_definition(definition, registry)
    else:
        comp = resolve_contract_graph(app_id, registry)

    if seed_entry_points_enabled and comp.ok:
        seed_dir = composition_seed_dir(resolved_paths.user_root, comp)
        compose_with_entry_points(comp, seed_dir)

    composed_env = comp.build_env(base_env)
    return composed_env, comp
