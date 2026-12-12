"""TG5: CLI subcommands (`aurasprout contracts ...`) and opt-in launch wiring."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Dict, List, Optional

from aurasprout.cli import main as cli_main
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.contract_launch import compose_launch_env, should_compose_contracts
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry


def _isolated_paths(tmp_path: Path) -> SproutPaths:
    paths = SproutPaths(cell_root=tmp_path, user_root=tmp_path)
    assert tmp_path in paths.installed_registry_file.parents
    return paths


def _register_workspace(
    reg: InstalledAppsRegistry,
    root: Path,
    app_id: str,
    *,
    provides: Optional[List[Dict[str, str]]] = None,
    deps: Optional[List[Dict[str, str]]] = None,
    entry_points: Optional[Dict[str, str]] = None,
) -> Path:
    app = root / app_id
    pkg = app_id.replace("-", "_")
    (app / "src" / pkg).mkdir(parents=True, exist_ok=True)
    (app / "src" / pkg / "__init__.py").write_text("", encoding="utf-8")
    manifest: Dict[str, object] = {"appId": app_id, "name": app_id, "version": "1.0.0"}
    if provides:
        manifest["providesContracts"] = provides
    if deps:
        manifest["dependencies"] = deps
    (app / "app.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    ep_toml = ""
    if entry_points:
        body = "\n".join(f'{k} = "{v}"' for k, v in entry_points.items())
        ep_toml = f'[project.entry-points."demo.providers"]\n{body}\n'
    (app / "pyproject.toml").write_text(
        f'[project]\nname = "{app_id}"\nversion = "1.0.0"\n{ep_toml}', encoding="utf-8"
    )
    reg.register(
        InstalledAppRecord(
            app_id=app_id,
            name=app_id,
            version="1.0.0",
            install_path=str(app),
            mvenv_name="auracore",
            source_path=str(app),
        )
    )
    return app


def test_cli_contracts_run_def_and_resolve(tmp_path: Path, capsys) -> None:
    paths = _isolated_paths(tmp_path)
    reg = InstalledAppsRegistry(paths=paths)
    _register_workspace(reg, tmp_path, "aurarouter", deps=[{"contractId": "aurarouter.provider", "version": "1.0"}])
    _register_workspace(
        reg, tmp_path, "aurarouter-gemini",
        provides=[{"id": "aurarouter.provider", "version": "1.0.0"}],
        entry_points={"gemini": "aurarouter_gemini:get_provider"},
    )
    _register_workspace(
        reg, tmp_path, "aurarouter-antigravity",
        provides=[{"id": "aurarouter.provider", "version": "1.1.0"}],
        entry_points={"antigravity": "aurarouter_antigravity:get_provider"},
    )

    rc = cli_main([
        "--cell-root", str(tmp_path), "--user-root", str(tmp_path),
        "contracts", "run-def", "save", "gemini-only",
        "--root", "aurarouter", "--exclude", "aurarouter-antigravity", "--json",
    ])
    assert rc == 0
    saved = json.loads(capsys.readouterr().out)
    assert saved["name"] == "gemini-only"

    rc = cli_main([
        "--cell-root", str(tmp_path), "--user-root", str(tmp_path),
        "contracts", "resolve", "aurarouter", "--run-def", "gemini-only", "--seed", "--json",
    ])
    assert rc == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["selections"]["aurarouter.provider"] == "aurarouter-gemini"
    assert Path(resolved["seed"]["seedDir"]).is_dir()

    rc = cli_main([
        "--cell-root", str(tmp_path), "--user-root", str(tmp_path),
        "contracts", "graph", "aurarouter", "--json",
    ])
    assert rc == 0
    graph_out = json.loads(capsys.readouterr().out)
    assert graph_out["selections"]["aurarouter.provider"] == "aurarouter-antigravity"


def test_opt_in_launch_env_composition(tmp_path: Path) -> None:
    paths = _isolated_paths(tmp_path)
    reg = InstalledAppsRegistry(paths=paths)
    _register_workspace(reg, tmp_path, "router", deps=[{"contractId": "p", "version": "1.0"}])
    plug = _register_workspace(
        reg, tmp_path, "router-plug",
        provides=[{"id": "p", "version": "1.0.0"}],
        entry_points={"plug": "router_plug:get_provider"},
    )

    assert should_compose_contracts(env={}) == (False, None)
    assert should_compose_contracts(env={"AURASPROUT_COMPOSE_CONTRACTS": "1"}) == (True, None)
    assert should_compose_contracts(env={"AURASPROUT_RUN_DEF": "custom"}) == (True, "custom")

    env, comp = compose_launch_env("router", {"PYTHONPATH": ""}, paths=paths)
    assert comp.ok
    parts = env["PYTHONPATH"].split(os.pathsep)
    assert str(plug / "src") in parts
    assert any("compositions" in p for p in parts)
