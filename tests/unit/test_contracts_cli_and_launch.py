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


def test_cli_contracts_graph_catalog_install_status(tmp_path: Path, capsys) -> None:
    import hashlib

    paths = _isolated_paths(tmp_path)
    reg = InstalledAppsRegistry(paths=paths)
    _register_workspace(reg, tmp_path, "root", deps=[{"contractId": "c.remote", "version": "1.0"}])

    cat_dir = tmp_path / "local_catalog"
    (cat_dir / "channels" / "stable").mkdir(parents=True)
    remote_bytes = json.dumps(
        {
            "appId": "remote-app",
            "name": "Remote App",
            "version": "2.0.0",
            "providesContracts": [{"id": "c.remote", "version": "1.0.0"}],
        }
    ).encode("utf-8")
    (cat_dir / "channels" / "stable" / "remote-app.manifest.json").write_bytes(remote_bytes)
    sha = hashlib.sha256(remote_bytes).hexdigest()
    (cat_dir / "catalog.json").write_text(
        json.dumps(
            {
                "catalogName": "Local",
                "baseUrl": str(cat_dir),
                "apps": {
                    "remote-app": {
                        "name": "remote-app",
                        "displayName": "Remote App",
                        "latestVersion": "2.0.0",
                        "channel": "stable",
                        "versions": {
                            "2.0.0": {
                                "version": "2.0.0",
                                "channel": "stable",
                                "manifestUri": "channels/stable/remote-app.manifest.json",
                                "manifestSha256": sha,
                            }
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    rc = cli_main(
        [
            "--cell-root",
            str(tmp_path),
            "--user-root",
            str(tmp_path),
            "contracts",
            "graph",
            "root",
            "--catalog",
            str(cat_dir),
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["installStatus"] == [
        {
            "appId": "remote-app",
            "catalogVersion": "2.0.0",
            "installedVersion": None,
            "state": "available",
        }
    ]


def test_supervisor_start_installed_service_composes_entry_points(tmp_path: Path) -> None:
    import sys
    import time
    from aurasprout.ipc.server import IpcBridgeServer
    from aurasprout.supervisor.runner import SproutSupervisor

    paths = _isolated_paths(tmp_path)
    reg = InstalledAppsRegistry(paths=paths)

    svc_dir = _register_workspace(
        reg, tmp_path, "router-svc", deps=[{"contractId": "demo.prov", "version": "1.0"}]
    )
    out_file = tmp_path / "discovered.json"
    (svc_dir / "svc_main.py").write_text(
        "import json, sys\n"
        "from importlib.metadata import entry_points\n"
        "from pathlib import Path\n"
        "eps = {e.name: e.value for e in entry_points(group='demo.providers')}\n"
        f"Path({str(out_file)!r}).write_text(json.dumps(eps), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (svc_dir / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "router-svc",
                "name": "router-svc",
                "version": "1.0.0",
                "dependencies": [{"contractId": "demo.prov", "version": "1.0"}],
                "services": [
                    {
                        "masId": "router-svc-node",
                        "displayName": "Router Svc",
                        "mode": "LocalOnly",
                        "runtime": "Python",
                        "pythonConfig": {"scriptPath": "svc_main.py"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    # Point python_path to sys.executable
    rec = reg.get("router-svc")
    assert rec is not None
    rec.python_path = sys.executable
    reg.register(rec)

    _register_workspace(
        reg,
        tmp_path,
        "router-plug",
        provides=[{"id": "demo.prov", "version": "1.0.0"}],
        entry_points={"plug": "router_plug:get_provider"},
    )

    ipc = IpcBridgeServer(paths=paths, port=0)
    ipc.start()
    try:
        sup = SproutSupervisor(ipc_server=ipc, registry=reg, paths=paths)
        # 1. Default (opt-in disabled): plugin NOT discovered
        st = sup.start_installed_service("router-svc")
        deadline = time.time() + 5.0
        while not out_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        sup.stop_process(st.mas_id)
        assert out_file.exists()
        assert json.loads(out_file.read_text(encoding="utf-8")) == {}
        out_file.unlink()

        # 2. Opt-in enabled: plugin IS discovered via importlib.metadata.entry_points
        st2 = sup.start_installed_service("router-svc", compose_contracts=True)
        deadline = time.time() + 5.0
        while not out_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        sup.stop_process(st2.mas_id)
        assert out_file.exists()
        assert json.loads(out_file.read_text(encoding="utf-8")) == {
            "plug": "router_plug:get_provider"
        }
    finally:
        ipc.stop()
