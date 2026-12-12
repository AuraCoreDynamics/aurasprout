"""TG1: schema-correct, versioned, transitive contract resolution."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from aurasprout.installer.contract_resolver import (
    ContractConflict,
    ResolutionPolicy,
    normalize_specifier,
    resolve_contract_graph,
    version_satisfies,
)
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry


def _isolated_registry(tmp_path: Path) -> InstalledAppsRegistry:
    """Registry fully rooted in ``tmp_path`` (never the user's real AuraSprout home)."""
    reg = InstalledAppsRegistry(
        apps_dir=tmp_path / "_apps", registry_file=tmp_path / "installed_apps.json"
    )
    assert tmp_path in reg.registry_file.parents, "test registry escaped tmp_path"
    return reg


def _app(
    reg: InstalledAppsRegistry,
    root: Path,
    app_id: str,
    version: str = "1.0.0",
    provides: Optional[List[Dict[str, str]]] = None,
    deps: Optional[List[Dict[str, str]]] = None,
    extra: Optional[Dict[str, Any]] = None,
    requirements: Optional[List[str]] = None,
) -> Path:
    app_dir = root / app_id
    (app_dir / "src").mkdir(parents=True, exist_ok=True)
    manifest: Dict[str, Any] = {"appId": app_id, "name": app_id, "version": version}
    if provides:
        manifest["providesContracts"] = provides
    if deps:
        manifest["dependencies"] = deps
    manifest.update(extra or {})
    (app_dir / "app.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if requirements is not None:
        deps_toml = ", ".join(f'"{r}"' for r in requirements)
        (app_dir / "pyproject.toml").write_text(
            f'[project]\nname = "{app_id}"\nversion = "{version}"\ndependencies = [{deps_toml}]\n',
            encoding="utf-8",
        )
    reg.register(
        InstalledAppRecord(
            app_id=app_id,
            name=app_id,
            version=version,
            install_path=str(app_dir),
            mvenv_name="auracore",
            source_path=str(app_dir),
        )
    )
    return app_dir


def _dep(cid: str, version: str = "1.0", preferred: Optional[str] = None) -> Dict[str, str]:
    d = {"contractId": cid, "version": version}
    if preferred:
        d["preferredImplementationAppId"] = preferred
    return d


def _prov(cid: str, version: str = "1.0.0") -> Dict[str, str]:
    return {"id": cid, "version": version}


@pytest.fixture()
def reg(tmp_path: Path) -> InstalledAppsRegistry:
    return _isolated_registry(tmp_path)


# --- version semantics ------------------------------------------------------ #
@pytest.mark.parametrize(
    ("version", "spec", "expected"),
    [
        ("1.4.0", "1.2", True),  # bare = same-major compatible
        ("2.0.0", "1.2", False),
        ("1.1.0", "1.2", False),
        ("1.4.0", ">=1.2,<1.5", True),
        ("1.5.0", ">=1.2,<1.5", False),
        ("3.0.0", "*", True),
        ("3.0.0", "", True),
        ("not-a-version", "1.0", False),
    ],
)
def test_version_semantics(version: str, spec: str, expected: bool) -> None:
    assert version_satisfies(version, spec) is expected


def test_normalize_specifier_bare_is_same_major() -> None:
    assert str(normalize_specifier("1.2")) == "<2,>=1.2"


# --- transitive resolution against the real schema --------------------------- #
def test_transitive_chain_and_pythonpath_order(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    a = _app(reg, tmp_path, "app_a", deps=[_dep("contract.b")])
    b = _app(reg, tmp_path, "app_b", provides=[_prov("contract.b")], deps=[_dep("contract.c")])
    c = _app(reg, tmp_path, "app_c", provides=[_prov("contract.c")])

    comp = resolve_contract_graph("app_a", reg)

    assert comp.ok, comp.conflicts
    assert [n.app_id for n in comp.nodes] == ["app_c", "app_b", "app_a"]
    assert comp.selections == {"contract.b": "app_b", "contract.c": "app_c"}
    env = comp.build_env({"PYTHONPATH": ""})
    assert env["PYTHONPATH"].split(os.pathsep) == [str(c / "src"), str(b / "src"), str(a / "src")]


def test_legacy_flat_contract_shape_is_not_accepted(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    """providesContracts must use {id, version}; {contractId} is not a provider."""
    _app(reg, tmp_path, "app_a", deps=[_dep("contract.b")])
    _app(reg, tmp_path, "app_b", provides=[{"contractId": "contract.b"}])  # type: ignore[list-item]
    comp = resolve_contract_graph("app_a", reg)
    assert not comp.ok
    assert comp.unresolved_contracts == ["contract.b"]


def test_version_mismatch_is_unsatisfied(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(reg, tmp_path, "app_a", deps=[_dep("contract.b", "2.0")])
    _app(reg, tmp_path, "app_b", provides=[_prov("contract.b", "1.9.0")])
    comp = resolve_contract_graph("app_a", reg)
    assert not comp.ok
    assert [c.kind for c in comp.errors] == ["unsatisfied"]
    assert "offers 1.9.0" in comp.errors[0].detail


def test_two_requirers_must_agree_on_one_provider(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(reg, tmp_path, "root", deps=[_dep("x.left"), _dep("x.right")])
    _app(reg, tmp_path, "left", provides=[_prov("x.left")], deps=[_dep("shared", "1.0")])
    _app(reg, tmp_path, "right", provides=[_prov("x.right")], deps=[_dep("shared", ">=1.5")])
    _app(reg, tmp_path, "shared_impl", provides=[_prov("shared", "1.2.0")])
    comp = resolve_contract_graph("root", reg)
    assert any(c.kind == "version-mismatch" and c.contract_id == "shared" for c in comp.errors)


# --- deterministic provider selection ----------------------------------------- #
def _router_with_two_providers(tmp_path: Path, reg: InstalledAppsRegistry, preferred: Optional[str] = None):
    _app(reg, tmp_path, "aurarouter", deps=[_dep("aurarouter.provider", "1.0", preferred)])
    _app(reg, tmp_path, "aurarouter-gemini", "0.1.0", provides=[_prov("aurarouter.provider", "1.0.0")])
    _app(reg, tmp_path, "aurarouter-antigravity", "0.1.0", provides=[_prov("aurarouter.provider", "1.1.0")])


def test_auto_selects_one_provider_highest_version_and_warns(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _router_with_two_providers(tmp_path, reg)
    comp = resolve_contract_graph("aurarouter", reg)
    assert comp.ok
    assert comp.selections["aurarouter.provider"] == "aurarouter-antigravity"
    assert [n.app_id for n in comp.nodes] == ["aurarouter-antigravity", "aurarouter"]
    warns = [c for c in comp.conflicts if c.kind == "ambiguous"]
    assert len(warns) == 1 and warns[0].severity == "warning"
    assert not any("aurarouter-gemini" in p for p in comp.pythonpath_entries)


def test_preferred_implementation_wins_and_is_not_ambiguous(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _router_with_two_providers(tmp_path, reg, preferred="aurarouter-gemini")
    comp = resolve_contract_graph("aurarouter", reg)
    assert comp.selections["aurarouter.provider"] == "aurarouter-gemini"
    assert not [c for c in comp.conflicts if c.kind == "ambiguous"]


def test_policy_exclude_falls_back_to_other_provider(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _router_with_two_providers(tmp_path, reg)
    comp = resolve_contract_graph(
        "aurarouter", reg, policy=ResolutionPolicy.build(exclude_apps=["aurarouter-antigravity"])
    )
    assert comp.selections["aurarouter.provider"] == "aurarouter-gemini"
    excluded = {n.app_id: n.exclusion_reason for n in comp.nodes if n.excluded}
    assert excluded == {"aurarouter-antigravity": "excluded by policy"}


def test_explicit_mode_requires_allow_list(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _router_with_two_providers(tmp_path, reg)
    comp = resolve_contract_graph(
        "aurarouter", reg, policy=ResolutionPolicy.build(mode="explicit", allow_apps=["aurarouter-gemini"])
    )
    assert comp.selections["aurarouter.provider"] == "aurarouter-gemini"
    none_allowed = resolve_contract_graph("aurarouter", reg, policy=ResolutionPolicy.build(mode="explicit", allow_apps=[]))
    assert not none_allowed.ok


def test_version_pin_blocks_unpinned_version(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _router_with_two_providers(tmp_path, reg)
    comp = resolve_contract_graph(
        "aurarouter", reg, policy=ResolutionPolicy.build(pins={"aurarouter-antigravity": "==0.2.0"})
    )
    assert comp.selections["aurarouter.provider"] == "aurarouter-gemini"


def test_manifest_declared_exclusion_applies_within_composition(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(
        reg, tmp_path, "aurarouter", deps=[_dep("aurarouter.provider")],
        extra={"exclusions": ["aurarouter-antigravity"]},
    )
    _app(reg, tmp_path, "aurarouter-gemini", provides=[_prov("aurarouter.provider", "1.0.0")])
    _app(reg, tmp_path, "aurarouter-antigravity", provides=[_prov("aurarouter.provider", "1.1.0")])
    comp = resolve_contract_graph("aurarouter", reg)
    assert comp.selections["aurarouter.provider"] == "aurarouter-gemini"


# --- catalog-only nodes, cycles, requirement pins ------------------------------ #
def test_catalog_only_provider_is_reported_not_composed(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(reg, tmp_path, "app_a", deps=[_dep("contract.remote")])
    remote = {"appId": "app_remote", "version": "2.0.0", "providesContracts": [_prov("contract.remote", "1.0.0")]}
    comp = resolve_contract_graph("app_a", reg, catalog_manifests=[remote])
    assert comp.ok  # selectable, but flagged
    node = next(n for n in comp.nodes if n.app_id == "app_remote")
    assert node.status == "available"
    assert [c.kind for c in comp.conflicts] == ["not-installed"]
    assert all("app_remote" not in p for p in comp.pythonpath_entries)


def test_installed_provider_preferred_over_catalog_only(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(reg, tmp_path, "app_a", deps=[_dep("c")])
    _app(reg, tmp_path, "local_impl", provides=[_prov("c", "1.0.0")])
    remote = {"appId": "remote_impl", "version": "9.0.0", "providesContracts": [_prov("c", "1.9.0")]}
    comp = resolve_contract_graph("app_a", reg, catalog_manifests=[remote])
    assert comp.selections["c"] == "local_impl"


def test_cycle_is_reported_without_infinite_recursion(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(reg, tmp_path, "a", provides=[_prov("ca")], deps=[_dep("cb")])
    _app(reg, tmp_path, "b", provides=[_prov("cb")], deps=[_dep("ca")])
    comp = resolve_contract_graph("a", reg)
    assert comp.cycles and comp.cycles[0][0] == comp.cycles[0][-1]


def test_pyproject_pin_conflict_across_composed_apps(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(reg, tmp_path, "app_a", deps=[_dep("c")], requirements=["httpx>=0.28"])
    _app(reg, tmp_path, "app_b", provides=[_prov("c")], requirements=["httpx<0.25"])
    comp = resolve_contract_graph("app_a", reg)
    conflicts: List[ContractConflict] = [c for c in comp.conflicts if c.kind == "pin-conflict"]
    assert len(conflicts) == 1 and conflicts[0].contract_id == "httpx"
    assert not comp.ok


def test_compatible_pyproject_pins_do_not_conflict(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(reg, tmp_path, "app_a", deps=[_dep("c")], requirements=["httpx>=0.25"])
    _app(reg, tmp_path, "app_b", provides=[_prov("c")], requirements=["httpx>=0.27,<1"])
    assert resolve_contract_graph("app_a", reg).ok


def test_missing_root_is_unresolved(reg: InstalledAppsRegistry) -> None:
    comp = resolve_contract_graph("nope", reg)
    assert comp.unresolved_contracts == ["app:nope"] and not comp.ok


def test_composition_serializes_to_json(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _router_with_two_providers(tmp_path, reg)
    payload = resolve_contract_graph("aurarouter", reg).to_dict()
    assert json.loads(json.dumps(payload))["selections"]["aurarouter.provider"]


def test_app_manifest_preserves_exclusions() -> None:
    from aurasprout.catalog.models import AppManifest

    raw = {
        "appId": "aurarouter",
        "name": "AuraRouter",
        "version": "0.6.0",
        "exclusions": ["aurarouter-gemini"],
    }
    m = AppManifest.from_dict(raw)
    assert m.exclusions == ["aurarouter-gemini"]
    assert m.to_dict()["exclusions"] == ["aurarouter-gemini"]


def test_multi_provider_composition_in_explicit_and_multi_mode(
    tmp_path: Path, reg: InstalledAppsRegistry
) -> None:
    _router_with_two_providers(tmp_path, reg)
    comp_explicit = resolve_contract_graph(
        "aurarouter",
        reg,
        policy=ResolutionPolicy.build(
            mode="explicit",
            allow_apps=["aurarouter-antigravity", "aurarouter-gemini"],
        ),
    )
    assert comp_explicit.ok
    assert set(comp_explicit.selected_providers["aurarouter.provider"]) == {
        "aurarouter-antigravity",
        "aurarouter-gemini",
    }
    assert not [c for c in comp_explicit.conflicts if c.kind == "ambiguous"]
    assert any("aurarouter-antigravity" in p for p in comp_explicit.pythonpath_entries)
    assert any("aurarouter-gemini" in p for p in comp_explicit.pythonpath_entries)

    comp_multi = resolve_contract_graph(
        "aurarouter",
        reg,
        multi_provider_contracts=["aurarouter.provider"],
    )
    assert set(comp_multi.selected_providers["aurarouter.provider"]) == {
        "aurarouter-antigravity",
        "aurarouter-gemini",
    }


def test_open_interval_pyproject_pins_do_not_false_positive(
    tmp_path: Path, reg: InstalledAppsRegistry
) -> None:
    _app(reg, tmp_path, "app_a", deps=[_dep("c")], requirements=["httpx>1.0,<2.0"])
    _app(reg, tmp_path, "app_b", provides=[_prov("c")], requirements=["httpx>1.5,<3.0"])
    comp = resolve_contract_graph("app_a", reg)
    assert comp.ok
    assert not [c for c in comp.conflicts if c.kind == "pin-conflict"]


def test_cross_mvenv_composition_emits_warning(tmp_path: Path, reg: InstalledAppsRegistry) -> None:
    _app(reg, tmp_path, "app_a", deps=[_dep("c")])
    b_dir = tmp_path / "app_b"
    (b_dir / "src").mkdir(parents=True, exist_ok=True)
    (b_dir / "app.manifest.json").write_text(
        json.dumps({"appId": "app_b", "name": "app_b", "version": "1.0.0", "providesContracts": [_prov("c")]}),
        encoding="utf-8",
    )
    reg.register(
        InstalledAppRecord(
            app_id="app_b",
            name="app_b",
            version="1.0.0",
            install_path=str(b_dir),
            mvenv_name="other-mvenv",
            source_path=str(b_dir),
        )
    )
    comp = resolve_contract_graph("app_a", reg)
    assert comp.ok
    assert [c.kind for c in comp.conflicts if c.kind == "mvenv-mismatch"] == ["mvenv-mismatch"]


def test_manifest_exclusions_are_order_independent(
    tmp_path: Path, reg: InstalledAppsRegistry
) -> None:
    # First branch (c.first) loads an app that excludes 'bad_impl'; second branch (c.second) would pick 'bad_impl'.
    _app(reg, tmp_path, "root", deps=[_dep("c.second"), _dep("c.first")])
    _app(
        reg,
        tmp_path,
        "first_impl",
        provides=[_prov("c.first")],
        extra={"exclusions": ["bad_impl"]},
    )
    _app(reg, tmp_path, "bad_impl", provides=[_prov("c.second", "2.0.0")])
    _app(reg, tmp_path, "good_impl", provides=[_prov("c.second", "1.0.0")])

    comp = resolve_contract_graph("root", reg)
    assert comp.ok
    assert comp.selections["c.second"] == "good_impl"


