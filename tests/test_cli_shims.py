"""Tests for explicit app.manifest.json cliEntryPoints shim registration."""

from __future__ import annotations

import json
import platform
from pathlib import Path

from aurasprout.catalog.models import AppManifest, CliEntryPoint
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.cli_shims import (
    register_cli_entrypoints,
    remove_cli_entrypoints,
    resolve_user_bin_dir,
)


def test_cli_entrypoints_round_trip_and_shims(tmp_path: Path) -> None:
    manifest = AppManifest.from_dict(
        {
            "appId": "demo-cli",
            "name": "Demo CLI App",
            "version": "1.0.0",
            "services": [],
            "cliEntryPoints": [
                {
                    "name": "demo-mod",
                    "context": "Python",
                    "entryCommand": "-m demo.cli",
                    "description": "Module mode CLI",
                },
                {
                    "name": "demo-fn",
                    "context": "Python",
                    "entryCommand": "demo.cli:main",
                    "description": "Callable mode CLI",
                },
                {
                    "name": "demo-script",
                    "context": "Python",
                    "entryCommand": "scripts/run.py",
                },
            ],
        }
    )
    out = manifest.to_dict()
    assert len(out["cliEntryPoints"]) == 3
    assert out["cliEntryPoints"][0]["name"] == "demo-mod"

    user_root = tmp_path / "user"
    standalone_bin = user_root / "standalone" / "bin"
    standalone_bin.mkdir(parents=True)
    paths = SproutPaths(user_root=user_root, cell_root=tmp_path / "cell")
    assert resolve_user_bin_dir(paths) == standalone_bin

    app_root = tmp_path / "app"
    app_root.mkdir()
    py_exe = tmp_path / "venv" / "python.exe"
    created = register_cli_entrypoints(
        manifest.cli_entry_points,
        app_root=app_root,
        python_exe=py_exe,
        paths=paths,
        env_overrides={"AURASPROUT_HOME": str(user_root)},
    )
    assert len(created) > 0
    for p_str in created:
        assert Path(p_str).is_file()

    if platform.system().lower() == "windows":
        assert (standalone_bin / "demo-mod.bat").is_file()
        assert (standalone_bin / "demo-mod.ps1").is_file()
        assert "-m demo.cli" in (standalone_bin / "demo-mod.bat").read_text(encoding="utf-8")
        assert "from demo.cli import main" in (standalone_bin / "demo-fn.bat").read_text(
            encoding="utf-8"
        )
        assert "scripts\\run.py" in (standalone_bin / "demo-script.bat").read_text(
            encoding="utf-8"
        )
    else:
        assert (standalone_bin / "demo-mod").is_file()

    remove_cli_entrypoints(created)
    for p_str in created:
        assert not Path(p_str).exists()


def test_real_auracore_manifests_validate_with_cli_entrypoints() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    ws_root = repo_root.parent
    schema_path = ws_root / "auragrid-api" / "schemas" / "app.manifest.schema.json"
    if not schema_path.is_file():
        return

    from jsonschema import validate

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    for app_name in ("aurasprout", "auraseed", "aurarouter", "auracode", "benchwarmer"):
        m_path = ws_root / app_name / "app.manifest.json"
        if not m_path.is_file():
            continue
        data = json.loads(m_path.read_text(encoding="utf-8"))
        validate(instance=data, schema=schema)
        parsed = AppManifest.from_dict(data)
        assert len(parsed.cli_entry_points) >= 1, f"{app_name} missing cliEntryPoints"
        assert all(isinstance(ep, CliEntryPoint) for ep in parsed.cli_entry_points)
