"""End-to-end tests exercising host Git demo catalogs, standalone deployment, self-update, and Sandbox bootstrap execution."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, Optional

import pytest

from aurasprout.contracts.paths import SproutPaths
from aurasprout.demo.sandbox import DemoCatalogHost, SandboxLaunchSpec, SandboxSpawner
from aurasprout.installer.self_install import install_standalone

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_mock_app(root: Path, app_id: str = "mock-hello", version: str = "1.0.0") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    pkg = root / app_id.replace("-", "_")
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg / "app.py").write_text(
        f'print("MOCK_HELLO_OK:{version}")\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=61.0"]\nbuild-backend = "setuptools.build_meta"\n\n'
        f'[project]\nname = "{app_id}"\nversion = "{version}"\ndependencies = []\n\n'
        f'[tool.setuptools.packages.find]\ninclude = ["{app_id.replace("-", "_")}*"]\n',
        encoding="utf-8",
    )
    manifest = {
        "schemaVersion": "1.0",
        "appId": app_id,
        "name": f"Mock Hello ({app_id})",
        "version": version,
        "description": "Mock app for AuraSprout demo sandbox E2E verification",
        "distribution": {
            "pythonPackage": ".",
            "createLaunchers": False,
            "createDesktopShortcut": False,
        },
        "guiEntryPoints": [
            {
                "name": "main",
                "context": "Python",
                "entryCommand": "-m mock_hello.app",
                "description": "Print mock version marker",
            }
        ],
    }
    (root / "app.manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return root


def _stage_aurasprout_copy(dst: Path, version: str) -> Path:
    """Create a clean copy of this `aurasprout` repo patched to *version* and headless manifest flags."""
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    ignore = shutil.ignore_patterns(
        ".git",
        ".github",
        ".venv",
        "venv",
        "__pycache__",
        "*.pyc",
        "*.egg-info",
        "dist",
        "build",
        ".pytest_cache",
        "demo_sandbox",
    )
    shutil.copytree(_REPO_ROOT, dst, ignore=ignore)

    # Patch pyproject.toml version
    pyproj = dst / "pyproject.toml"
    pyproj_txt = pyproj.read_text(encoding="utf-8")
    pyproj_txt = re.sub(
        r'^version\s*=\s*"[^"]+"',
        f'version = "{version}"',
        pyproj_txt,
        count=1,
        flags=re.MULTILINE,
    )
    pyproj.write_text(pyproj_txt, encoding="utf-8")

    # Patch __init__.__version__
    init_file = dst / "src" / "aurasprout" / "__init__.py"
    init_txt = init_file.read_text(encoding="utf-8")
    init_txt = re.sub(
        r'^__version__\s*=\s*"[^"]+"',
        f'__version__ = "{version}"',
        init_txt,
        count=1,
        flags=re.MULTILINE,
    )
    init_file.write_text(init_txt, encoding="utf-8")

    # Patch app.manifest.json version + disable OS shortcuts/launchers during headless E2E
    manifest_file = dst / "app.manifest.json"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    manifest["version"] = version
    dist = manifest.setdefault("distribution", {})
    dist["createLaunchers"] = False
    dist["createDesktopShortcut"] = False
    manifest_file.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return dst


def _run_cli(
    py_exe: Path,
    args: list[str],
    env: Dict[str, str],
    timeout: int = 240,
    cwd: Optional[Path] = None,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(py_exe), *args],
        cwd=str(cwd) if cwd else env.get("AURASPROUT_HOME"),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        shell=False,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"Command failed ({proc.returncode}): {py_exe} {' '.join(args)}\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def test_e2e_deploy_aurasprout_verify_setup_self_update_and_install_mock_app(
    tmp_path: Path,
) -> None:
    """E2E: host Git catalog -> deploy standalone aurasprout+auraseed -> verify setup -> self-update aurasprout & install/upgrade mock app."""
    # 1. Host prepares Git Demo Catalog with aurasprout@0.2.0 and mock-hello@1.0.0
    host_paths = SproutPaths(cell_root=tmp_path / "host_cell", user_root=tmp_path / "host_user")
    host = DemoCatalogHost(demo_root=tmp_path / "demo_root", paths=host_paths)
    host.init_catalog(catalog_name="E2E Self-Update Demo Catalog", branch="main")

    sprout_v1 = _stage_aurasprout_copy(tmp_path / "src_sprout_020", "0.2.0")
    mock_v1 = _make_mock_app(tmp_path / "src_mock_100", app_id="mock-hello", version="1.0.0")
    host.register_app(sprout_v1)
    host.register_app(mock_v1)
    pub1 = host.build_and_publish_all(push=True, commit_message="publish v1 bundles")
    assert pub1["publishedCount"] == 2
    assert pub1["pushed"]["action"] == "push"

    # 2. Deploy standalone AuraSprout + AuraSeed into cleanroom sandbox directories
    sbx_user = tmp_path / "sbx_user"
    sbx_cell = tmp_path / "sbx_cell"
    sbx_mvenvs = tmp_path / "sbx_mvenvs"
    standalone_dir = tmp_path / "sbx_standalone"
    sibling_seed = _REPO_ROOT.parent / "auraseed"
    dep_sources = (sibling_seed,) if (sibling_seed / "pyproject.toml").is_file() else ()

    install_report = install_standalone(
        dest_dir=standalone_dir,
        user_root=sbx_user,
        cell_root=sbx_cell,
        base_python=sys.executable,
        source_dir=sprout_v1,
        dep_sources=dep_sources,
        editable=False,
        register_os=False,
        add_to_path=False,
        create_shortcut=False,
        create_start_menu=False,
    )
    standalone_py = Path(install_report["python_path"])
    assert standalone_py.is_file()

    sbx_env = os.environ.copy()
    sbx_env.pop("PYTHONPATH", None)
    sbx_env.pop("PYTHONHOME", None)
    sbx_env["AURASPROUT_HOME"] = str(sbx_user)
    sbx_env["AURASPROUT_CELL_ROOT"] = str(sbx_cell)
    sbx_env["AURASEED_MVENV_ROOT"] = str(sbx_mvenvs)
    sbx_env["AURASEED_DISABLE_SHORTCUTS"] = "1"
    # Base mvenvs created by standalone `aurasprout install` should inherit standalone Python's installed deps
    sbx_env["AURASPROUT_BASE_PYTHON"] = str(standalone_py)

    # 3. Verify auraseed + aurasprout standalone setup works cleanly
    seed_chk = _run_cli(standalone_py, ["-m", "auraseed", "mvenv", "list", "--json"], sbx_env)
    assert json.loads(seed_chk.stdout) == []

    ver_chk = _run_cli(
        standalone_py,
        [
            "-c",
            "import auraseed, aurasprout; print(auraseed.__file__); print(aurasprout.__version__)",
        ],
        sbx_env,
    )
    assert "0.2.0" in ver_chk.stdout

    # 4. Sandbox client attaches & pulls the host's bare Git catalog, then installs aurasprout@0.2.0 + mock-hello@1.0.0
    remote_git = str(host.remote_repo_dir)
    _run_cli(
        standalone_py,
        [
            "-m",
            "aurasprout",
            "catalog",
            "add-source",
            remote_git,
            "--label",
            "Demo Remote",
            "--branch",
            "main",
            "--default",
        ],
        sbx_env,
    )
    pull_v1 = _run_cli(
        standalone_py,
        ["-m", "aurasprout", "catalog", "pull", remote_git, "--branch", "main", "--json"],
        sbx_env,
    )
    assert pull_v1.stdout
    assert json.loads(pull_v1.stdout)["appCount"] == 2

    _run_cli(
        standalone_py,
        ["-m", "aurasprout", "install", "aurasprout", "--from-catalog", remote_git, "--json"],
        sbx_env,
    )
    _run_cli(
        standalone_py,
        ["-m", "aurasprout", "install", "mock-hello", "--from-catalog", remote_git, "--json"],
        sbx_env,
    )

    inst1 = json.loads(
        _run_cli(
            standalone_py,
            ["-m", "aurasprout", "catalog", "list", "--installed", "--json"],
            sbx_env,
        ).stdout
    )
    by_id1 = {item["appId"]: item for item in inst1["apps"]}
    assert by_id1["aurasprout"]["version"] == "0.2.0"
    assert by_id1["aurasprout"].get("attachedMode", "extracted") == "extracted"
    assert by_id1["mock-hello"]["version"] == "1.0.0"

    run_mock1 = _run_cli(
        standalone_py,
        [
            "-m",
            "auraseed",
            "mvenv",
            "python",
            by_id1["mock-hello"]["mvenvName"],
            "--",
            "-m",
            "mock_hello.app",
        ],
        sbx_env,
    )
    assert "MOCK_HELLO_OK:1.0.0" in run_mock1.stdout

    # 5. Host bumps aurasprout -> 0.2.1 & mock-hello -> 1.1.0 and pushes update to demo-catalog.git
    sprout_v2 = _stage_aurasprout_copy(tmp_path / "src_sprout_021", "0.2.1")
    mock_v2 = _make_mock_app(tmp_path / "src_mock_110", app_id="mock-hello", version="1.1.0")
    host.register_app(sprout_v2)
    host.register_app(mock_v2)
    pub2 = host.build_and_publish_all(push=True, commit_message="release v2 updates")
    assert pub2["publishedCount"] == 2

    # 6. Client pulls updated Git catalog and self-updates aurasprout + upgrades mock-hello
    pull_v2 = json.loads(
        _run_cli(
            standalone_py,
            ["-m", "aurasprout", "catalog", "pull", remote_git, "--branch", "main", "--json"],
            sbx_env,
        ).stdout
    )
    assert pull_v2["changed"] is True

    upd_sprout = json.loads(
        _run_cli(
            standalone_py,
            ["-m", "aurasprout", "install", "aurasprout", "--from-catalog", remote_git, "--json"],
            sbx_env,
        ).stdout
    )
    assert upd_sprout["version"] == "0.2.1"
    assert "0.2.0" in upd_sprout["previousVersions"]

    upd_mock = json.loads(
        _run_cli(
            standalone_py,
            ["-m", "aurasprout", "install", "mock-hello", "--from-catalog", remote_git, "--json"],
            sbx_env,
        ).stdout
    )
    assert upd_mock["version"] == "1.1.0"

    # Confirm active mvenvs execute updated code (both aurasprout self-update and mock app)
    run_sprout2 = _run_cli(
        standalone_py,
        [
            "-m",
            "auraseed",
            "mvenv",
            "python",
            upd_sprout["mvenvName"],
            "--",
            "-c",
            "import aurasprout; print(aurasprout.__version__, aurasprout.__file__)",
        ],
        sbx_env,
        cwd=tmp_path,
    )
    assert "0.2.1" in run_sprout2.stdout, f"Unexpected version output: {run_sprout2.stdout!r}"

    run_mock2 = _run_cli(
        standalone_py,
        [
            "-m",
            "auraseed",
            "mvenv",
            "python",
            upd_mock["mvenvName"],
            "--",
            "-m",
            "mock_hello.app",
        ],
        sbx_env,
    )
    assert "MOCK_HELLO_OK:1.1.0" in run_mock2.stdout

    seed_after = json.loads(
        _run_cli(standalone_py, ["-m", "auraseed", "mvenv", "list", "--json"], sbx_env).stdout
    )
    mvenv_names = {mv["name"] for mv in seed_after}
    assert upd_sprout["mvenvName"] in mvenv_names
    assert upd_mock["mvenvName"] in mvenv_names


@pytest.mark.skipif(
    platform.system().lower() != "windows",
    reason="PowerShell Windows Sandbox bootstrap execution runs on Windows hosts",
)
def test_e2e_generated_windows_sandbox_bootstrap_script(tmp_path: Path) -> None:
    """Execute the actual Spawner-generated `bootstrap.ps1` in a cleanroom PowerShell subprocess."""
    host_paths = SproutPaths(cell_root=tmp_path / "host_cell", user_root=tmp_path / "host_user")
    host = DemoCatalogHost(demo_root=tmp_path / "demo_root", paths=host_paths)
    host.init_catalog(catalog_name="Generated Bootstrap E2E", branch="main")

    mock_app = _make_mock_app(tmp_path / "mock_app", app_id="mock-hello", version="1.0.0")
    host.register_app(mock_app)
    host.build_and_publish_all(push=True)

    spawner = SandboxSpawner(host)
    rec = spawner.prepare_instance(
        SandboxLaunchSpec(
            instance_id="ps1-e2e-verify",
            mode="noninteractive",
            ui_mode="none",
            networking=True,
        )
    )

    isolated_user = tmp_path / "ps1_sprout_user"
    isolated_cell = tmp_path / "ps1_sprout_cell"
    isolated_mvenvs = tmp_path / "ps1_mvenvs"
    isolated_standalone = tmp_path / "ps1_standalone"

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["AURASEED_DISABLE_SHORTCUTS"] = "1"
    # Reuse the ambient pip cache so cleanroom venv tests do not re-download ~17 MB cold each run.

    cmd = [
        "powershell.exe",
        "-NoLogo",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        rec.bootstrap_script,
        "-RemoteGitRepo",
        str(host.remote_repo_dir),
        "-BootstrapDir",
        str(host.bootstrap_cache_dir),
        "-InstanceDir",
        str(Path(rec.instance_dir) / "stage"),
        "-OutputDir",
        rec.output_dir,
        "-UserRoot",
        str(isolated_user),
        "-CellRoot",
        str(isolated_cell),
        "-StandaloneDest",
        str(isolated_standalone),
        "-MvenvRoot",
        str(isolated_mvenvs),
        "-BasePython",
        sys.executable,
        "-SkipToolInstall",
        "-NoRegisterOs",
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(tmp_path),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        shell=False,
        timeout=600,
    )
    assert proc.returncode == 0, (
        f"bootstrap.ps1 failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert Path(rec.log_file).is_file()
    result_data = json.loads(Path(rec.result_file).read_text(encoding="utf-8-sig"))
    assert result_data["success"] is True
    assert result_data["auraseedReady"] is True
    assert result_data["aurasproutReady"] is True
    assert result_data["catalogAppCount"] == 1
    assert result_data["verifiedAppId"] == "mock-hello"

    instances = {item["instance_id"]: item for item in spawner.list_instances()}
    assert instances["ps1-e2e-verify"]["state"] == "passed"


@pytest.mark.skipif(
    os.environ.get("AURASPROUT_LIVE_SANDBOX_E2E") != "1" or platform.system().lower() != "windows",
    reason="Opt-in live Windows Sandbox container E2E test (set AURASPROUT_LIVE_SANDBOX_E2E=1)",
)
def test_e2e_live_windows_sandbox_container(tmp_path: Path) -> None:
    """Opt-in live E2E booting WindowsSandbox.exe in noninteractive mode and awaiting result.json."""
    host_paths = SproutPaths(cell_root=tmp_path / "live_cell", user_root=tmp_path / "live_user")
    host = DemoCatalogHost(demo_root=tmp_path / "live_demo_root", paths=host_paths)
    host.init_catalog(catalog_name="Live Windows Sandbox E2E", branch="main")
    mock_app = _make_mock_app(tmp_path / "live_mock", app_id="mock-hello", version="1.0.0")
    host.register_app(mock_app)
    host.build_and_publish_all(push=True)

    spawner = SandboxSpawner(host)
    rec = spawner.spawn(
        SandboxLaunchSpec(
            instance_id="live-sbx-e2e",
            mode="noninteractive",
            ui_mode="none",
            networking=True,
            memory_mb=4096,
        ),
        dry_run=False,
    )

    deadline = time.time() + 300.0
    result_path = Path(rec.result_file)
    while time.time() < deadline:
        if result_path.is_file():
            break
        time.sleep(2.0)
    assert result_path.is_file(), f"Timed out waiting for live Sandbox result at {result_path}"
    data = json.loads(result_path.read_text(encoding="utf-8-sig"))
    assert data["success"] is True
    assert data["auraseedReady"] is True
    assert data["aurasproutReady"] is True


@pytest.mark.skipif(
    platform.system().lower() != "windows"
    or not shutil.which("powershell.exe")
    or not (_REPO_ROOT.parent / "auraseed").is_dir(),
    reason="Windows PowerShell and sibling auraseed checkout required for Sandbox bootstrap.ps1 zip E2E",
)
def test_e2e_sandbox_bootstrap_ps1_zip_installer(tmp_path: Path) -> None:
    """Execute Sandbox bootstrap.ps1 using install_method='zip' end-to-end."""
    host_paths = SproutPaths(
        cell_root=tmp_path / "host_cell", user_root=tmp_path / "host_user"
    )
    host = DemoCatalogHost(demo_root=tmp_path / "demo_root", paths=host_paths)
    host.init_catalog(catalog_name="Sandbox Zip E2E", branch="main")
    mock_app = _make_mock_app(tmp_path / "mock_app_src", app_id="mock-hello", version="1.0.0")
    host.register_app(mock_app)
    host.build_and_publish_all(push=True)

    spawner = SandboxSpawner(host)
    rec = spawner.spawn(
        SandboxLaunchSpec(
            instance_id="ps1-zip-e2e",
            mode="noninteractive",
            ui_mode="none",
            install_method="zip",
        ),
        dry_run=True,
    )
    assert list((Path(rec.instance_dir) / "stage").glob("aurasprout-*-installer.zip"))

    isolated_user = tmp_path / "sbx_user"
    isolated_cell = tmp_path / "sbx_cell"
    isolated_standalone = tmp_path / "sbx_standalone"
    isolated_mvenvs = tmp_path / "sbx_mvenvs"

    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env["AURASEED_DISABLE_SHORTCUTS"] = "1"
    # Reuse the ambient pip cache so cleanroom venv tests do not re-download ~17 MB cold each run.

    cmd = [
        "powershell.exe",
        "-NoLogo",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        rec.bootstrap_script,
        "-RemoteGitRepo",
        str(host.remote_repo_dir),
        "-BootstrapDir",
        str(host.bootstrap_cache_dir),
        "-InstanceDir",
        str(Path(rec.instance_dir) / "stage"),
        "-OutputDir",
        rec.output_dir,
        "-UserRoot",
        str(isolated_user),
        "-CellRoot",
        str(isolated_cell),
        "-StandaloneDest",
        str(isolated_standalone),
        "-MvenvRoot",
        str(isolated_mvenvs),
        "-BasePython",
        sys.executable,
        "-SkipToolInstall",
        "-NoRegisterOs",
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(tmp_path),
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        shell=False,
        timeout=600,
    )
    assert proc.returncode == 0, (
        f"bootstrap.ps1 (zip) failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    result_data = json.loads(Path(rec.result_file).read_text(encoding="utf-8-sig"))
    assert result_data["success"] is True
    assert result_data["auraseedReady"] is True
    assert result_data["aurasproutReady"] is True
    assert result_data["catalogAppCount"] == 1
    assert result_data["verifiedAppId"] == "mock-hello"
