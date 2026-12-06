"""Tests for CSharp, WrappedTask, Container, and PowerShell MAS supervision parity."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict

import jsonschema
import pytest
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest

from aurasprout.catalog.models import AppManifest
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.supervisor.runner import SproutSupervisor

_API_ROOT = Path(
    os.environ.get("AURAGRID_API_DIR") or (Path(__file__).resolve().parents[2] / "auragrid-api")
)
APP_MANIFEST_SCHEMA_PATH = _API_ROOT / "schemas" / "app.manifest.schema.json"


def _wait_until(predicate, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(scope="module")
def app_manifest_schema() -> Dict[str, Any]:
    if not APP_MANIFEST_SCHEMA_PATH.exists():
        return {}
    return json.loads(APP_MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8"))


def test_non_python_mas_configs_roundtrip_schema(app_manifest_schema: Dict[str, Any]) -> None:
    raw = {
        "appId": "auraxlm-parity",
        "name": "AuraXLM Parity Stack",
        "version": "0.2.0",
        "services": [
            {
                "masId": "auraxlm-mas",
                "displayName": "AuraXLM MAS",
                "mode": "Distributed",
                "runtime": "CSharp",
                "csharpConfig": {
                    "assemblyPath": "AuraXLM.MasHost.dll",
                    "typeName": "AuraXLM.MasHost.Program",
                    "environment": {"ASPNETCORE_ENVIRONMENT": "Production"},
                },
            },
            {
                "masId": "auraxlm-camel",
                "mode": "LocalOnly",
                "runtime": "CSharp",
                "cSharpConfig": {
                    "assemblyPath": "Worker.exe",
                    "typeName": "Worker.Program",
                },
            },
            {
                "masId": "ci-sandbox",
                "mode": "LocalOnly",
                "runtime": "WrappedTask",
                "containerConfig": {
                    "image": "ghcr.io/auracore/ci:latest",
                    "command": ["pytest", "-q"],
                    "memoryLimitMb": 1024,
                    "cpuShares": 2,
                    "environment": {"CI": "true"},
                },
            },
            {
                "masId": "ps-agent",
                "mode": "LocalOnly",
                "runtime": "PowerShell",
                "powerShellConfig": {
                    "scriptPath": "scripts/agent.ps1",
                    "arguments": "-Port {port}",
                    "environment": {"PS_TELEMETRY": "1"},
                },
            },
        ],
    }
    manifest = AppManifest.from_dict(raw)
    assert manifest.services[0].csharp_config is not None
    assert manifest.services[0].csharp_config.assembly_path == "AuraXLM.MasHost.dll"
    assert manifest.services[1].csharp_config is not None
    assert manifest.services[2].container_config is not None
    assert manifest.services[3].powershell_config is not None

    serialized = manifest.to_dict()
    assert "csharpConfig" in serialized["services"][0]
    assert "cSharpConfig" in serialized["services"][1]
    assert "containerConfig" in serialized["services"][2]
    assert "powerShellConfig" in serialized["services"][3]
    if app_manifest_schema:
        jsonschema.Draft7Validator(app_manifest_schema).validate(serialized)


def test_supervisor_csharp_powershell_container_and_wrapped_task_commands(
    tmp_path: Path,
    monkeypatch,
) -> None:
    app_root = tmp_path / "app"
    (app_root / "artifacts").mkdir(parents=True)
    (app_root / "scripts").mkdir(parents=True)
    dll_path = app_root / "artifacts" / "AuraXLM.MasHost.dll"
    dll_path.write_bytes(b"MZ")
    ps_script = app_root / "scripts" / "agent.ps1"
    ps_script.write_text("Write-Output 'ok'\n", encoding="utf-8")

    fake_bins = {
        "dotnet": "/usr/bin/dotnet",
        "pwsh": "/usr/bin/pwsh",
        "docker": "/usr/bin/docker",
    }
    monkeypatch.setattr("aurasprout.supervisor.runner.shutil.which", lambda name: fake_bins.get(name))

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    sup = SproutSupervisor(paths=paths)
    try:
        cs_svc = AppManifest.from_dict(
            {
                "appId": "cs-app",
                "name": "CS",
                "version": "1.0.0",
                "services": [
                    {
                        "masId": "auraxlm-mas",
                        "mode": "LocalOnly",
                        "runtime": "CSharp",
                        "csharpConfig": {
                            "assemblyPath": "AuraXLM.MasHost.dll",
                            "environment": {"AURA_CS_ENV": "1"},
                        },
                    }
                ],
            }
        ).services[0]
        cs_cmd, cs_cwd = sup._build_mas_command(cs_svc, app_root, Path(sys.executable))
        assert cs_cmd == ["/usr/bin/dotnet", str(dll_path.resolve())]
        assert cs_cwd == app_root
        assert sup._resolve_mas_environment(cs_svc) == {"AURA_CS_ENV": "1"}

        bad_cs = AppManifest.from_dict(
            {
                "appId": "bad-cs",
                "name": "Bad CS",
                "version": "1.0.0",
                "services": [
                    {
                        "masId": "bad-cs-mas",
                        "mode": "LocalOnly",
                        "runtime": "CSharp",
                        "csharpConfig": {"assemblyPath": "../escape.dll"},
                    }
                ],
            }
        ).services[0]
        with pytest.raises(ValueError, match="escapes"):
            sup._build_mas_command(bad_cs, app_root, Path(sys.executable))

        ps_svc = AppManifest.from_dict(
            {
                "appId": "ps-app",
                "name": "PS",
                "version": "1.0.0",
                "services": [
                    {
                        "masId": "ps-svc",
                        "mode": "LocalOnly",
                        "runtime": "PowerShell",
                        "powerShellConfig": {
                            "scriptPath": "scripts/agent.ps1",
                            "arguments": "-Port {port}",
                        },
                    }
                ],
            }
        ).services[0]
        ps_cmd, _ = sup._build_mas_command(ps_svc, app_root, Path(sys.executable), port=9123)
        assert ps_cmd == [
            "/usr/bin/pwsh",
            "-NoProfile",
            "-File",
            str(ps_script.resolve()),
            "-Port",
            "9123",
        ]

        cont_svc = AppManifest.from_dict(
            {
                "appId": "cont-app",
                "name": "Cont",
                "version": "1.0.0",
                "services": [
                    {
                        "masId": "cont-svc",
                        "mode": "LocalOnly",
                        "runtime": "Container",
                        "containerConfig": {
                            "image": "alpine:3.20",
                            "ports": {"8080": "80"},
                            "extraArgs": "--gpus all",
                            "command": ["sh", "-c", "echo hi"],
                        },
                    }
                ],
            }
        ).services[0]
        cont_cmd, _ = sup._build_mas_command(cont_svc, app_root, Path(sys.executable))
        assert cont_cmd[:4] == ["/usr/bin/docker", "run", "--rm", "--init"]
        assert "--cap-drop=ALL" in cont_cmd
        assert "--security-opt=no-new-privileges" in cont_cmd
        assert "-p" in cont_cmd and "8080:80" in cont_cmd
        assert "--gpus" in cont_cmd
        assert "--network=none" not in cont_cmd

        wt_svc = AppManifest.from_dict(
            {
                "appId": "wt-app",
                "name": "WT",
                "version": "1.0.0",
                "services": [
                    {
                        "masId": "wt-svc",
                        "mode": "LocalOnly",
                        "runtime": "WrappedTask",
                        "containerConfig": {
                            "image": "ci:latest",
                            "ports": {"8080": "80"},
                            "command": "pytest -q",
                        },
                    }
                ],
            }
        ).services[0]
        wt_cmd, _ = sup._build_mas_command(wt_svc, app_root, Path(sys.executable))
        assert "--read-only" in wt_cmd
        assert "--network=none" in wt_cmd
        assert "--cap-drop=ALL" in wt_cmd
        assert "-p" not in wt_cmd

        bad_wt = AppManifest.from_dict(
            {
                "appId": "bad-wt",
                "name": "Bad WT",
                "version": "1.0.0",
                "services": [
                    {
                        "masId": "bad-wt-svc",
                        "mode": "LocalOnly",
                        "runtime": "WrappedTask",
                        "containerConfig": {
                            "image": "ci:latest",
                            "extraArgs": "--privileged",
                        },
                    }
                ],
            }
        ).services[0]
        with pytest.raises(ValueError, match="extraArgs are strictly prohibited"):
            sup._build_mas_command(bad_wt, app_root, Path(sys.executable))
    finally:
        sup.shutdown()


def test_supervisor_csharp_and_wrapped_task_live_env_and_ipc_isolation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-cs-xlm", base_python=sys.executable, sovereign=False)
    )

    ws_dir = tmp_path / "auraxlm_ws"
    (ws_dir / "artifacts").mkdir(parents=True)
    (ws_dir / "artifacts" / "AuraXLM.MasHost.dll").write_bytes(b"MZ")
    manifest = {
        "appId": "auraxlm-demo",
        "name": "AuraXLM Demo",
        "version": "0.2.0",
        "services": [
            {
                "masId": "auraxlm-mas",
                "displayName": "AuraXLM MAS",
                "mode": "Distributed",
                "runtime": "CSharp",
                "csharpConfig": {
                    "assemblyPath": "AuraXLM.MasHost.dll",
                    "typeName": "AuraXLM.MasHost.Program",
                    "environment": {"AURAXLM_TEST_MODE": "offgrid"},
                },
            },
            {
                "masId": "auraxlm-ci",
                "mode": "LocalOnly",
                "runtime": "WrappedTask",
                "containerConfig": {
                    "image": "auracore/ci:latest",
                    "command": ["pytest", "-q"],
                },
            },
        ],
    }
    (ws_dir / "app.manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    installer = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    installer.attach_workspace(ws_dir, mvenv_name="sprout-cs-xlm", create_shortcut=False)

    monkeypatch.setattr(
        "aurasprout.supervisor.runner.shutil.which",
        lambda name: f"/fake/{name}" if name in ("dotnet", "docker") else None,
    )

    real_popen = subprocess.Popen
    captured_cmds: list[list[str]] = []

    def _shim_popen(cmd, **kwargs):
        if not (isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).startswith("/fake/")):
            return real_popen(cmd, **kwargs)
        captured_cmds.append(list(cmd))
        script = (
            "import os, time\n"
            "print('SHIM_MAS_ID', os.environ.get('AURAGRID_MAS_ID'), "
            "os.environ.get('AURAXLM_TEST_MODE'), "
            "bool(os.environ.get('AURAGRID_IPC_TOKEN')), flush=True)\n"
            "time.sleep(10)\n"
        )
        return real_popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr("aurasprout.supervisor.runner.subprocess.Popen", _shim_popen)

    sup = SproutSupervisor(paths=paths, mvenv_manager=mvenv_mgr)
    try:
        cs_state = sup.start_installed_service(
            "auraxlm-demo", mas_id="auraxlm-mas", allow_local_override=True
        )
        assert cs_state.mode == "LocalOnly"
        assert captured_cmds[0][0] == "/fake/dotnet"
        assert captured_cmds[0][1].endswith("AuraXLM.MasHost.dll")
        assert _wait_until(
            lambda: any(
                "SHIM_MAS_ID auraxlm-mas offgrid True" in ln
                for ln in sup.get_process_logs(cs_state.instance_id)["stdout"]
            )
        )
        sup.stop_process(cs_state.instance_id, force=True)

        wt_state = sup.start_installed_service("auraxlm-demo", mas_id="auraxlm-ci")
        assert captured_cmds[1][0] == "/fake/docker"
        assert "--network=none" in captured_cmds[1]
        assert _wait_until(
            lambda: any(
                "SHIM_MAS_ID auraxlm-ci None False" in ln
                for ln in sup.get_process_logs(wt_state.instance_id)["stdout"]
            )
        )
        sup.stop_process(wt_state.instance_id, force=True)
    finally:
        sup.shutdown()
