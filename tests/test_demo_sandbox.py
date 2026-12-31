"""Unit and E2E tests for `aurasprout.demo.sandbox.*` and reusable `CatalogManagerPanel`."""

from __future__ import annotations

import gc
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest

from aurasprout.cli import main as cli_main
from aurasprout.contracts.paths import SproutPaths
from aurasprout.demo.sandbox import (
    DemoCatalogHost,
    SandboxLaunchSpec,
    SandboxSpawner,
)
from aurasprout.installer.engine import SproutInstallerEngine


def _make_sample_app(root: Path, app_id: str = "demo-tool", version: str = "0.1.0") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    pkg_dir = root / "demo_tool"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
    (pkg_dir / "app.py").write_text(f'print("DEMO_TOOL_OK:{app_id}:{version}")\n', encoding="utf-8")
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=61.0"]\nbuild-backend = "setuptools.build_meta"\n\n'
        f'[project]\nname = "{app_id}"\nversion = "{version}"\n'
        'dependencies = []\n\n[tool.setuptools.packages.find]\ninclude = ["demo_tool*"]\n',
        encoding="utf-8",
    )
    manifest = {
        "schemaVersion": "1.0",
        "appId": app_id,
        "name": f"Demo Tool ({app_id})",
        "displayName": f"Demo Tool ({app_id})",
        "version": version,
        "description": "Demo app for Windows Sandbox E2E testing",
        "distribution": {
            "pythonPackage": ".",
            "createLaunchers": False,
            "createDesktopShortcut": False,
        },
        "guiEntryPoints": [
            {
                "name": "main",
                "context": "Python",
                "entryCommand": "-m demo_tool.app",
                "description": "Run demo tool",
            }
        ],
    }
    (root / "app.manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


def test_demo_catalog_host_git_build_move_push_and_client_install(tmp_path: Path) -> None:
    host_paths = SproutPaths(cell_root=tmp_path / "host_cell", user_root=tmp_path / "host_user")
    host = DemoCatalogHost(demo_root=tmp_path / "demo_root", paths=host_paths)

    init_res = host.init_catalog(catalog_name="Sandbox E2E Catalog", branch="main")
    assert init_res["initialized"] is True
    assert (host.remote_repo_dir / "HEAD").is_file()
    assert (host.work_catalog_dir / "catalog.json").is_file()
    assert (host.work_catalog_dir / "index.html").is_file()

    app_src = _make_sample_app(tmp_path / "app_src", app_id="sbx-demo-app", version="1.2.3")
    reg_entry = host.register_app(app_src)
    assert reg_entry["appId"] == "sbx-demo-app"
    assert reg_entry["version"] == "1.2.3"

    built = host.build_distribution("sbx-demo-app")
    staged_apkg = Path(built["apkgPath"])
    assert staged_apkg.is_file()

    # Publishing staged .apkg moves it into catalog/apps/sbx-demo-app/ and pushes to bare remote
    pub_res = host.publish_distribution(staged_apkg, channel="stable", move_staged=True, push=True)
    assert pub_res["movedStaged"] is True
    assert not staged_apkg.exists()
    assert (host.work_catalog_dir / "apps" / "sbx-demo-app" / "sbx-demo-app-1.2.3.apkg").is_file()
    assert pub_res["pushed"]["action"] == "push"

    # Simulated sandbox client pulls from host's bare Git remote and installs non-editably
    client_paths = SproutPaths(cell_root=tmp_path / "sbx_cell", user_root=tmp_path / "sbx_user")
    mvenv_mgr = MvenvManager(tmp_path / "sbx_mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-sbx-demo-app", base_python=sys.executable, sovereign=False)
    )
    client_installer = SproutInstallerEngine(paths=client_paths, mvenv_manager=mvenv_mgr)
    rec = client_installer.install_from_catalog(
        source=str(host.remote_repo_dir),
        app_id="sbx-demo-app",
        mvenv_name="sprout-sbx-demo-app",
        create_shortcut=False,
    )
    assert rec.app_id == "sbx-demo-app"
    assert rec.version == "1.2.3"
    assert rec.attached_mode == "extracted"


def test_sandbox_spawner_multi_instance_wsb_and_bootstrap(tmp_path: Path) -> None:
    host_paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    host = DemoCatalogHost(demo_root=tmp_path / "demo_root", paths=host_paths)
    host.init_catalog()

    spawner = SandboxSpawner(host)

    # Instance 1: Interactive desktop demo
    rec1 = spawner.spawn(
        SandboxLaunchSpec(
            instance_id="demo-ui-1",
            mode="interactive",
            ui_mode="desktop",
            networking=True,
            memory_mb=4096,
            preinstall_apps=["sbx-demo-app"],
        ),
        dry_run=True,
    )
    # Instance 2: Non-interactive air-gapped verification test
    launched_paths: list[Path] = []
    rec2 = spawner.spawn(
        SandboxLaunchSpec(
            instance_id="ci-e2e-2",
            mode="noninteractive",
            ui_mode="none",
            networking=False,
            memory_mb=2048,
        ),
        dry_run=False,
        launcher=lambda p: launched_paths.append(p) or 4242,
    )

    assert len(launched_paths) == 1
    assert rec2.pid == 4242
    assert rec1.instance_dir != rec2.instance_dir
    assert Path(rec1.wsb_path).is_file()
    assert Path(rec2.wsb_path).is_file()

    # Validate generated XML structure & ReadOnly isolation
    tree = ET.parse(rec1.wsb_path)
    root = tree.getroot()
    assert root.findtext("Networking") == "Enable"
    assert root.findtext("MemoryInMB") == "4096"
    mapped = root.findall("./MappedFolders/MappedFolder")
    ro_by_dst = {el.findtext("SandboxFolder"): el.findtext("ReadOnly") for el in mapped}
    assert ro_by_dst[r"C:\AuraDemo\remote\demo-catalog.git"] == "true"
    assert ro_by_dst[r"C:\AuraDemo\bootstrap"] == "true"
    assert ro_by_dst[r"C:\AuraDemo\instance"] == "true"
    assert ro_by_dst[r"C:\AuraDemo\output"] == "false"

    ps1_text = Path(rec1.bootstrap_script).read_text(encoding="utf-8")
    assert "git config --global --add safe.directory '*'" in ps1_text
    assert "self-install" in ps1_text
    assert "sbx-demo-app" in ps1_text

    # Simulate non-interactive sandbox result output and confirm list_instances parses it
    Path(rec2.result_file).write_text(
        json.dumps({"instanceId": "ci-e2e-2", "success": True, "verifiedAppId": "sbx-demo-app"}),
        encoding="utf-8",
    )
    instances = {item["instance_id"]: item for item in spawner.list_instances()}
    assert instances["demo-ui-1"]["state"] == "prepared"
    assert instances["ci-e2e-2"]["state"] == "passed"
    assert instances["ci-e2e-2"]["result"]["verifiedAppId"] == "sbx-demo-app"


def test_demo_sandbox_cli_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    demo_root = tmp_path / "cli_demo"
    user_root = tmp_path / "cli_user"
    app_src = _make_sample_app(tmp_path / "cli_app", app_id="cli-demo", version="2.0.0")

    rc = cli_main(
        [
            "--user-root",
            str(user_root),
            "demo",
            "sandbox",
            "--demo-root",
            str(demo_root),
            "init",
            "--json",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["initialized"] is True

    rc = cli_main(
        [
            "--user-root",
            str(user_root),
            "demo",
            "sandbox",
            "--demo-root",
            str(demo_root),
            "register",
            str(app_src),
            "--json",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["appId"] == "cli-demo"

    rc = cli_main(
        [
            "--user-root",
            str(user_root),
            "demo",
            "sandbox",
            "--demo-root",
            str(demo_root),
            "publish",
            "--json",
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["publishedCount"] == 1

    rc = cli_main(
        [
            "--user-root",
            str(user_root),
            "demo",
            "sandbox",
            "--demo-root",
            str(demo_root),
            "spawn",
            "--id",
            "cli-sbx-1",
            "--dry-run",
            "--json",
        ]
    )
    assert rc == 0
    spawned = json.loads(capsys.readouterr().out)
    assert spawned["instance_id"] == "cli-sbx-1"
    assert Path(spawned["wsb_path"]).is_file()


def test_demo_sandbox_console_reuses_catalog_manager_panel(tmp_path: Path) -> None:
    try:
        import tkinter as tk
    except (ImportError, ModuleNotFoundError) as exc:
        pytest.skip(f"Tkinter unavailable: {exc}")
        return

    from aurasprout.demo.sandbox.gui import DemoSandboxConsole
    from aurasprout.demo.sandbox.catalog_panel import CatalogManagerPanel

    paths = SproutPaths(cell_root=tmp_path / "gui_cell", user_root=tmp_path / "gui_user")
    host = DemoCatalogHost(demo_root=tmp_path / "gui_demo", paths=paths)
    host.init_catalog()
    app_src = _make_sample_app(tmp_path / "gui_app", app_id="gui-demo-app", version="0.5.0")
    host.register_app(app_src)
    host.build_and_publish_all(push=True)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"No Tk display available: {exc}")
        return

    console = None
    try:
        console = DemoSandboxConsole(root, host=host, paths=paths)
        console.pack(fill=tk.BOTH, expand=True)
        root.update()
        assert isinstance(console.catalog_panel, CatalogManagerPanel)
        assert "gui-demo-app" in console.apps_tree.get_children()
        default_src = console.host.sources_registry.get_default_source()
        assert Path(default_src).resolve() == host.work_catalog_dir.resolve()
        console.catalog_panel._on_catalog_loaded(
            host.catalog_manager.manifest, str(host.work_catalog_dir)
        )
        assert "gui-demo-app" in console.catalog_panel.catalog_tree.get_children()
    finally:
        if console is not None:
            console.destroy()
        root.destroy()
        del console, root
        gc.collect()
