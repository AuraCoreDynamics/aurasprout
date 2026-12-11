"""TG3: persisted named run definitions, per-composition exclusions and pins."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.contract_resolver import resolve_contract_graph
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry
from aurasprout.installer.run_definitions import (
    RunDefinition,
    RunDefinitionError,
    RunDefinitionStore,
    resolve_run_definition,
)


def _isolated_registry(tmp_path: Path) -> InstalledAppsRegistry:
    """Registry fully rooted in ``tmp_path`` (never the user's real AuraSprout home)."""
    reg = InstalledAppsRegistry(
        apps_dir=tmp_path / "_apps", registry_file=tmp_path / "installed_apps.json"
    )
    assert tmp_path in reg.registry_file.parents, "test registry escaped tmp_path"
    return reg


def _store(tmp_path: Path) -> RunDefinitionStore:
    store = RunDefinitionStore(tmp_path / "run_definitions.json")
    assert tmp_path in store.path.parents, "test store escaped tmp_path"
    return store


def _app(
    reg: InstalledAppsRegistry,
    root: Path,
    app_id: str,
    version: str = "1.0.0",
    provides: Optional[List[Dict[str, str]]] = None,
    deps: Optional[List[Dict[str, str]]] = None,
) -> None:
    app = root / app_id
    (app / "src").mkdir(parents=True, exist_ok=True)
    manifest: Dict[str, object] = {"appId": app_id, "name": app_id, "version": version}
    if provides:
        manifest["providesContracts"] = provides
    if deps:
        manifest["dependencies"] = deps
    (app / "app.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    reg.register(
        InstalledAppRecord(
            app_id=app_id, name=app_id, version=version,
            install_path=str(app), mvenv_name="auracore", source_path=str(app),
        )
    )


@pytest.fixture()
def router_reg(tmp_path: Path) -> InstalledAppsRegistry:
    reg = _isolated_registry(tmp_path)
    _app(reg, tmp_path, "aurarouter", deps=[{"contractId": "aurarouter.provider", "version": "1.0"}])
    _app(reg, tmp_path, "aurarouter-gemini", "0.1.0", provides=[{"id": "aurarouter.provider", "version": "1.0.0"}])
    _app(reg, tmp_path, "aurarouter-antigravity", "0.2.0", provides=[{"id": "aurarouter.provider", "version": "1.1.0"}])
    return reg


# --- model validation ------------------------------------------------------------ #
def test_defaults_to_auto_with_no_restrictions() -> None:
    d = RunDefinition(name="dev", root_app_id="aurarouter")
    assert d.mode == "auto" and d.allow_apps == () and d.exclude_apps == ()


@pytest.mark.parametrize(
    ("kwargs", "fragment"),
    [
        ({"mode": "fuzzy"}, "mode must be"),
        ({"mode": "auto", "allow_apps": ("x",)}, "allowApps only applies"),
        ({"mode": "explicit", "allow_apps": ("x",), "exclude_apps": ("x",)}, "both allowed and excluded"),
        ({"exclude_apps": ("aurarouter",)}, "cannot be excluded"),
        ({"pins": {"x": "not a spec"}}, "invalid pin"),
    ],
)
def test_invalid_definitions_are_rejected(kwargs: dict, fragment: str) -> None:
    with pytest.raises(RunDefinitionError, match=fragment):
        RunDefinition(name="dev", root_app_id="aurarouter", **kwargs)


def test_from_dict_rejects_unknown_keys_and_bad_types() -> None:
    with pytest.raises(RunDefinitionError, match="unknown run definition keys: excludes"):
        RunDefinition.from_dict({"name": "d", "rootAppId": "a", "excludes": ["x"]})
    with pytest.raises(RunDefinitionError, match="must be a list of strings"):
        RunDefinition.from_dict({"name": "d", "rootAppId": "a", "excludeApps": "x"})
    with pytest.raises(RunDefinitionError, match="missing required 'rootAppId'"):
        RunDefinition.from_dict({"name": "d"})


def test_dict_round_trip_is_canonical() -> None:
    d = RunDefinition.from_dict(
        {"name": "d", "rootAppId": "a", "mode": "explicit",
         "allowApps": ["z", "b", "b"], "excludeApps": ["q"], "pins": {"b": ">=1"}, "description": "x"}
    )
    assert d.allow_apps == ("b", "z")  # sorted + de-duplicated
    assert RunDefinition.from_dict(d.to_dict()) == d


def test_identifiers_cannot_escape_via_path_tricks() -> None:
    with pytest.raises(Exception):
        RunDefinition(name="../evil", root_app_id="a")


# --- store ------------------------------------------------------------------------ #
def test_store_save_get_list_delete(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert store.list() == [] and store.get("dev") is None
    store.save(RunDefinition(name="zeta", root_app_id="a"))
    store.save(RunDefinition(name="dev", root_app_id="a", exclude_apps=("b",)))
    assert [d.name for d in store.list()] == ["dev", "zeta"]
    assert store.get("dev").exclude_apps == ("b",)
    assert store.delete("dev") is True and store.delete("dev") is False
    assert [d.name for d in store.list()] == ["zeta"]


def test_store_overwrites_same_name(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(RunDefinition(name="dev", root_app_id="a"))
    store.save(RunDefinition(name="dev", root_app_id="a", exclude_apps=("b",)))
    assert len(store.list()) == 1 and store.get("dev").exclude_apps == ("b",)


def test_store_file_is_versioned_and_leaves_no_temp_file(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.save(RunDefinition(name="dev", root_app_id="a"))
    doc = json.loads(store.path.read_text(encoding="utf-8"))
    assert doc["schemaVersion"] == 1 and "dev" in doc["definitions"]
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize(
    "content",
    ["{not json", json.dumps({"definitions": {}}), json.dumps({"schemaVersion": 99, "definitions": {}}),
     json.dumps({"schemaVersion": 1, "definitions": []})],
)
def test_corrupt_or_unsupported_store_fails_loudly_not_silently(tmp_path: Path, content: str) -> None:
    store = _store(tmp_path)
    store.path.write_text(content, encoding="utf-8")
    with pytest.raises(RunDefinitionError):
        store.list()
    with pytest.raises(RunDefinitionError):
        store.save(RunDefinition(name="dev", root_app_id="a"))  # never clobbers a file it can't read


def test_default_location_comes_from_sprout_paths(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path, user_root=tmp_path)
    assert RunDefinitionStore(paths=paths).path == tmp_path / "run_definitions.json"


# --- resolution: the aurarouter-gemini use case ------------------------------------ #
def test_exclusion_is_scoped_to_the_definition_not_global(
    tmp_path: Path, router_reg: InstalledAppsRegistry
) -> None:
    no_gemini = RunDefinition(name="no-gemini", root_app_id="aurarouter", exclude_apps=("aurarouter-antigravity",))
    comp = resolve_run_definition(no_gemini, router_reg)
    assert comp.selections["aurarouter.provider"] == "aurarouter-gemini"
    # A different composition of the same registry is unaffected.
    assert resolve_contract_graph("aurarouter", router_reg).selections["aurarouter.provider"] == "aurarouter-antigravity"
    assert resolve_run_definition(RunDefinition(name="auto", root_app_id="aurarouter"), router_reg).selections[
        "aurarouter.provider"
    ] == "aurarouter-antigravity"


def test_explicit_definition_loads_only_allowed_provider(router_reg: InstalledAppsRegistry) -> None:
    d = RunDefinition(name="pinned", root_app_id="aurarouter", mode="explicit", allow_apps=("aurarouter-gemini",))
    comp = resolve_run_definition(d, router_reg)
    assert comp.ok and comp.selections["aurarouter.provider"] == "aurarouter-gemini"
    assert not any("antigravity" in p for p in comp.pythonpath_entries)


def test_version_pin_rejects_installed_version(router_reg: InstalledAppsRegistry) -> None:
    d = RunDefinition(name="p", root_app_id="aurarouter", pins={"aurarouter-antigravity": "==0.1.0"})
    comp = resolve_run_definition(d, router_reg)
    assert comp.selections["aurarouter.provider"] == "aurarouter-gemini"
    reasons = {n.app_id: n.exclusion_reason for n in comp.nodes if n.excluded}
    assert "does not satisfy pin" in reasons["aurarouter-antigravity"]


def test_unknown_app_names_produce_typo_warnings(router_reg: InstalledAppsRegistry) -> None:
    d = RunDefinition(
        name="typo", root_app_id="aurarouter",
        exclude_apps=("aurarouter-gemin",), pins={"aurarouter-antigravty": ">=1"},
    )
    comp = resolve_run_definition(d, router_reg)
    typos = sorted(c.contract_id for c in comp.conflicts if c.kind == "unknown-app")
    assert typos == ["aurarouter-antigravty", "aurarouter-gemin"]
    assert all(c.severity == "warning" for c in comp.conflicts if c.kind == "unknown-app")
    assert comp.ok  # warnings never fail a composition


def test_catalog_app_in_definition_is_not_a_typo(router_reg: InstalledAppsRegistry) -> None:
    d = RunDefinition(name="d", root_app_id="aurarouter", exclude_apps=("aurarouter-claude",))
    remote = {"appId": "aurarouter-claude", "version": "0.3.0",
              "providesContracts": [{"id": "aurarouter.provider", "version": "1.0.0"}]}
    comp = resolve_run_definition(d, router_reg, catalog_manifests=[remote])
    assert not [c for c in comp.conflicts if c.kind == "unknown-app"]


def test_definition_survives_store_round_trip_then_resolves_identically(
    tmp_path: Path, router_reg: InstalledAppsRegistry
) -> None:
    store = _store(tmp_path)
    original = RunDefinition(name="rt", root_app_id="aurarouter", exclude_apps=("aurarouter-antigravity",))
    store.save(original)
    loaded = store.get("rt")
    assert loaded == original
    assert resolve_run_definition(loaded, router_reg).selections == resolve_run_definition(original, router_reg).selections
