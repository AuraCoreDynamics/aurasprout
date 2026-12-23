"""Guard tests matching GitHub release, PyPI publish, Conda build, and cross-OS venv invariants."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

from aurasprout.installer.mvenv_graph import _normalize_exe_path

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _read_recipe_meta() -> str:
    return (_REPO_ROOT / "recipe" / "meta.yaml").read_text(encoding="utf-8")


def test_all_release_manifests_share_version_and_python_floor() -> None:
    pyproject = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    expected_version = pyproject["project"]["version"]
    expected_python = pyproject["project"]["requires-python"]
    assert expected_python == ">=3.11"
    assert all("uv" not in dep.lower() for dep in pyproject["project"]["dependencies"])
    assert any(
        dep.startswith("uv") for dep in pyproject["project"]["optional-dependencies"]["fast"]
    )
    assert any(dep.startswith("uv") for dep in pyproject["project"]["optional-dependencies"]["dev"])

    manifest = json.loads((_REPO_ROOT / "app.manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == expected_version

    openapi = json.loads(
        (_REPO_ROOT / "src" / "aurasprout" / "openapi.json").read_text(encoding="utf-8")
    )
    assert openapi["info"]["version"] == expected_version

    init_text = (_REPO_ROOT / "src" / "aurasprout" / "__init__.py").read_text(encoding="utf-8")
    init_match = re.search(r'^__version__\s*=\s*"([^"]+)"', init_text, re.MULTILINE)
    assert init_match is not None
    assert init_match.group(1) == expected_version

    recipe = _read_recipe_meta()
    recipe_ver_match = re.search(r'{%\s*set\s+version\s*=\s*"([^"]+)"\s*%}', recipe)
    assert recipe_ver_match is not None
    assert recipe_ver_match.group(1) == expected_version
    assert "python >=3.10" not in recipe
    assert recipe.count("python >=3.11") >= 2


def test_publish_workflow_skips_editable_self_without_strict_conflict() -> None:
    publish_yml = (_REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    audit_lines = [line.strip() for line in publish_yml.splitlines() if "pip-audit" in line]
    assert audit_lines, "publish.yml must run pip-audit"
    for line in audit_lines:
        assert "--skip-editable" in line, (
            f"publish.yml pip-audit must pass --skip-editable to avoid failing on "
            f"unpublished local version: {line}"
        )
        assert "--strict" not in line, (
            f"publish.yml pip-audit must not combine --strict with --skip-editable: {line}"
        )


def test_conda_workflow_builds_only_without_publishing() -> None:
    conda_yml = (_REPO_ROOT / ".github" / "workflows" / "conda.yml").read_text(encoding="utf-8")
    assert "conda install -n base -y conda-build" in conda_yml
    assert "conda run -n base conda-build recipe" in conda_yml
    assert "conda build recipe" not in conda_yml
    # Conda workflow must only build and upload artifacts, never publish to Anaconda.org.
    lower = conda_yml.lower()
    assert "anaconda upload" not in lower
    assert "anaconda_api_token" not in lower
    assert "binstar" not in lower


def test_normalize_exe_path_preserves_venv_symlink_structure(tmp_path: Path) -> None:
    host_py = tmp_path / "host" / "python3"
    host_py.parent.mkdir(parents=True)
    host_py.write_text("", encoding="utf-8")
    venv_py = tmp_path / "mvenvs" / "prof" / "gen-0001-abcdef123456" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    try:
        venv_py.symlink_to(host_py)
    except OSError:
        # Unprivileged Windows may disallow file symlinks; still verify abspath normalization.
        venv_py.write_text("", encoding="utf-8")
    normalized = _normalize_exe_path(venv_py)
    expected = os.path.normcase(os.path.normpath(os.path.abspath(str(venv_py))))
    assert normalized == expected
    assert "gen-0001-abcdef123456" in normalized


def test_wheel_build_includes_openapi_static_and_preflight(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-deps",
            "--wheel-dir",
            str(dist_dir),
            str(_REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"wheel build failed:\n{proc.stdout}\n{proc.stderr}"
    wheels = list(dist_dir.glob("aurasprout-*.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        assert "aurasprout/openapi.json" in names
        assert "aurasprout/ui/static/index.html" in names
        assert "aurasprout/launcher_preflight.py" in names
        assert "aurasprout/installer/doctor.py" in names
        meta_candidates = [n for n in names if n.endswith(".dist-info/METADATA")]
        assert len(meta_candidates) == 1
        meta_text = zf.read(meta_candidates[0]).decode("utf-8")
        req_lines = [
            line.strip() for line in meta_text.splitlines() if line.startswith("Requires-Dist:")
        ]
        assert not any(
            line.lower().startswith("requires-dist: uv") and "; extra ==" not in line
            for line in req_lines
        )


def test_package_root_and_preflight_import_without_auraseed() -> None:
    """Mirror Conda test env: importing aurasprout and launcher_preflight must not need auraseed."""
    probe = (
        "import sys\n"
        f"sys.path.insert(0, {str(_REPO_ROOT / 'src')!r})\n"
        "class _Block:\n"
        "  def find_spec(self, name, path, target=None):\n"
        "    if name == 'auraseed' or name.startswith('auraseed.'):\n"
        "      raise ModuleNotFoundError('blocked auraseed')\n"
        "    return None\n"
        "sys.meta_path.insert(0, _Block())\n"
        "import aurasprout, aurasprout.launcher_preflight\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"lazy root import failed:\n{proc.stdout}\n{proc.stderr}"
    assert "OK" in proc.stdout


def test_engine_never_dereferences_venv_python_symlinks() -> None:
    """POSIX venv bin/python is a symlink; .resolve() installs packages into host Python."""
    engine_text = (_REPO_ROOT / "src" / "aurasprout" / "installer" / "engine.py").read_text(
        encoding="utf-8"
    )
    forbidden = (
        "Path(python_exe).resolve()",
        "Path(mvenv_rec.python_path).resolve()",
        "Path(record.python_path).resolve()",
    )
    for snippet in forbidden:
        assert snippet not in engine_text, (
            f"engine.py must use os.path.abspath(...) instead of {snippet} "
            f"to avoid dereferencing Linux/macOS venv symlinks"
        )
