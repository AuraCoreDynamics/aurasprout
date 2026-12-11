"""TG2: entry-point seeding makes composed workspaces discoverable via importlib.metadata."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

from aurasprout.installer.contract_resolver import resolve_contract_graph
from aurasprout.installer.entrypoint_seed import (
    SEED_MARKER,
    compose_with_entry_points,
    composition_seed_dir,
    seed_entry_points,
)
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry


def _isolated_registry(tmp_path: Path) -> InstalledAppsRegistry:
    """Registry fully rooted in ``tmp_path`` (never the user's real AuraSprout home)."""
    reg = InstalledAppsRegistry(
        apps_dir=tmp_path / "_apps", registry_file=tmp_path / "installed_apps.json"
    )
    assert tmp_path in reg.registry_file.parents, "test registry escaped tmp_path"
    return reg

GROUP = "demo.providers"


def _workspace(
    reg: InstalledAppsRegistry,
    root: Path,
    app_id: str,
    *,
    deps: Optional[List[Dict[str, str]]] = None,
    provides: Optional[List[Dict[str, str]]] = None,
    entry_points: Optional[Dict[str, str]] = None,
    package: Optional[str] = None,
    egg_info: bool = False,
) -> Path:
    app = root / app_id
    pkg = package or app_id.replace("-", "_")
    (app / "src" / pkg).mkdir(parents=True)
    (app / "src" / pkg / "__init__.py").write_text(
        "def get_provider_metadata():\n    return {'name': '%s'}\n" % app_id, encoding="utf-8"
    )
    manifest: Dict[str, object] = {"appId": app_id, "name": app_id, "version": "1.0.0"}
    if deps:
        manifest["dependencies"] = deps
    if provides:
        manifest["providesContracts"] = provides
    (app / "app.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ep_toml = ""
    if entry_points:
        body = "\n".join(f'{k} = "{v}"' for k, v in entry_points.items())
        ep_toml = f'[project.entry-points."{GROUP}"]\n{body}\n'
    (app / "pyproject.toml").write_text(
        f'[project]\nname = "{app_id}"\nversion = "1.0.0"\n{ep_toml}', encoding="utf-8"
    )
    if egg_info:
        (app / "src" / f"{pkg}.egg-info").mkdir()
    reg.register(
        InstalledAppRecord(
            app_id=app_id, name=app_id, version="1.0.0",
            install_path=str(app), mvenv_name="auracore", source_path=str(app),
        )
    )
    return app


def _discover_in_subprocess(env: Dict[str, str]) -> Dict[str, str]:
    """Run a clean interpreter; report ``{entry-point name: value}`` for GROUP."""
    code = (
        "import json;from importlib.metadata import entry_points;"
        f"print(json.dumps({{e.name: e.value for e in entry_points(group='{GROUP}')}}))"
    )
    clean = {k: v for k, v in env.items() if k in ("PYTHONPATH", "SYSTEMROOT", "PATH", "TEMP", "TMP")}
    out = subprocess.run(
        [sys.executable, "-c", code], env=clean, capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout)


def _router_scenario(tmp_path: Path):
    reg = _isolated_registry(tmp_path)
    _workspace(reg, tmp_path, "router", deps=[{"contractId": "router.provider", "version": "1.0"}])
    plugin = _workspace(
        reg, tmp_path, "router-plugin",
        provides=[{"id": "router.provider", "version": "1.0.0"}],
        entry_points={"plugin": "router_plugin:get_provider_metadata"},
    )
    return reg, plugin


def test_entry_points_are_invisible_without_seeding(tmp_path: Path) -> None:
    reg, _ = _router_scenario(tmp_path)
    comp = resolve_contract_graph("router", reg)
    assert _discover_in_subprocess(comp.build_env({})) == {}


def test_seeded_workspace_is_discovered_via_importlib_metadata(tmp_path: Path) -> None:
    reg, _ = _router_scenario(tmp_path)
    comp = resolve_contract_graph("router", reg)
    compose_with_entry_points(comp, tmp_path / "seed")
    found = _discover_in_subprocess(comp.build_env({}))
    assert found == {"plugin": "router_plugin:get_provider_metadata"}


def test_source_workspaces_are_never_modified(tmp_path: Path) -> None:
    reg, plugin = _router_scenario(tmp_path)
    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if "seed" not in p.parts)
    comp = resolve_contract_graph("router", reg)
    seed_entry_points(comp, tmp_path / "seed")
    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if "seed" not in p.parts)
    assert before == after


def test_excluded_provider_is_not_seeded(tmp_path: Path) -> None:
    from aurasprout.installer.contract_resolver import ResolutionPolicy

    reg, _ = _router_scenario(tmp_path)
    _workspace(
        reg, tmp_path, "router-other",
        provides=[{"id": "router.provider", "version": "1.1.0"}],
        entry_points={"other": "router_other:get_provider_metadata"},
    )
    comp = resolve_contract_graph(
        "router", reg, policy=ResolutionPolicy.build(exclude_apps=["router-other"])
    )
    compose_with_entry_points(comp, tmp_path / "seed")
    assert set(_discover_in_subprocess(comp.build_env({}))) == {"plugin"}


def test_seeding_is_idempotent_and_removes_only_owned_stale_shims(tmp_path: Path) -> None:
    reg, _ = _router_scenario(tmp_path)
    seed = tmp_path / "seed"
    comp = resolve_contract_graph("router", reg)
    first = seed_entry_points(comp, seed)
    metadata = Path(first.distributions[-1].dist_info or "") / "METADATA"
    mtime = metadata.stat().st_mtime_ns
    seed_entry_points(comp, seed)
    assert metadata.stat().st_mtime_ns == mtime  # unchanged content is not rewritten

    stale = seed / "gone-9.9.dist-info"
    stale.mkdir()
    (stale / "INSTALLER").write_text(SEED_MARKER + "\n", encoding="utf-8")
    foreign = seed / "foreign-1.0.dist-info"
    foreign.mkdir()
    result = seed_entry_points(comp, seed)
    assert result.removed_stale == ["gone-9.9.dist-info"]
    assert foreign.exists() and not stale.exists()


def test_existing_egg_info_is_used_as_is_not_shimmed(tmp_path: Path) -> None:
    reg = _isolated_registry(tmp_path)
    _workspace(reg, tmp_path, "router", deps=[{"contractId": "c", "version": "1.0"}])
    _workspace(reg, tmp_path, "editable-plugin", provides=[{"id": "c", "version": "1.0.0"}], egg_info=True)
    comp = resolve_contract_graph("router", reg)
    result = seed_entry_points(comp, tmp_path / "seed")
    plug = next(d for d in result.distributions if d.app_id == "editable-plugin")
    assert plug.dist_info is None and plug.existing_metadata and plug.existing_metadata.endswith(".egg-info")


def test_app_without_pyproject_is_skipped_and_reported(tmp_path: Path) -> None:
    reg, plugin = _router_scenario(tmp_path)
    (plugin / "pyproject.toml").unlink()
    comp = resolve_contract_graph("router", reg)
    result = seed_entry_points(comp, tmp_path / "seed")
    assert "router-plugin" in result.skipped


def test_seed_dir_is_deterministic_per_composition(tmp_path: Path) -> None:
    reg, _ = _router_scenario(tmp_path)
    a = composition_seed_dir(tmp_path / "home", resolve_contract_graph("router", reg))
    b = composition_seed_dir(tmp_path / "home", resolve_contract_graph("router", reg))
    c = composition_seed_dir(tmp_path / "home", resolve_contract_graph("router-plugin", reg))
    assert a == b and a != c


def test_seed_dir_leads_pythonpath(tmp_path: Path) -> None:
    reg, _ = _router_scenario(tmp_path)
    comp = resolve_contract_graph("router", reg)
    compose_with_entry_points(comp, tmp_path / "seed")
    assert comp.pythonpath_entries[0] == str(tmp_path / "seed")
    compose_with_entry_points(comp, tmp_path / "seed")  # idempotent
    assert comp.pythonpath_entries.count(str(tmp_path / "seed")) == 1

