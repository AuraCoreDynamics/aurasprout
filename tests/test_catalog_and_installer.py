"""Unit & Integration tests for AuraSprout Catalog, Packager, Installer, Rollback & Hub."""

from __future__ import annotations

import json
import sys
import zipfile
from pathlib import Path

import pytest
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest

from aurasprout.catalog.crypto import compute_sha256
from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.models import AppManifest
from aurasprout.catalog.packager import SproutPackager
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine


def _make_sample_app(root: Path, app_id: str = "geo-demo", version: str = "1.0.0") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    pkg_dir = root / "geo_demo"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg_dir / "worker.py").write_text(
        "import os\nprint('WORKER_OK', os.environ.get('AURAGRID_MAS_ID', ''))\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        "[build-system]\nrequires = ['setuptools']\nbuild-backend = 'setuptools.build_meta'\n"
        f"[project]\nname = '{app_id}'\nversion = '{version}'\n"
        "[tool.setuptools]\npackages = ['geo_demo']\n",
        encoding="utf-8",
    )
    hooks_dir = root / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "post_install.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "install_dir = Path(os.environ['AURASPROUT_INSTALL_DIR'])\n"
        "(install_dir / 'hook_ran.txt').write_text(os.environ['AURASPROUT_VERSION'], encoding='utf-8')\n",
        encoding="utf-8",
    )
    manifest = {
        "appId": app_id,
        "name": "Geo Demo",
        "version": version,
        "description": "Canonical app.manifest.json fixture",
        "services": [
            {
                "masId": f"{app_id}-local",
                "mode": "LocalOnly",
                "runtime": "Python",
                "pythonConfig": {"scriptPath": "geo_demo/worker.py"},
            },
            {
                "masId": f"{app_id}-singleton",
                "mode": "CellSingleton",
                "runtime": "Python",
                "pythonConfig": {"scriptPath": "geo_demo/worker.py"},
            },
        ],
        "distribution": {
            "channels": ["stable", "preview"],
            "entrypointCommand": "-m geo_demo.worker",
            "defaultPort": 8081,
            "hooks": {"post_install": "hooks/post_install.py"},
            "tags": ["geospatial", "test"],
        },
    }
    (root / "app.manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


def test_canonical_manifest_required_and_loads(tmp_path: Path) -> None:
    app_src = _make_sample_app(tmp_path / "canonical_src", app_id="geo-demo", version="1.0.0")
    loaded = AppManifest.from_file(app_src)
    assert loaded.app_id == "geo-demo"
    assert loaded.version == "1.0.0"
    assert len(loaded.services) == 2
    assert loaded.services[0].mode == "LocalOnly"
    assert loaded.distribution.hooks["post_install"] == "hooks/post_install.py"

    legacy_only = tmp_path / "legacy_only"
    legacy_only.mkdir()
    (legacy_only / "app.json").write_text('{"name": "legacy-app"}', encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        AppManifest.from_file(legacy_only)


def test_package_publish_verify_install_update_and_rollback(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    # Pre-seed sovereign-false fast test mvenv using current conda python
    mvenv_mgr.create_venv(
        MvenvCreateRequest(
            name="sprout-geo-demo",
            base_python=sys.executable,
            sovereign=False,
        )
    )
    catalog_mgr = SproutCatalogManager(catalog_dir=tmp_path / "public_catalog", paths=paths)
    engine = SproutInstallerEngine(
        paths=paths,
        mvenv_manager=mvenv_mgr,
        catalog_manager=catalog_mgr,
    )

    src_v1 = _make_sample_app(tmp_path / "src_v1", version="1.0.0")
    packager1 = SproutPackager(src_v1)
    apkg1, sha1, size1 = packager1.package(tmp_path / "dist")
    assert apkg1.exists() and size1 > 0
    assert compute_sha256(apkg1) == sha1

    ver1 = catalog_mgr.publish_package(apkg1, channel="stable")
    assert ver1.bundle_sha256 == sha1
    assert (catalog_mgr.catalog_dir / "index.html").exists()
    html = (catalog_mgr.catalog_dir / "index.html").read_text(encoding="utf-8")
    assert (
        "cdn." not in html.lower()
        and "unpkg" not in html.lower()
        and "jsdelivr" not in html.lower()
    )

    rec1 = engine.install_from_catalog(
        source=str(catalog_mgr.catalog_dir),
        app_id="geo-demo",
        version="1.0.0",
        channel="stable",
    )
    assert rec1.version == "1.0.0"
    assert all(s.volunteer_enabled is False for s in rec1.services)
    assert (Path(rec1.install_path) / "hook_ran.txt").read_text(encoding="utf-8") == "1.0.0"

    # Zero .sprout/ writes during non-volunteered install
    assert not paths.leases_dir.exists() or not any(paths.leases_dir.iterdir())
    assert not paths.nodes_dir.exists() or not any(paths.nodes_dir.iterdir())

    # User writes data into app_data/
    user_note = Path(rec1.install_path) / "app_data" / "user_state.txt"
    user_note.write_text("preserve-me-across-upgrade-and-rollback", encoding="utf-8")

    # Upgrade to v2.0.0
    src_v2 = _make_sample_app(tmp_path / "src_v2", version="2.0.0")
    apkg2, _, _ = SproutPackager(src_v2).package(tmp_path / "dist")
    catalog_mgr.publish_package(apkg2, channel="stable")
    rec2 = engine.install_from_catalog(
        source=str(catalog_mgr.catalog_dir), app_id="geo-demo", version="2.0.0"
    )
    assert rec2.version == "2.0.0"
    assert "1.0.0" in rec2.previous_versions
    assert user_note.read_text(encoding="utf-8") == "preserve-me-across-upgrade-and-rollback"

    # Rollback to v1.0.0 -> app_data preserved & active_version.json updated
    rolled = engine.rollback_app("geo-demo", target_version="1.0.0")
    assert rolled.version == "1.0.0"
    assert user_note.read_text(encoding="utf-8") == "preserve-me-across-upgrade-and-rollback"
    ptr = engine.registry.read_active_version_pointer(Path(rolled.install_path))
    assert ptr is not None and ptr["activeVersion"] == "1.0.0"

    # Tampered package SHA-256 check fails cleanly
    bundle_in_cat = catalog_mgr.get_bundle_path("geo-demo", version="1.0.0")
    assert bundle_in_cat is not None
    with open(bundle_in_cat, "ab") as handle:
        handle.write(b"tamper")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        catalog_mgr.download_verified_package(
            str(catalog_mgr.catalog_dir), "geo-demo", version="1.0.0"
        )


def test_relink_apps_on_mvenv_merge(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-app-a", base_python=sys.executable, sovereign=False)
    )
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-app-b", base_python=sys.executable, sovereign=False)
    )

    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    src_a = _make_sample_app(tmp_path / "app_a", app_id="app-a", version="1.0.0")
    rec_a = engine.install_from_directory(src_a, mvenv_name="sprout-app-a")
    assert rec_a.mvenv_name == "sprout-app-a"

    merged = mvenv_mgr.merge_venvs(
        source_names=["sprout-app-a", "sprout-app-b"],
        target_name="sprout-shared",
        delete_sources=True,
        repoint_apps=True,
        repoint_callback=engine.relink_app_mvenv,
    )
    assert "app-a" in merged["repointed_apps"]
    updated_a = engine.registry.get("app-a")
    assert updated_a is not None
    assert updated_a.mvenv_name == "sprout-shared"


def _build_local_wheel(
    wheelhouse: Path, pkg_name: str = "offline_hello", version: str = "0.1.0"
) -> Path:
    """Create a minimal valid pure-Python .whl inside wheelhouse without network access."""
    import base64
    import hashlib

    wheelhouse.mkdir(parents=True, exist_ok=True)
    whl_path = wheelhouse / f"{pkg_name}-{version}-py3-none-any.whl"
    dist_info = f"{pkg_name}-{version}.dist-info"
    files = {
        f"{pkg_name}/__init__.py": b"HELLO_VALUE = 'OFFLINE_WHEEL_OK'\n",
        f"{dist_info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {pkg_name}\nVersion: {version}\n"
        ).encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: aurasprout-test\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
        f"{dist_info}/top_level.txt": f"{pkg_name}\n".encode("utf-8"),
    }
    records = []
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc, data in files.items():
            zf.writestr(arc, data)
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
            )
            records.append(f"{arc},sha256={digest},{len(data)}")
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\n".join(records) + "\n").encode("utf-8"))
    return whl_path


def test_offline_wheelhouse_installation_and_cli_smoke(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from aurasprout.cli import main as cli_main

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-wheel-app", base_python=sys.executable, sovereign=False)
    )

    wheelhouse = tmp_path / "wheelhouse"
    _build_local_wheel(wheelhouse)

    app_dir = tmp_path / "wheel_app"
    app_dir.mkdir(parents=True)
    (app_dir / "requirements.txt").write_text("offline_hello==0.1.0\n", encoding="utf-8")
    (app_dir / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "wheel-app",
                "name": "Offline Wheel App",
                "version": "1.0.0",
                "services": [{"masId": "wheel-svc", "mode": "LocalOnly", "runtime": "Python"}],
                "distribution": {"channels": ["stable"]},
            }
        ),
        encoding="utf-8",
    )

    apkg, _, _ = SproutPackager(app_dir).package(tmp_path / "dist", wheelhouse_dir=wheelhouse)
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    rec = engine.install_from_package(apkg, mvenv_name="sprout-wheel-app", sovereign=False)
    assert rec.app_id == "wheel-app"

    import subprocess

    probe = subprocess.run(
        [rec.python_path, "-c", "import offline_hello; print(offline_hello.HELLO_VALUE)"],
        capture_output=True,
        text=True,
        shell=False,
        timeout=30,
    )
    assert probe.returncode == 0
    assert "OFFLINE_WHEEL_OK" in probe.stdout

    # CLI smoke checks across catalog, volunteer, conflicts
    assert (
        cli_main(
            [
                "--cell-root",
                str(paths.cell_root),
                "--user-root",
                str(paths.user_root),
                "catalog",
                "list",
                "--installed",
                "--json",
            ]
        )
        == 0
    )
    assert "wheel-app" in capsys.readouterr().out

    assert (
        cli_main(
            [
                "--cell-root",
                str(paths.cell_root),
                "--user-root",
                str(paths.user_root),
                "volunteer",
                "status",
                "--json",
            ]
        )
        == 0
    )
    assert "wheel-svc" in capsys.readouterr().out

    assert (
        cli_main(
            [
                "--cell-root",
                str(paths.cell_root),
                "--user-root",
                str(paths.user_root),
                "conflicts",
                "list",
                "--json",
            ]
        )
        == 0
    )
    assert "conflicts" in capsys.readouterr().out


def test_desktop_hub_composes_auraseed_mvenv_panel(tmp_path: Path) -> None:
    try:
        import tkinter as tk
    except (ImportError, ModuleNotFoundError) as exc:
        pytest.skip(f"Tkinter unavailable in test environment: {exc}")
        return

    from aurasprout.ui.desktop import SproutDesktopHub

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-multi-gui", base_python=sys.executable, sovereign=False)
    )
    app_src = _make_sample_app(tmp_path / "multi_gui_src", app_id="multi-gui", version="1.0.0")
    manifest_data = json.loads((app_src / "app.manifest.json").read_text(encoding="utf-8"))
    manifest_data["guiEntryPoints"] = [
        {
            "name": "primary",
            "context": "Python",
            "entryCommand": "-m geo_demo.worker",
            "description": "Primary workbench",
        },
        {
            "name": "secondary",
            "context": "Python",
            "entryCommand": "-c \"import os; print('EP2_PORT', os.environ.get('AURASPROUT_PORT'))\"",
            "description": "Secondary diagnostic console",
        },
    ]
    (app_src / "app.manifest.json").write_text(
        json.dumps(manifest_data, indent=2), encoding="utf-8"
    )

    installer = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    installer.install_from_directory(app_src, sovereign=False)

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"No Tk display available: {exc}")
        return

    hub = None
    try:
        hub = SproutDesktopHub(
            root=root, paths=paths, mvenv_manager=mvenv_mgr, installer_engine=installer
        )
        assert hub.mvenv_panel is not None
        assert hub.mvenv_panel.repoint_callback == hub.installer.relink_app_mvenv
        assert len(hub.sources_registry.list_sources()) >= 1
        assert hub.catalog_tree is not None
        assert "multi-gui" in hub.apps_tree.get_children()
        ep_ids = list(hub.entry_points_tree.get_children())
        assert ep_ids == ["primary", "secondary"]
        hub.entry_points_tree.selection_set("secondary")
        hub.launch_port_var.set("9123")
        hub.launch_selected_entry_point()
        assert len(hub._launched_procs) == 1
        assert hub._launched_procs[0]["entryPoint"] == "secondary"
        assert hub._launched_procs[0]["proc"].wait(timeout=10) == 0
        hub._on_catalog_loaded(hub.catalog_manager.manifest, str(paths.catalog_dir))
        assert hub._loaded_catalog is not None
    finally:
        import gc

        if hub is not None:
            hub.close()
        else:
            root.destroy()
        del hub
        del root
        gc.collect()


def test_install_and_uninstall_registers_and_removes_skills(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-skill-app", base_python=sys.executable, sovereign=False)
    )

    app_src = _make_sample_app(tmp_path / "skill_app_src", app_id="skill-app", version="1.0.0")
    skill_dir = app_src / "skills" / "skill-app"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: skill-app\ndescription: Test skill\n---\n# Skill App\n", encoding="utf-8"
    )

    manifest_data = json.loads((app_src / "app.manifest.json").read_text(encoding="utf-8"))
    manifest_data["distribution"]["skills"] = ["skills/skill-app"]
    (app_src / "app.manifest.json").write_text(
        json.dumps(manifest_data, indent=2), encoding="utf-8"
    )

    skills_dest = tmp_path / "user_agents" / "skills"
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    rec = engine.install_from_directory(app_src, sovereign=False, skills_dir=skills_dest)

    registered_skill_md = skills_dest / "skill-app" / "SKILL.md"
    assert registered_skill_md.exists()
    assert str(skills_dest / "skill-app") in rec.registered_skills

    assert engine.uninstall_app("skill-app", remove_mvenv=True) is True
    assert not (skills_dest / "skill-app").exists()


def test_run_hook_passes_legacy_install_dir_cli_flags(tmp_path: Path) -> None:
    import sys
    from aurasprout.catalog.models import AppManifest

    hook_script = tmp_path / "post_install.py"
    marker = tmp_path / "hook_args.json"
    hook_script.write_text(
        "import argparse, json, os\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--install-dir', required=True)\n"
        "p.add_argument('--bundle-dir', default='')\n"
        "p.add_argument('--port', type=int, default=0)\n"
        "p.add_argument('--hook', default='')\n"
        "args, _ = p.parse_known_args()\n"
        f"Path({str(marker)!r}).write_text(json.dumps({{'install_dir': args.install_dir, 'bundle_dir': args.bundle_dir, 'port': args.port, 'hook': args.hook, 'env_install_dir': os.environ['AURASPROUT_INSTALL_DIR']}}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    install_dir = tmp_path / "install_dir"
    app_root = tmp_path / "app_root"
    install_dir.mkdir()
    app_root.mkdir()
    manifest = AppManifest(app_id="legacy-hook-app", name="Legacy Hook App", version="0.1.0")

    SproutInstallerEngine._run_hook(
        "postInstall",
        hook_script,
        Path(sys.executable),
        install_dir,
        app_root,
        manifest,
        8777,
    )
    data = json.loads(marker.read_text(encoding="utf-8"))
    assert data["install_dir"] == str(install_dir)
    assert data["bundle_dir"] == str(app_root)
    assert data["port"] == 8777
    assert data["hook"] == "postInstall"
    assert data["env_install_dir"] == str(install_dir)


def test_shared_mvenv_sidecar_profile_publish_resolve_and_install(
    tmp_path: Path, monkeypatch
) -> None:
    from aurasprout.catalog.models import MvenvProfileSpec

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    cat_dir = tmp_path / "catalog"
    cat_mgr = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)

    spec = MvenvProfileSpec(
        name="auracore-shared",
        description="Shared AuraCore Python environment",
        python_version=">=3.10",
        sovereign=False,
        constraints=["pydantic>=2.0,<3.0"],
        packages=[],
        compatible_apps=["app-one", "app-two"],
    )
    entry = cat_mgr.publish_mvenv_profile(spec)
    assert entry["specUri"] == "mvenvs/auracore-shared.yaml"
    assert (cat_dir / "mvenvs" / "auracore-shared.yaml").is_file()

    resolved = cat_mgr.resolve_mvenv_profile(str(cat_dir), "auracore-shared")
    assert resolved is not None
    assert resolved.name == "auracore-shared"
    assert resolved.constraints == ["pydantic>=2.0,<3.0"]

    # Tamper detection on SHA-256 mismatch
    (cat_dir / "mvenvs" / "auracore-shared.yaml").write_text('name: "tampered"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        cat_mgr.resolve_mvenv_profile(str(cat_dir), "auracore-shared")

    # Restore valid sidecar and verify two apps share the same MVenv
    cat_mgr.publish_mvenv_profile(spec)
    app1_src = _make_sample_app(tmp_path / "app1", app_id="app-one", version="1.0.0")
    app2_src = _make_sample_app(tmp_path / "app2", app_id="app-two", version="1.0.0")
    v1 = cat_mgr.publish_source_directory(app1_src, channel="stable")
    v2 = cat_mgr.publish_source_directory(app2_src, channel="stable")
    v1.custom["mvenv"] = "auracore-shared"
    v2.custom["mvenv"] = "auracore-shared"
    cat_mgr.save()

    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr, catalog_manager=cat_mgr)
    seen_pip_calls: list[list[str]] = []
    monkeypatch.setattr(
        engine,
        "_run_pip",
        lambda py_exe, args, cwd=None: seen_pip_calls.append(list(args)),
    )

    rec1 = engine.install_from_catalog(source=str(cat_dir), app_id="app-one")
    rec2 = engine.install_from_catalog(source=str(cat_dir), app_id="app-two")
    assert rec1.mvenv_name == "auracore-shared"
    assert rec2.mvenv_name == "auracore-shared"
    assert rec1.mvenv_path == rec2.mvenv_path
    assert any("--constraint" in call for call in seen_pip_calls)


def test_n_type_distribution_artifacts_and_exe_msi_builders(tmp_path: Path) -> None:
    import shutil
    import jsonschema
    from aurasprout.catalog.html_generator import generate_catalog_html
    from aurasprout.installer.bundle import (
        build_native_installer_exe,
        build_native_installer_msi,
        build_native_installer_zip,
    )

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    cat_dir = tmp_path / "catalog"
    cat_mgr = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)

    app_src = _make_sample_app(tmp_path / "app_src", app_id="aurasprout", version="0.2.3")
    cat_mgr.publish_source_directory(app_src, channel="stable")

    # Build real .zip (and .exe if iexpress is present on Windows)
    repo_root = Path(__file__).resolve().parents[1]
    auraseed_dir = repo_root.parent / "auraseed"
    if not auraseed_dir.is_dir():
        pytest.skip("sibling auraseed checkout not present on runner")
    zip_path = build_native_installer_zip(
        out_dir=cat_dir / "installers",
        aurasprout_dir=repo_root,
        auraseed_dir=auraseed_dir,
        version="0.2.3",
    )
    assert zip_path.is_file()
    da_zip = cat_mgr.publish_distribution_artifact(
        "aurasprout",
        zip_path,
        kind="zip",
        version="0.2.3",
        label="Native Installer (.zip)",
    )
    assert da_zip.kind == "zip"
    assert da_zip.sha256

    if shutil.which("iexpress"):
        exe_path = build_native_installer_exe(
            out_dir=cat_dir / "installers",
            aurasprout_dir=repo_root,
            auraseed_dir=auraseed_dir,
            version="0.2.3",
            zip_path=zip_path,
            optional=False,
        )
        assert exe_path is not None and exe_path.is_file()
        assert Path(str(exe_path) + ".sha256").is_file()
        cat_mgr.publish_distribution_artifact(
            "aurasprout",
            exe_path,
            kind="exe",
            version="0.2.3",
            platform_name="windows",
            label="Windows Installer (.exe)",
        )

    # Optional MSI skips cleanly when WiX is not installed
    msi_path = build_native_installer_msi(
        out_dir=cat_dir / "installers",
        aurasprout_dir=repo_root,
        auraseed_dir=auraseed_dir,
        version="0.2.3",
        zip_path=zip_path,
        optional=True,
    )
    if shutil.which("wix"):
        assert msi_path is not None and msi_path.is_file()
    else:
        assert msi_path is None

    # Validate catalog.json against auragrid-api catalog.schema.json when present
    schema_path = repo_root.parent / "auragrid-api" / "schemas" / "catalog.schema.json"
    if schema_path.is_file():
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        catalog_data = json.loads((cat_dir / "catalog.json").read_text(encoding="utf-8"))
        jsonschema.Draft7Validator(schema).validate(catalog_data)

    html_out = generate_catalog_html(cat_mgr.manifest)
    assert "Native Installer (.zip)" in html_out
    if shutil.which("iexpress"):
        assert "Windows Installer (.exe)" in html_out
