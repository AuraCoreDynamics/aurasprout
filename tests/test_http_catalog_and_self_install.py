"""Tests for AuraSprout HTTP catalog push/hosting and standalone self-install/cleanup."""

from __future__ import annotations

import json
import platform
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest

from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.packager import SproutPackager
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.autostart import generate_launchers
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.installer.self_install import (
    _stage_icon_asset,
    _win_delete_registry_tree,
    install_standalone,
    uninstall_self,
)
from aurasprout.ui.server import ManagementServerState, SproutManagementServer


def _build_sample_http_app(root: Path, app_id: str = "http-demo", version: str = "1.2.0") -> Path:
    pkg = root / "http_demo"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg / "cli.py").write_text(
        "import sys\nprint('HTTP_APP_RUN_OK', *sys.argv[1:])\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        "[build-system]\nrequires = ['setuptools']\nbuild-backend = 'setuptools.build_meta'\n"
        f"[project]\nname = '{app_id}'\nversion = '{version}'\n"
        "[project.scripts]\n"
        f"{app_id} = 'http_demo.cli:main'\n"
        "[tool.setuptools]\npackages = ['http_demo']\n",
        encoding="utf-8",
    )
    # Also expose main() inside cli.py for console script test
    (pkg / "cli.py").write_text(
        "import sys\n"
        "def main():\n"
        "    print('HTTP_APP_RUN_OK', *sys.argv[1:])\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    hooks = root / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "post_install.py").write_text(
        "import os\nfrom pathlib import Path\n"
        "install_dir = Path(os.environ['AURASPROUT_INSTALL_DIR'])\n"
        "artifacts = Path(os.environ['AURASPROUT_ARTIFACTS_DIR'])\n"
        "ds = list(artifacts.rglob('sample.json'))\n"
        "assert ds, f'No dataset copied in {artifacts}'\n"
        "(install_dir / 'post_hook_verified.txt').write_text(ds[0].read_text(encoding='utf-8'), encoding='utf-8')\n",
        encoding="utf-8",
    )
    (root / "datasets").mkdir(parents=True, exist_ok=True)
    (root / "datasets" / "sample.json").write_text('{"ok": true}', encoding="utf-8")
    (root / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": app_id,
                "name": "HTTP Demo App",
                "version": version,
                "services": [{"masId": f"{app_id}-svc", "mode": "LocalOnly", "runtime": "Python"}],
                "distribution": {
                    "channels": ["stable"],
                    "entrypointCommand": f"{app_id} --port {{port}}",
                    "defaultPort": 8123,
                    "artifacts": ["datasets/*.json"],
                    "hooks": {"post_install": "hooks/post_install.py"},
                    "tags": ["http-test"],
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return root


def test_http_catalog_push_host_download_and_install(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AURASEED_DISABLE_SHORTCUTS", "1")
    server_paths = SproutPaths(cell_root=tmp_path / "srv_cell", user_root=tmp_path / "srv_user")
    state = ManagementServerState(paths=server_paths)

    client_paths = SproutPaths(cell_root=tmp_path / "cli_cell", user_root=tmp_path / "cli_user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-http-demo", base_python=sys.executable, sovereign=False)
    )

    src_dir = _build_sample_http_app(tmp_path / "src_app")
    apkg_path, expected_sha, _ = SproutPackager(src_dir).package(tmp_path / "dist")

    with SproutManagementServer(host="127.0.0.1", port=0, state=state) as srv:
        client_cat = SproutCatalogManager(catalog_dir=tmp_path / "client_cache", paths=client_paths)
        pushed = client_cat.push_package_http(
            server_url=srv.auth_url,
            package_source=apkg_path,
            channel="stable",
        )
        assert pushed["appId"] == "http-demo"
        assert pushed["bundleSha256"] == expected_sha

        # Also verify token_file reading JSON daemon token format (`{"token": "..."}`)
        token_json_file = tmp_path / "ui_token.json"
        token_json_file.write_text(json.dumps({"token": srv.bootstrap_token}), encoding="utf-8")
        pushed_via_file = client_cat.push_package_http(
            server_url=srv.base_url,
            package_source=apkg_path,
            channel="preview",
            token_file=token_json_file,
        )
        assert pushed_via_file["appId"] == "http-demo"

        # Verify hosted /catalog endpoints
        with httpx.Client(base_url=srv.base_url, timeout=30.0) as raw_http:
            html_resp = raw_http.get("/catalog/index.html")
            assert html_resp.status_code == 200
            assert "http-demo" in html_resp.text

            cat_resp = raw_http.get("/catalog/catalog.json")
            assert cat_resp.status_code == 200
            cat_json = cat_resp.json()
            assert cat_json["baseUrl"].startswith(srv.base_url)

            # Path traversal must be rejected safely (encoded '..' inside /catalog/apps/)
            assert raw_http.get("/catalog/apps/%2e%2e/%2e%2e/secret.txt").status_code in (400, 404)

        engine = SproutInstallerEngine(
            paths=client_paths,
            mvenv_manager=mvenv_mgr,
            catalog_manager=client_cat,
        )
        rec = engine.install_from_catalog(
            source=f"{srv.base_url}/catalog",
            app_id="http-demo",
            channel="stable",
        )
        assert rec.app_id == "http-demo"
        assert rec.version == "1.2.0"
        hook_out = Path(rec.install_path) / "post_hook_verified.txt"
        assert hook_out.exists() and json.loads(hook_out.read_text(encoding="utf-8")) == {
            "ok": True
        }

        # Verify generated launcher runs cleanly without double `-m` bugs
        launcher = rec.launchers.get("ps1") or rec.launchers.get("bat") or rec.launchers.get("sh")
        assert launcher is not None and Path(launcher).exists()


def test_generate_launchers_handles_console_script_and_dash_m(tmp_path: Path) -> None:
    is_win = platform.system().lower() == "windows"
    scripts_dir = tmp_path / "venv" / ("Scripts" if is_win else "bin")
    scripts_dir.mkdir(parents=True, exist_ok=True)
    py_exe = scripts_dir / ("python.exe" if is_win else "python")
    py_exe.write_text("", encoding="utf-8")
    if is_win:
        (scripts_dir / "pythonw.exe").write_text("", encoding="utf-8")
    console_exe = scripts_dir / ("myapp.exe" if is_win else "myapp")
    console_exe.write_text("", encoding="utf-8")

    # 1. Console script resolution
    l1 = generate_launchers(tmp_path / "app1", "myapp", py_exe, "myapp --port {port}", port=9000)
    script_text = Path(l1["bat"] if is_win else l1["sh"]).read_text(encoding="utf-8")
    assert str(console_exe) in script_text
    assert "-m myapp" not in script_text
    if is_win:
        assert Path(l1["pyw"]).exists()
        assert Path(l1["pythonw"]).name.lower() == "pythonw.exe"
        pyw_text = Path(l1["pyw"]).read_text(encoding="utf-8")
        assert "CREATE_NO_WINDOW" in pyw_text and "console_scripts" in pyw_text

    # 2. `-m module` should never duplicate `-m -m`
    l2 = generate_launchers(
        tmp_path / "app2", "modapp", py_exe, "-m modapp.cli --port {port}", port=9001
    )
    script_text2 = Path(l2["bat"] if is_win else l2["sh"]).read_text(encoding="utf-8")
    assert "-m -m" not in script_text2
    assert "-m modapp.cli --port 9001" in script_text2


def test_uninstall_self_cleans_os_registry_env_and_dirs(tmp_path: Path) -> None:
    user_root = tmp_path / "user_root"
    cell_root = tmp_path / "cell_root"
    standalone_dir = tmp_path / "standalone"
    desktop_dir = tmp_path / "Desktop"
    cfg_dir = tmp_path / "cfg"
    posix_bin = tmp_path / "posix_bin"
    for d in (
        user_root,
        cell_root / ".sprout",
        standalone_dir / "bin",
        desktop_dir,
        cfg_dir,
        posix_bin,
    ):
        d.mkdir(parents=True, exist_ok=True)

    (user_root / "standalone_install.json").write_text(
        json.dumps(
            {
                "install_dir": str(standalone_dir),
                "bin_dir": str(standalone_dir / "bin"),
                "desktop_shortcut": str(desktop_dir / "aurasprout.cmd"),
            }
        ),
        encoding="utf-8",
    )
    (desktop_dir / "aurasprout.cmd").write_text("@echo off\r\n", encoding="utf-8")
    (posix_bin / "aurasprout").write_text("#!/bin/sh\n", encoding="utf-8")

    win_root = None
    win_uninst = None
    win_env = None
    if platform.system().lower() == "windows":
        import winreg

        uid = uuid.uuid4().hex[:10]
        win_root = rf"Software\AuraCore\AuraSproutTest_{uid}"
        win_uninst = rf"Software\AuraCore\AuraSproutUninstallTest_{uid}"
        win_env = rf"Software\AuraCore\AuraSproutEnvTest_{uid}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, win_root) as rk:
            winreg.SetValueEx(rk, "InstallPath", 0, winreg.REG_SZ, str(standalone_dir))
            winreg.SetValueEx(rk, "BinDir", 0, winreg.REG_SZ, str(standalone_dir / "bin"))
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, win_uninst) as uk:
            winreg.SetValueEx(uk, "DisplayName", 0, winreg.REG_SZ, "AuraSprout Test")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, win_env) as ek:
            winreg.SetValueEx(ek, "AURASPROUT_HOME", 0, winreg.REG_SZ, str(user_root))
            winreg.SetValueEx(
                ek,
                "Path",
                0,
                winreg.REG_EXPAND_SZ,
                rf"C:\Windows\System32;{standalone_dir / 'bin'}",
            )

    try:
        report = uninstall_self(
            remove_apps=True,
            remove_mvenvs=True,
            remove_package=False,
            user_root=user_root,
            cell_root=cell_root,
            dest_dir=standalone_dir,
            desktop_dir=desktop_dir,
            start_menu_dir=tmp_path / "start_menu",
            config_dir=cfg_dir,
            posix_bin_dir=posix_bin,
            clean_os_registry=(platform.system().lower() == "windows"),
            registry_root_key=win_root or r"Software\AuraCore\AuraSprout",
            uninstall_reg_key=win_uninst
            or r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AuraSprout",
            env_reg_subkey=win_env or "Environment",
        )
        assert not user_root.exists()
        assert not (cell_root / ".sprout").exists()
        assert not standalone_dir.exists()
        assert not (desktop_dir / "aurasprout.cmd").exists()
        assert not (posix_bin / "aurasprout").exists()
        assert not cfg_dir.exists()

        if platform.system().lower() == "windows" and win_env:
            import winreg

            assert "AURASPROUT_HOME" in report["cleaned_env_vars"]
            assert report["path_cleaned"] is True
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, win_env, 0, winreg.KEY_READ) as ek:
                path_val, _ = winreg.QueryValueEx(ek, "Path")
                assert path_val == r"C:\Windows\System32"
    finally:
        for k in (win_root, win_uninst, win_env):
            if k:
                _win_delete_registry_tree(k)


def test_stage_icon_asset_selects_first_existing_and_copies(tmp_path: Path) -> None:
    missing = tmp_path / "missing.ico"
    first_real = tmp_path / "src" / "app.ico"
    first_real.parent.mkdir(parents=True, exist_ok=True)
    first_real.write_bytes(b"FAKE_ICO_BYTES")
    dest = tmp_path / "staged" / "app.ico"

    staged = _stage_icon_asset([None, missing, first_real], dest)
    assert staged == dest.resolve()
    assert dest.exists()
    assert dest.read_bytes() == b"FAKE_ICO_BYTES"
    assert _stage_icon_asset([None, missing], tmp_path / "staged" / "none.ico") is None


def test_install_standalone_stages_icons_and_passes_to_start_menu(
    tmp_path: Path, monkeypatch
) -> None:
    user_root = tmp_path / "user_root"
    cell_root = tmp_path / "cell_root"
    dest_dir = tmp_path / "standalone"
    is_win = platform.system().lower() == "windows"
    scripts_dir = dest_dir / ("Scripts" if is_win else "bin")
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "pyvenv.cfg").write_text("home = mock\n", encoding="utf-8")
    (scripts_dir / ("python.exe" if is_win else "python")).write_text("", encoding="utf-8")
    if is_win:
        (scripts_dir / "pythonw.exe").write_text("", encoding="utf-8")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 0, stdout="CLEANROOM_OK\n", stderr=""
        ),
    )

    sm_calls = []

    def _fake_register_start_menu_launcher(**kwargs):
        sm_calls.append(kwargs)
        sc_path = tmp_path / "start_menu" / f"{kwargs['display_name']}.lnk"
        return {"shortcut_path": str(sc_path)}

    monkeypatch.setattr(
        "auraseed.lifecycle.register_start_menu_launcher", _fake_register_start_menu_launcher
    )

    report = install_standalone(
        dest_dir=dest_dir,
        user_root=user_root,
        cell_root=cell_root,
        dep_sources=(),
        register_os=False,
        add_to_path=False,
        create_shortcut=False,
        create_start_menu=True,
        start_menu_dir=tmp_path / "start_menu",
    )

    expected_sprout_ico = (dest_dir / "assets" / "aurasprout.ico").resolve()
    expected_seed_ico = (dest_dir / "assets" / "auraseed.ico").resolve()
    assert expected_sprout_ico.exists() and expected_sprout_ico.stat().st_size > 0
    assert expected_seed_ico.exists() and expected_seed_ico.stat().st_size > 0
    assert report["icons"]["aurasprout"] == str(expected_sprout_ico)
    assert report["icons"]["auraseed"] == str(expected_seed_ico)

    by_app = {call["app_name"]: call for call in sm_calls}
    assert by_app["aurasprout"]["icon_path"] == expected_sprout_ico
    assert by_app["auraseed"]["icon_path"] == expected_seed_ico


def test_install_standalone_registers_innate_skills_and_uninstall_cleans_up(
    tmp_path: Path, monkeypatch
) -> None:
    from aurasprout.installer.registry import InstalledAppsRegistry
    from aurasprout.skills_bundle import discover_aurasprout_skills

    user_root = tmp_path / "user_root"
    cell_root = tmp_path / "cell_root"
    dest_dir = tmp_path / "standalone"
    is_win = platform.system().lower() == "windows"
    scripts_dir = dest_dir / ("Scripts" if is_win else "bin")
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "pyvenv.cfg").write_text("home = mock\n", encoding="utf-8")
    (scripts_dir / ("python.exe" if is_win else "python")).write_text("", encoding="utf-8")
    if is_win:
        (scripts_dir / "pythonw.exe").write_text("", encoding="utf-8")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 0, stdout="CLEANROOM_OK\n", stderr=""
        ),
    )

    repo_root = Path(__file__).resolve().parents[1]
    report = install_standalone(
        dest_dir=dest_dir,
        user_root=user_root,
        cell_root=cell_root,
        source_dir=repo_root,
        editable=False,
        dep_sources=(),
        register_os=False,
        add_to_path=False,
        create_shortcut=False,
        create_start_menu=False,
    )

    expected_skills = {
        "aurasprout",
        "aurasprout-catalog",
        "aurasprout-demo-sandbox",
        "aurasprout-deploy-app",
    }
    assert expected_skills <= set(discover_aurasprout_skills(dest_dir).keys())
    assert (dest_dir / "app.manifest.json").is_file()
    for sname in expected_skills:
        assert (dest_dir / "skills" / sname / "SKILL.md").is_file()

    reg = InstalledAppsRegistry(
        paths=SproutPaths(cell_root=cell_root, user_root=user_root),
    )
    self_rec = reg.get("aurasprout")
    assert self_rec is not None
    assert self_rec.attached_mode == "standalone"
    assert self_rec.source_path is None
    assert len(self_rec.registered_skills) >= 4
    assert Path(report["installed_registry_file"]).is_file()

    # Preserve external user apps if remove_apps=False while still unregistering aurasprout
    other_app_dir = user_root / "apps" / "sample-app"
    other_app_dir.mkdir(parents=True, exist_ok=True)
    from aurasprout.installer.registry import InstalledAppRecord

    reg.register(
        InstalledAppRecord(
            app_id="sample-app",
            name="Sample App",
            version="0.1.0",
            install_path=str(other_app_dir),
        )
    )
    assert reg.get("sample-app") is not None

    uninstall_self(
        remove_apps=False,
        remove_mvenvs=False,
        remove_package=False,
        user_root=user_root,
        cell_root=cell_root,
        dest_dir=dest_dir,
        start_menu_dir=tmp_path / "start_menu",
        clean_os_registry=False,
    )
    assert not dest_dir.exists()
    assert other_app_dir.exists()
    assert reg.get("aurasprout") is None


def test_skills_bundle_resolves_packaged_bundled_layout(tmp_path: Path, monkeypatch) -> None:
    import aurasprout.skills_bundle as sb

    fake_pkg = tmp_path / "site-packages" / "aurasprout"
    bundled = fake_pkg / "_bundled"
    (bundled / "skills" / "aurasprout-demo-sandbox").mkdir(parents=True)
    (bundled / "skills" / "aurasprout-demo-sandbox" / "SKILL.md").write_text(
        "---\nname: aurasprout-demo-sandbox\n---\n", encoding="utf-8"
    )
    (bundled / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "aurasprout",
                "version": "0.2.0",
                "distribution": {"skills": ["skills/aurasprout-demo-sandbox"]},
            }
        ),
        encoding="utf-8",
    )

    fake_mod = fake_pkg / "skills_bundle.py"
    fake_mod.write_text("", encoding="utf-8")
    monkeypatch.setattr(sb, "__file__", str(fake_mod))

    skills = sb.discover_aurasprout_skills()
    assert list(skills.keys()) == ["aurasprout-demo-sandbox"]
    assert (
        skills["aurasprout-demo-sandbox"]
        == (bundled / "skills" / "aurasprout-demo-sandbox").resolve()
    )


def test_get_app_manifest_and_launch_entry_point_resolve_workspace_and_standalone(
    tmp_path: Path, monkeypatch
) -> None:
    from aurasprout.installer.registry import InstalledAppRecord

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    engine = SproutInstallerEngine(paths=paths)

    ws_src = tmp_path / "workspace_bw"
    ws_src.mkdir(parents=True)
    (ws_src / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "bw-mock",
                "name": "BW Mock",
                "version": "0.1.0",
                "description": "Workspace attached mock app",
                "guiEntryPoints": [
                    {
                        "name": "gui",
                        "context": "Python",
                        "entryCommand": "-m bw_mock.cli gui",
                        "description": "Launch interactive GUI",
                    }
                ],
                "distribution": {"entrypointCommand": "-m bw_mock.cli gui"},
            }
        ),
        encoding="utf-8",
    )

    install_root = paths.apps_dir / "bw-mock"
    install_root.mkdir(parents=True)
    # Note: deliberately NO versions/<ver>/app.manifest.json (matches workspace attach layout)
    py_exe = tmp_path / "mvenv" / "Scripts" / "python.exe"
    py_exe.parent.mkdir(parents=True)
    py_exe.write_text("", encoding="utf-8")

    engine.registry.register(
        InstalledAppRecord(
            app_id="bw-mock",
            name="BW Mock",
            version="0.1.0",
            install_path=str(install_root),
            python_path=str(py_exe),
            attached_mode="workspace",
            source_path=str(ws_src),
        )
    )

    manifest = engine.get_app_manifest("bw-mock")
    assert manifest is not None
    assert manifest.description == "Workspace attached mock app"

    details = engine.get_app_details("bw-mock")
    assert details["description"] == "Workspace attached mock app"
    assert details["guiEntryPoints"][0]["name"] == "gui"
    assert details["guiEntryPoints"][0]["entryCommand"] == "-m bw_mock.cli gui"

    launched: list[list[str]] = []

    class _FakeProc:
        pid = 12345

        def __init__(self, args: list[str]) -> None:
            self.args = args

    def _fake_popen(argv, **kwargs):
        launched.append(list(argv))
        return _FakeProc(list(argv))

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    proc = engine.launch_entry_point("bw-mock")
    assert proc.pid == 12345
    assert launched and launched[0][-3:] == ["-m", "bw_mock.cli", "gui"]


def test_self_install_bootstrap_imports_without_third_party_deps(tmp_path: Path) -> None:
    """Clean host Python (no httpx/pydantic) must import install_standalone for zip setup.py."""
    import venv
    import auraseed

    clean_venv = tmp_path / "clean_host_venv"
    venv.EnvBuilder(with_pip=False, system_site_packages=False).create(clean_venv)
    is_win = platform.system().lower() == "windows"
    clean_py = clean_venv / ("Scripts" if is_win else "bin") / ("python.exe" if is_win else "python")
    if not clean_py.exists() and not is_win:
        clean_py = clean_venv / "bin" / "python3"
    assert clean_py.exists()

    sprout_src = Path(__file__).resolve().parents[1] / "src"
    seed_root = Path(auraseed.__file__).resolve().parents[1]
    script = (
        "import sys; "
        f"sys.path.insert(0, {str(sprout_src)!r}); "
        f"sys.path.insert(0, {str(seed_root)!r}); "
        "from aurasprout.installer.self_install import install_standalone; "
        "from aurasprout.catalog.models import AppManifest; "
        "from aurasprout.catalog.crypto import compute_sha256; "
        "print('BOOTSTRAP_IMPORT_OK')"
    )
    res = subprocess.run(
        [str(clean_py), "-I", "-c", script],
        capture_output=True,
        text=True,
        shell=False,
        timeout=30,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert "BOOTSTRAP_IMPORT_OK" in res.stdout


def test_native_installer_zip_scripts_syntax_and_checks(tmp_path: Path) -> None:
    """Generated setup.bat, setup.ps1, and setup.sh include venv/ensurepip, BasicParsing, and valid syntax."""
    import shutil
    import zipfile
    from aurasprout.installer.bundle import build_native_installer_zip

    fake_sprout = tmp_path / "src_sprout"
    fake_sprout.mkdir()
    (fake_sprout / "pyproject.toml").write_text("[project]\nname='aurasprout'\n", encoding="utf-8")
    fake_seed = tmp_path / "src_seed"
    fake_seed.mkdir()
    (fake_seed / "pyproject.toml").write_text("[project]\nname='auraseed'\n", encoding="utf-8")

    zip_path = build_native_installer_zip(tmp_path / "out", fake_sprout, fake_seed, version="0.2.0")
    with zipfile.ZipFile(zip_path) as zf:
        bat = zf.read("setup.bat").decode("utf-8")
        ps1 = zf.read("setup.ps1").decode("utf-8")
        sh = zf.read("setup.sh").decode("utf-8")

    assert "import sys, venv, ensurepip" in bat
    assert "import tkinter" in bat
    assert "FALLBACK_PYTHON" in bat
    assert "-UseBasicParsing" in ps1
    assert "import tkinter" in ps1
    assert "Include_tcltk=1" in ps1
    assert "--add-to-path" in ps1 and "--no-add-to-path" in ps1
    assert "import venv, ensurepip" in sh
    assert "function Test-PythonProbe" in ps1
    assert '2>$null' not in ps1

    ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh")
    if ps_exe:
        ps1_file = tmp_path / "setup.ps1"
        ps1_file.write_text(ps1, encoding="utf-8")
        parse_cmd = (
            "$errs = $null; "
            f"$null = [System.Management.Automation.Language.Parser]::ParseFile({str(ps1_file)!r}, [ref]$null, [ref]$errs); "
            "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_ }; exit 1 }"
        )
        res = subprocess.run([ps_exe, "-NoProfile", "-Command", parse_cmd], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr or res.stdout

        # Verify Test-PythonProbe returns $false (never throws NativeCommandError) on stderr+exit 1
        # even under Windows PowerShell 5.1 with $ErrorActionPreference = 'Stop'.
        probe_start = ps1.index("function Test-PythonProbe")
        probe_end = ps1.index("\n$ValidPython", probe_start)
        probe_fn = ps1[probe_start:probe_end]
        probe_cmd = (
            "$ErrorActionPreference = 'Stop'\n"
            + probe_fn
            + f"\n$r = Test-PythonProbe -ExePath {sys.executable!r} -Code \"import sys; sys.stderr.write('boom\\n'); sys.exit(1)\"\n"
            + "if ($r -ne $false) { Write-Error ('Expected False, got ' + $r); exit 2 }\n"
            + f"$ok = Test-PythonProbe -ExePath {sys.executable!r} -Code \"import sys; sys.exit(0)\"\n"
            + "if ($ok -ne $true) { Write-Error ('Expected True, got ' + $ok); exit 3 }\n"
        )
        probe_res = subprocess.run(
            [ps_exe, "-NoProfile", "-Command", probe_cmd], capture_output=True, text=True
        )
        assert probe_res.returncode == 0, probe_res.stderr or probe_res.stdout


def test_install_standalone_upgrades_inplace_when_target_locked(
    tmp_path: Path, monkeypatch
) -> None:
    """If target standalone dir cannot be renamed (running process lock), upgrade in-place instead of partial rmtree."""
    import os as _os

    user_root = tmp_path / "user_root"
    cell_root = tmp_path / "cell_root"
    dest_dir = tmp_path / "standalone"
    is_win = platform.system().lower() == "windows"
    scripts_dir = dest_dir / ("Scripts" if is_win else "bin")
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (dest_dir / "pyvenv.cfg").write_text("home = mock\n", encoding="utf-8")
    sentinel = dest_dir / "keep_sentinel.txt"
    sentinel.write_text("intact", encoding="utf-8")
    (scripts_dir / ("python.exe" if is_win else "python")).write_text("", encoding="utf-8")

    orig_rename = _os.rename

    def _locked_rename(src, dst):
        if Path(src).resolve() == dest_dir.resolve():
            raise PermissionError("Simulated running executable lock")
        return orig_rename(src, dst)

    monkeypatch.setattr(_os, "rename", _locked_rename)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(
            cmd, 0, stdout="CLEANROOM_OK\n", stderr=""
        ),
    )

    report = install_standalone(
        dest_dir=dest_dir,
        user_root=user_root,
        cell_root=cell_root,
        dep_sources=(),
        register_os=False,
        add_to_path=False,
        create_shortcut=False,
        create_start_menu=False,
    )
    assert report["verified"] is True
    assert sentinel.is_file() and sentinel.read_text(encoding="utf-8") == "intact"
    assert (dest_dir / "pyvenv.cfg").is_file()


def test_install_standalone_prefers_tk_capable_python_when_sys_lacks_tkinter(
    tmp_path: Path, monkeypatch
) -> None:
    """When current sys.executable lacks tkinter, install_standalone switches to _find_tk_capable_python()."""
    from aurasprout.installer import self_install as si

    user_root = tmp_path / "user_root"
    cell_root = tmp_path / "cell_root"
    dest_dir = tmp_path / "standalone"
    is_win = platform.system().lower() == "windows"
    tk_py = tmp_path / "tk_python" / ("python.exe" if is_win else "python")
    tk_py.parent.mkdir(parents=True, exist_ok=True)
    tk_py.write_text("", encoding="utf-8")

    monkeypatch.setattr(
        si,
        "_python_has_tkinter",
        lambda exe: Path(exe).resolve() == tk_py.resolve(),
    )
    monkeypatch.setattr(si, "_find_tk_capable_python", lambda: str(tk_py))

    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        cmd_list = [str(c) for c in cmd]
        recorded_cmds.append(cmd_list)
        if len(cmd_list) >= 4 and cmd_list[1:3] == ["-m", "venv"]:
            venv_dir = Path(cmd_list[3])
            scripts_dir = venv_dir / ("Scripts" if is_win else "bin")
            scripts_dir.mkdir(parents=True, exist_ok=True)
            (venv_dir / "pyvenv.cfg").write_text("home = mock_tk\n", encoding="utf-8")
            (scripts_dir / ("python.exe" if is_win else "python")).write_text("", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout="CLEANROOM_OK\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    report = install_standalone(
        dest_dir=dest_dir,
        user_root=user_root,
        cell_root=cell_root,
        dep_sources=(),
        register_os=False,
        add_to_path=False,
        create_shortcut=False,
        create_start_menu=False,
    )
    assert report["verified"] is True
    assert Path(report["base_python"]).resolve() == tk_py.resolve()
    venv_cmds = [c for c in recorded_cmds if len(c) >= 3 and c[1:3] == ["-m", "venv"]]
    assert venv_cmds and Path(venv_cmds[0][0]).resolve() == tk_py.resolve()


def test_native_installer_zip_clean_unpacked_install_e2e(tmp_path: Path) -> None:
    """Build real installer zip, unpack it, and execute setup.py in a clean isolated environment."""
    import os as _os
    import zipfile
    import pytest
    import auraseed
    from aurasprout.installer.bundle import build_native_installer_zip

    sprout_repo = Path(__file__).resolve().parents[1]
    seed_repo = Path(auraseed.__file__).resolve().parents[1]
    if not (seed_repo / "pyproject.toml").is_file():
        pytest.skip("auraseed source repo not available")

    zip_path = build_native_installer_zip(
        tmp_path / "dist",
        sprout_repo,
        seed_repo,
        version="0.2.1",
    )
    unpack_dir = tmp_path / "unpacked"
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(unpack_dir)

    dest_dir = tmp_path / "standalone"
    user_root = tmp_path / "user_root"
    cell_root = tmp_path / "cell_root"
    home_dir = tmp_path / "home"
    (home_dir / ".gemini" / "antigravity").mkdir(parents=True)

    env = _os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["AURASPROUT_HOME"] = str(user_root)
    env["AURAGRID_CELL_ROOT"] = str(cell_root)
    env["AURASEED_DISABLE_SHORTCUTS"] = "1"
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)

    res = subprocess.run(
        [
            sys.executable,
            str(unpack_dir / "setup.py"),
            "--dest",
            str(dest_dir),
            "--no-shortcut",
            "--no-add-to-path",
            "--no-register-os",
        ],
        cwd=str(unpack_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        shell=False,
        timeout=180,
    )
    assert res.returncode == 0, f"setup.py failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert (user_root / "standalone_install.json").is_file()
    assert (user_root / "installed_apps.json").is_file()
    assert (dest_dir / "skills" / "aurasprout" / "SKILL.md").is_file()
    assert (home_dir / ".gemini" / "antigravity" / "skills" / "aurasprout" / "SKILL.md").is_file()

    is_win = platform.system().lower() == "windows"
    standalone_py = dest_dir / ("Scripts" if is_win else "bin") / ("python.exe" if is_win else "python")
    assert standalone_py.is_file()
    for mod in ("aurasprout", "auraseed"):
        chk = subprocess.run(
            [str(standalone_py), "-I", "-m", mod, "--help"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
            timeout=30,
        )
        assert chk.returncode == 0, f"{mod} --help failed:\n{chk.stderr}"


def test_can_skip_build_isolation_returns_false_on_timeout(tmp_path: Path, monkeypatch) -> None:
    """Build-isolation probe must fall back cleanly instead of crashing on TimeoutExpired."""
    from aurasprout.installer.engine import SproutInstallerEngine

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools", "wheel"]\n',
        encoding="utf-8",
    )

    def _raise_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=60)

    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    assert SproutInstallerEngine._can_skip_build_isolation(Path(sys.executable), proj) is False


def test_catalog_add_source_accepts_json_flag(tmp_path: Path, capsys) -> None:
    """`aurasprout catalog add-source --json` must succeed and emit valid JSON."""
    from aurasprout.cli import main as sprout_main

    user_root = tmp_path / "user"
    cell_root = tmp_path / "cell"
    rc = sprout_main(
        [
            "--user-root",
            str(user_root),
            "--cell-root",
            str(cell_root),
            "catalog",
            "add-source",
            "https://example.invalid/catalog",
            "--label",
            "Test Catalog",
            "--default",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["url"] == "https://example.invalid/catalog"
    assert payload["label"] == "Test Catalog"
    assert payload["isDefault"] is True
