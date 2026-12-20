"""Tests for generational MVenv orchestration, smoke_imports, split-brain prevention, drift & GC."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Dict, List, Optional, Sequence
from unittest.mock import patch

import pytest
from auraseed.mvenv.generations import ProfileFileLock
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest
from auraseed.provision.backend import PipBackend, venv_python_path

from aurasprout.catalog.models import AppManifest, MvenvProfileSpec
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.installer.mvenv_graph import (
    build_app_mvenv_graph,
    build_profile_diagnostics_list,
    compute_relink_drift,
)
from aurasprout.installer.registry import InstalledAppRecord


def _build_local_wheel(
    wheelhouse: Path,
    pkg_name: str,
    version: str = "0.1.0",
    *,
    requires_dist: Sequence[str] = (),
    marker_value: str = "OK",
) -> Path:
    """Create a minimal valid pure-Python wheel in ``wheelhouse`` using stdlib only."""
    wheelhouse.mkdir(parents=True, exist_ok=True)
    whl_path = wheelhouse / f"{pkg_name}-{version}-py3-none-any.whl"
    dist_info = f"{pkg_name}-{version}.dist-info"
    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {pkg_name}",
        f"Version: {version}",
    ]
    for dep in requires_dist:
        meta_lines.append(f"Requires-Dist: {dep}")
    files: Dict[str, bytes] = {
        f"{pkg_name}/__init__.py": f"MARKER = {marker_value!r}\n".encode("utf-8"),
        f"{dist_info}/METADATA": ("\n".join(meta_lines) + "\n").encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: aurasprout-tg2-test\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
        f"{dist_info}/top_level.txt": f"{pkg_name}\n".encode("utf-8"),
    }
    records: List[str] = []
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc, data in files.items():
            zf.writestr(arc, data)
            digest = (
                base64.urlsafe_b64encode(hashlib.sha256(data).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            records.append(f"{arc},sha256={digest},{len(data)}")
        records.append(f"{dist_info}/RECORD,,")
        zf.writestr(f"{dist_info}/RECORD", ("\n".join(records) + "\n").encode("utf-8"))
    return whl_path


def _register_installed_app(
    engine: SproutInstallerEngine,
    app_id: str,
    *,
    mvenv_name: str,
    version: str = "1.0.0",
    manifest_smoke: Optional[List[str]] = None,
    dist_smoke: Optional[List[str]] = None,
    pyproject_deps: Optional[List[str]] = None,
    requirements_lines: Optional[List[str]] = None,
    python_path: str = "",
    mvenv_path: str = "",
    with_launchers: bool = False,
) -> InstalledAppRecord:
    install_root = engine.registry.apps_dir / app_id
    src_dir = install_root / "versions" / version / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    (install_root / "versions" / version).mkdir(parents=True, exist_ok=True)

    manifest_dict: Dict[str, object] = {
        "appId": app_id,
        "name": app_id,
        "version": version,
        "distribution": {
            "managedVenvName": mvenv_name,
            "entrypointCommand": f"-m {app_id}",
        },
    }
    if manifest_smoke is not None:
        manifest_dict["smokeImports"] = list(manifest_smoke)
    if dist_smoke is not None:
        manifest_dict["distribution"]["smokeImports"] = list(dist_smoke)  # type: ignore[index]
    (install_root / "versions" / version / "app.manifest.json").write_text(
        json.dumps(manifest_dict, indent=2), encoding="utf-8"
    )

    if pyproject_deps is not None:
        deps_toml = ", ".join(json.dumps(d) for d in pyproject_deps)
        (src_dir / "pyproject.toml").write_text(
            f'[project]\nname = "{app_id}"\nversion = "{version}"\n'
            f"dependencies = [{deps_toml}]\n",
            encoding="utf-8",
        )
    if requirements_lines is not None:
        (src_dir / "requirements.txt").write_text(
            "\n".join(requirements_lines) + "\n", encoding="utf-8"
        )

    launchers = {"bat": str(install_root / f"launch-{app_id}.bat")} if with_launchers else {}
    rec = InstalledAppRecord(
        app_id=app_id,
        name=app_id,
        version=version,
        install_path=str(install_root),
        mvenv_name=mvenv_name,
        mvenv_path=mvenv_path,
        python_path=python_path,
        source_path=str(src_dir),
        launchers=launchers,
    )
    engine.registry.register(rec)
    return rec


def _can_import(python_exe: str | Path, module_name: str) -> bool:
    proc = subprocess.run(
        [str(python_exe), "-c", f"import {module_name}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return proc.returncode == 0


def _make_offline_engine(tmp_path: Path) -> tuple[SproutInstallerEngine, MvenvManager]:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(
        tmp_path / "mvenvs",
        backend=PipBackend(python_exe=Path(sys.executable)),
    )
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    return engine, mvenv_mgr


def test_smoke_imports_models_camel_snake_and_defaults() -> None:
    # Default manifests/sidecars remain backward-compatible with empty list omitted on serialize
    legacy_manifest = AppManifest.from_dict({"appId": "legacy-app", "name": "Legacy"})
    assert legacy_manifest.smoke_imports == []
    assert legacy_manifest.distribution.smoke_imports == []
    legacy_dict = legacy_manifest.to_dict()
    assert "smokeImports" not in legacy_dict
    assert "smokeImports" not in legacy_dict["distribution"]

    camel_manifest = AppManifest.from_dict(
        {
            "appId": "camel-app",
            "smokeImports": ["json", " sqlite3 "],
            "distribution": {"smokeImports": ["pathlib", ""]},
        }
    )
    assert camel_manifest.smoke_imports == ["json", "sqlite3"]
    assert camel_manifest.distribution.smoke_imports == ["pathlib"]
    assert camel_manifest.to_dict()["smokeImports"] == ["json", "sqlite3"]
    assert camel_manifest.to_dict()["distribution"]["smokeImports"] == ["pathlib"]

    snake_manifest = AppManifest.from_dict(
        {
            "appId": "snake-app",
            "smoke_imports": ["os", "sys"],
            "distribution": {"smoke_imports": ["re"]},
        }
    )
    assert snake_manifest.smoke_imports == ["os", "sys"]
    assert snake_manifest.distribution.smoke_imports == ["re"]

    legacy_profile = MvenvProfileSpec.from_dict({"name": "core-env"})
    assert legacy_profile.smoke_imports == []
    assert "smokeImports" not in legacy_profile.to_dict()

    prof_camel = MvenvProfileSpec.from_dict(
        {"name": "core-env", "smokeImports": ["pkg_a", " pkg_b "]}
    )
    assert prof_camel.smoke_imports == ["pkg_a", "pkg_b"]
    prof_yaml = prof_camel.to_yaml()
    assert "smokeImports:" in prof_yaml
    assert MvenvProfileSpec.from_yaml(prof_yaml).smoke_imports == ["pkg_a", "pkg_b"]

    prof_snake = MvenvProfileSpec.from_yaml("name: snake-env\nsmoke_imports:\n  - math\n  - json\n")
    assert prof_snake.smoke_imports == ["math", "json"]


def test_generational_sync_prunes_transitives_and_rolls_back(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_local_wheel(wheelhouse, "pkg_a", "0.1.0", marker_value="A1")
    _build_local_wheel(wheelhouse, "dep_b_trans", "0.1.0", marker_value="BT")
    _build_local_wheel(
        wheelhouse,
        "pkg_b",
        "0.1.0",
        requires_dist=["dep_b_trans==0.1.0"],
        marker_value="B1",
    )

    engine, mvenv_mgr = _make_offline_engine(tmp_path)
    _register_installed_app(
        engine,
        "app-a",
        mvenv_name="shared-prof",
        manifest_smoke=["pkg_a"],
        pyproject_deps=["pkg_a==0.1.0"],
        with_launchers=True,
    )
    _register_installed_app(
        engine,
        "app-b",
        mvenv_name="shared-prof",
        dist_smoke=["pkg_b"],
        requirements_lines=["# comment", "pkg_b==0.1.0"],
        with_launchers=True,
    )

    # Verify helpers aggregate and deduplicate correctly
    reqs, cons, app_ids = engine._collect_profile_requirements(
        "shared-prof",
        profile=MvenvProfileSpec(name="shared-prof", constraints=["pkg_a>=0.1.0"]),
    )
    assert reqs == ["pkg_a==0.1.0", "pkg_b==0.1.0"]
    assert cons == ["pkg_a>=0.1.0"]
    assert app_ids == ["app-a", "app-b"]
    assert engine._collect_profile_smoke_imports(
        "shared-prof",
        profile=MvenvProfileSpec(name="shared-prof", smoke_imports=["json"]),
        extra_smoke_imports=["pkg_a", "os"],
    ) == ["json", "os", "pkg_a", "pkg_b"]

    # Gen 1: App A + App B (with transitive dep_b_trans)
    gen1 = engine.sync_mvenv_generational(
        "shared-prof",
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
    )
    assert gen1["mvenv"] == "shared-prof"
    assert gen1["action"] == "created"
    assert gen1["affected_apps"] == ["app-a", "app-b"]
    assert gen1["lock_sha256"]
    assert "hash_enforced" in gen1
    assert "lock_mode" in gen1
    assert isinstance(gen1["warnings"], list)

    rec_a1 = engine.registry.get("app-a")
    rec_b1 = engine.registry.get("app-b")
    assert rec_a1 is not None and rec_b1 is not None
    assert rec_a1.python_path == gen1["python_path"]
    assert rec_b1.python_path == gen1["python_path"]
    assert _can_import(gen1["python_path"], "pkg_a")
    assert _can_import(gen1["python_path"], "pkg_b")
    assert _can_import(gen1["python_path"], "dep_b_trans")
    assert compute_relink_drift(engine.registry, mvenv_mgr, "shared-prof") == 0

    # Rebuild Gen 2 with only App A (remove App B from registry so zero drift remains)
    engine.registry.unregister("app-b")
    gen2 = engine.sync_mvenv_generational(
        "shared-prof",
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
        retain_retired_count=1,
    )
    assert gen2["action"] == "created"
    assert gen2["generation_id"] != gen1["generation_id"]
    assert gen2["affected_apps"] == ["app-a"]

    rec_a2 = engine.registry.get("app-a")
    assert rec_a2 is not None
    assert rec_a2.python_path == gen2["python_path"]
    assert _can_import(gen2["python_path"], "pkg_a")
    assert not _can_import(gen2["python_path"], "pkg_b")
    assert not _can_import(gen2["python_path"], "dep_b_trans")
    assert compute_relink_drift(engine.registry, mvenv_mgr, "shared-prof") == 0

    graph = build_app_mvenv_graph(engine.registry, mvenv_mgr)
    mv_node = next(n for n in graph["mvenvs"] if n["name"] == "shared-prof")
    assert mv_node["activeGenerationId"] == gen2["generation_id"]
    assert mv_node["retiredCount"] == 1
    assert mv_node["relinkDrift"] == 0
    assert "hashEnforced" in mv_node and "lockMode" in mv_node

    # Rollback to Gen 1 -> App A relinked back, dep_b_trans present again, zero drift
    rolled = engine.rollback_mvenv("shared-prof")
    assert rolled["action"] == "rolled_back"
    assert rolled["generation_id"] == gen1["generation_id"]
    rec_a_rb = engine.registry.get("app-a")
    assert rec_a_rb is not None
    assert rec_a_rb.python_path == gen1["python_path"]
    assert _can_import(rolled["python_path"], "dep_b_trans")
    assert compute_relink_drift(engine.registry, mvenv_mgr, "shared-prof") == 0

    # sync_mvenv(..., generational=True) preserves backward-compat keys + generational keys
    prof = MvenvProfileSpec(
        name="shared-prof",
        version="1.2.0",
        packages=["pkg_a==0.1.0"],
        smoke_imports=["pkg_a"],
    )
    compat_res = engine.sync_mvenv(
        "shared-prof",
        profile=prof,
        wheelhouse=wheelhouse,
        offline=True,
        generational=True,
        base_python=sys.executable,
    )
    for key in (
        "mvenv",
        "version",
        "sha256",
        "action",
        "affectedApps",
        "relinkedApps",
        "pythonPath",
        "generation_id",
        "lock_sha256",
    ):
        assert key in compat_res


def test_split_brain_prevention_compensates_on_relink_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_local_wheel(wheelhouse, "pkg_a", "0.1.0")
    _build_local_wheel(wheelhouse, "pkg_b", "0.1.0")
    _build_local_wheel(wheelhouse, "pkg_c", "0.1.0")

    engine, mvenv_mgr = _make_offline_engine(tmp_path)
    _register_installed_app(
        engine,
        "app-a",
        mvenv_name="shared-prof",
        pyproject_deps=["pkg_a==0.1.0"],
    )
    _register_installed_app(
        engine,
        "app-b",
        mvenv_name="shared-prof",
        pyproject_deps=["pkg_b==0.1.0"],
    )

    gen1 = engine.sync_mvenv_generational(
        "shared-prof",
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
    )
    gen1_id = gen1["generation_id"]
    gen1_py = gen1["python_path"]

    real_relink = engine.relink_app

    def _failing_relink(app_id: str, target_mvenv: str, *, generation_path: Optional[Path] = None):
        if app_id == "app-b" and generation_path is not None and gen1_id not in str(generation_path):
            raise RuntimeError("simulated relink failure for app-b")
        return real_relink(app_id, target_mvenv, generation_path=generation_path)

    monkeypatch.setattr(engine, "relink_app", _failing_relink)

    with pytest.raises(RuntimeError, match="simulated relink failure for app-b"):
        engine.sync_mvenv_generational(
            "shared-prof",
            requirements=["pkg_a==0.1.0", "pkg_b==0.1.0", "pkg_c==0.1.0"],
            apps=["app-a", "app-b"],
            wheelhouse=wheelhouse,
            offline=True,
            base_python=sys.executable,
        )

    reg = mvenv_mgr.list_generations("shared-prof")
    assert reg is not None
    assert reg.active_generation_id == gen1_id
    failed_gens = [g for g in reg.generations.values() if g.state == "failed"]
    assert len(failed_gens) == 1

    rec_a = engine.registry.get("app-a")
    rec_b = engine.registry.get("app-b")
    assert rec_a is not None and rec_b is not None
    assert rec_a.python_path == gen1_py
    assert rec_b.python_path == gen1_py
    assert compute_relink_drift(engine.registry, mvenv_mgr, "shared-prof") == 0


def test_relink_drift_detection_and_diagnostics(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_local_wheel(wheelhouse, "pkg_a", "0.1.0")
    _build_local_wheel(wheelhouse, "pkg_b", "0.1.0")

    engine, mvenv_mgr = _make_offline_engine(tmp_path)
    _register_installed_app(
        engine,
        "app-a",
        mvenv_name="drift-prof",
        pyproject_deps=["pkg_a==0.1.0"],
    )

    gen1 = engine.sync_mvenv_generational(
        "drift-prof",
        requirements=["pkg_a==0.1.0"],
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
    )
    gen2 = engine.sync_mvenv_generational(
        "drift-prof",
        requirements=["pkg_a==0.1.0", "pkg_b==0.1.0"],
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
    )
    assert gen1["generation_id"] != gen2["generation_id"]
    assert compute_relink_drift(engine.registry, mvenv_mgr, "drift-prof") == 0

    # Point App A manually back to retired Gen 1
    stale_a = engine.registry.get("app-a")
    assert stale_a is not None
    stale_a.python_path = gen1["python_path"]
    engine.registry.register(stale_a)

    assert compute_relink_drift(engine.registry, mvenv_mgr, "drift-prof") == 1
    graph = build_app_mvenv_graph(engine.registry, mvenv_mgr)
    mv_node = next(n for n in graph["mvenvs"] if n["name"] == "drift-prof")
    assert mv_node["relinkDrift"] == 1

    diag_profiles = build_profile_diagnostics_list(engine.registry, mvenv_mgr)
    prof_diag = next(p for p in diag_profiles if p["profile_name"] == "drift-prof")
    assert prof_diag == {
        "profile_name": "drift-prof",
        "active_generation_id": gen2["generation_id"],
        "retired_count": 1,
        "tombstoned_count": 0,
        "gc_deferred_count": 0,
        "relink_drift": 1,
        "hash_enforced": gen2["hash_enforced"],
        "lock_mode": gen2["lock_mode"],
    }

    # Calling relink_app without explicit generation_path resolves active Gen 2
    fixed = engine.relink_app("app-a", "drift-prof")
    assert fixed.python_path == gen2["python_path"]
    assert compute_relink_drift(engine.registry, mvenv_mgr, "drift-prof") == 0


def test_legacy_adoption_and_nonblocking_gc(tmp_path: Path) -> None:
    wheelhouse = tmp_path / "wheelhouse"
    _build_local_wheel(wheelhouse, "pkg_a", "0.1.0")
    _build_local_wheel(wheelhouse, "pkg_b", "0.1.0")
    _build_local_wheel(wheelhouse, "pkg_c", "0.1.0")

    engine, mvenv_mgr = _make_offline_engine(tmp_path)
    legacy_rec = mvenv_mgr.create_venv(
        MvenvCreateRequest(
            name="legacy-prof",
            base_python=sys.executable,
            sovereign=False,
        )
    )
    _register_installed_app(
        engine,
        "app-legacy",
        mvenv_name="legacy-prof",
        python_path=legacy_rec.python_path,
        mvenv_path=legacy_rec.path,
    )

    adopted = engine.sync_mvenv_generational(
        "legacy-prof",
        requirements=["pkg_a==0.1.0"],
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
        retain_retired_count=1,
    )
    assert adopted["action"] == "adopted"
    assert _can_import(adopted["python_path"], "pkg_a")
    app_rec = engine.registry.get("app-legacy")
    assert app_rec is not None
    assert app_rec.python_path == adopted["python_path"]
    assert compute_relink_drift(engine.registry, mvenv_mgr, "legacy-prof") == 0

    # Create Gen 2 and Gen 3 so Gen 1 becomes eligible for GC under retain_retired_count=1
    engine.sync_mvenv_generational(
        "legacy-prof",
        requirements=["pkg_a==0.1.0", "pkg_b==0.1.0"],
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
        retain_retired_count=1,
    )
    engine.sync_mvenv_generational(
        "legacy-prof",
        requirements=["pkg_a==0.1.0", "pkg_b==0.1.0", "pkg_c==0.1.0"],
        wheelhouse=wheelhouse,
        offline=True,
        base_python=sys.executable,
        retain_retired_count=1,
    )

    # Non-blocking GC skips silently when profile lock is busy
    profile_dir = mvenv_mgr.root_path / "legacy-prof"
    with ProfileFileLock(profile_dir):
        busy_gc = engine.gc_mvenvs("legacy-prof", blocking=False)
        assert len(busy_gc) == 1
        assert busy_gc[0]["skipped_busy"] is True

    # Non-blocking sweep runs cleanly when unlocked
    gc_all = engine.sweep_deferred_gc_nonblocking()
    assert any(item["profile_name"] == "legacy-prof" for item in gc_all)

    # Active generation path matches auraseed helper and bound app stays relinked
    reg = mvenv_mgr.list_generations("legacy-prof")
    assert reg is not None and reg.active_generation_id is not None
    active_gen = reg.generations[reg.active_generation_id]
    latest_rec = engine.registry.get("app-legacy")
    assert latest_rec is not None
    assert latest_rec.python_path == os.path.abspath(str(venv_python_path(Path(active_gen.path))))
    assert compute_relink_drift(engine.registry, mvenv_mgr, "legacy-prof") == 0

    # Unexpected OSError inside sweep_deferred_gc_nonblocking is caught cleanly
    with patch.object(engine, "gc_mvenvs", side_effect=OSError("locked")):
        assert engine.sweep_deferred_gc_nonblocking() == []
