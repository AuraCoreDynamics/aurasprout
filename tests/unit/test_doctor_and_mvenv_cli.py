"""Unit and integration tests for `aurasprout doctor`, `mvenv` rollback/gc/list, and REST parity."""

from __future__ import annotations

import json
import sys
import venv
from pathlib import Path
from typing import Dict, Tuple

import pytest
from auraseed.mvenv.generations import ProfileLockBusyError
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import (
    GenerationRecord,
    GenerationState,
    MvenvRecord,
    ProfileGenerationRegistry,
)
from auraseed.provision.backend import venv_python_path

import aurasprout.cli as cli_mod
import aurasprout.cli_mvenv as cli_mvenv_mod
import aurasprout.installer.doctor as doctor_mod
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.installer.pip_audit import PipAuditReport, PipInstallFinding
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry
from aurasprout.ui.server import ManagementServerState, dispatch_api_json


def _make_fake_venv_dir(venv_dir: Path) -> Path:
    """Create a real lightweight venv without pip so smoke imports execute cleanly."""
    venv.EnvBuilder(with_pip=False, symlinks=(sys.platform != "win32")).create(venv_dir)
    return venv_python_path(venv_dir)


def _seed_generational_profile(
    mvenv_mgr: MvenvManager,
    profile_name: str,
    *,
    with_active_app_registry: InstalledAppsRegistry | None = None,
    app_id: str = "demo-app",
    app_python_override: str | None = None,
) -> Tuple[Path, Path, Path]:
    """Create a profile with one active generation (gen-v2) and one retired generation (gen-v1)."""
    profile_dir = mvenv_mgr.root_path / profile_name
    gen_v1_dir = profile_dir / "gens" / "gen-v1"
    gen_v2_dir = profile_dir / "gens" / "gen-v2"
    py_v1 = _make_fake_venv_dir(gen_v1_dir)
    py_v2 = _make_fake_venv_dir(gen_v2_dir)

    gen_reg = ProfileGenerationRegistry(
        profile_name=profile_name,
        schema_version=1,
        active_generation_id="gen-v2",
        retain_retired_count=1,
        generations={
            "gen-v1": GenerationRecord(
                generation_id="gen-v1",
                path=str(gen_v1_dir),
                state=GenerationState.RETIRED.value,
                lock_sha256="1" * 64,
                apps=[app_id],
                backend="uv",
                index_source="local_wheelhouse",
                created_at_ms=1000,
                promoted_at_ms=1100,
                retired_at_ms=2000,
                hash_enforced=True,
                lock_mode="uv-hashed",
            ),
            "gen-v2": GenerationRecord(
                generation_id="gen-v2",
                path=str(gen_v2_dir),
                state=GenerationState.ACTIVE.value,
                lock_sha256="2" * 64,
                apps=[app_id],
                backend="uv",
                index_source="local_wheelhouse",
                created_at_ms=2000,
                promoted_at_ms=2100,
                hash_enforced=True,
                lock_mode="uv-hashed",
            ),
        },
    )
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "registry.json").write_text(
        json.dumps(gen_reg.to_dict(), indent=2), encoding="utf-8"
    )

    mvenv_rec = MvenvRecord(
        name=profile_name,
        path=str(gen_v2_dir),
        python_path=str(py_v2),
        pip_path=str(py_v2),
        python_version="3.12.0",
        base_interpreter=sys.executable,
        created_at="2026-12-20T00:00:00Z",
        updated_at="2026-12-20T00:00:00Z",
        is_sovereign=True,
        packages=["demo-pkg==2.0.0"],
        version="2.0.0",
        active_generation_id="gen-v2",
        lock_sha256="2" * 64,
    )
    mvenv_mgr.catalog.save_record(mvenv_rec)

    if with_active_app_registry is not None:
        app_install_dir = with_active_app_registry.apps_dir / app_id
        app_install_dir.mkdir(parents=True, exist_ok=True)
        with_active_app_registry.register(
            InstalledAppRecord(
                app_id=app_id,
                name="Demo App",
                version="1.0.0",
                install_path=str(app_install_dir),
                mvenv_name=profile_name,
                mvenv_path=str(gen_v2_dir),
                python_path=app_python_override if app_python_override is not None else str(py_v2),
            )
        )

    return profile_dir, py_v1, py_v2


def _make_clean_audit() -> PipAuditReport:
    return PipAuditReport(
        findings=[],
        catalog_apps=["demo-app"],
        scanned_venvs=["C:/fake/venv"],
        errors=[],
        cancelled=False,
    )


def _make_shadow_audit() -> PipAuditReport:
    return PipAuditReport(
        findings=[
            PipInstallFinding(
                app_name="demo-app",
                package_name="demo-app",
                installed_version="0.1.0",
                venv_path="C:/rogue/venv",
                site_packages_path="C:/rogue/venv/Lib/site-packages",
                install_type="editable",
                classification="shadow",
                reason="Outside expected managed MVenv.",
            )
        ],
        catalog_apps=["demo-app"],
        scanned_venvs=["C:/rogue/venv"],
        errors=[],
        cancelled=False,
    )


def test_doctor_cli_and_api_identical_envelope_and_casing_split(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    installed_reg = InstalledAppsRegistry(paths=paths)
    _seed_generational_profile(
        mvenv_mgr, "auracore", with_active_app_registry=installed_reg, app_id="demo-app"
    )

    monkeypatch.setattr(cli_mod, "SproutPaths", lambda **_kw: paths)
    monkeypatch.setattr(doctor_mod, "MvenvManager", lambda *_a, **_kw: mvenv_mgr)
    monkeypatch.setattr(doctor_mod, "check_editable_deps_drift", lambda *_a, **_kw: None)
    monkeypatch.setattr(doctor_mod, "audit_shadow_installs", lambda **_kw: _make_clean_audit())

    rc = cli_mod.main(["doctor", "--offline", "--json"])
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)

    state = ManagementServerState(
        paths=paths, mvenv_manager=mvenv_mgr, registry=installed_reg
    )
    status, api_payload = dispatch_api_json(state, "GET", "/api/v1/runtimes/doctor?offline=true")
    assert status == 200

    # Identical top-level keys and values across CLI and REST/in-process API
    assert set(cli_payload.keys()) == {"schema_version", "runtime", "profiles", "pip_audit"}
    assert set(api_payload.keys()) == set(cli_payload.keys())
    assert cli_payload["schema_version"] == 1
    assert api_payload == cli_payload

    # runtime & profiles use snake_case; editable_deps_hash_ok is None on non-editable installs
    assert set(cli_payload["runtime"].keys()) == {
        "backend_kind",
        "backend_path",
        "backend_version",
        "uv_cache_dir",
        "cache_same_volume",
        "active_index_source",
        "active_index_url",
        "editable_deps_hash_ok",
        "warnings",
    }
    assert cli_payload["runtime"]["editable_deps_hash_ok"] is None

    assert len(cli_payload["profiles"]) == 1
    assert set(cli_payload["profiles"][0].keys()) == {
        "profile_name",
        "active_generation_id",
        "retired_count",
        "tombstoned_count",
        "gc_deferred_count",
        "relink_drift",
        "hash_enforced",
        "lock_mode",
    }
    assert cli_payload["profiles"][0]["profile_name"] == "auracore"
    assert cli_payload["profiles"][0]["active_generation_id"] == "gen-v2"
    assert cli_payload["profiles"][0]["retired_count"] == 1
    assert cli_payload["profiles"][0]["relink_drift"] == 0

    # pip_audit preserves UNTOUCHED camelCase keys (no snake_case normalization!)
    pip_audit = cli_payload["pip_audit"]
    assert set(pip_audit.keys()) == {
        "findings",
        "catalogApps",
        "scannedVenvs",
        "errors",
        "cancelled",
        "summary",
    }
    assert "catalog_apps" not in pip_audit
    assert "scanned_venvs" not in pip_audit
    assert set(pip_audit["summary"].keys()) == {
        "totalFindings",
        "shadowCount",
        "managedCount",
        "scannedVenvCount",
        "catalogAppCount",
        "errorCount",
    }


def test_doctor_exit_codes_and_human_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    installed_reg = InstalledAppsRegistry(paths=paths)
    _seed_generational_profile(
        mvenv_mgr, "auracore", with_active_app_registry=installed_reg, app_id="demo-app"
    )

    monkeypatch.setattr(cli_mod, "SproutPaths", lambda **_kw: paths)
    monkeypatch.setattr(doctor_mod, "MvenvManager", lambda *_a, **_kw: mvenv_mgr)

    # 1. Clean + editable_deps_hash_ok=None -> exit 0 and human output shows N/A (wheel/standalone)
    monkeypatch.setattr(doctor_mod, "check_editable_deps_drift", lambda *_a, **_kw: None)
    monkeypatch.setattr(doctor_mod, "audit_shadow_installs", lambda **_kw: _make_clean_audit())
    assert cli_mod.main(["doctor"]) == 0
    human = capsys.readouterr().out
    assert "Stage 1: Runtime & Cache" in human
    assert "Stage 2: Generational MVenvs & Relink Drift" in human
    assert "Stage 3: Shadow Pip Audit" in human
    assert "N/A (wheel/standalone)" in human

    # 2. Clean + editable_deps_hash_ok=True -> exit 0
    monkeypatch.setattr(doctor_mod, "check_editable_deps_drift", lambda *_a, **_kw: True)
    assert cli_mod.main(["doctor", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["runtime"]["editable_deps_hash_ok"] is True

    # 3. Hash mismatch -> exit 1 + warning
    monkeypatch.setattr(doctor_mod, "check_editable_deps_drift", lambda *_a, **_kw: False)
    assert cli_mod.main(["doctor", "--json"]) == 1
    body_hash = json.loads(capsys.readouterr().out)
    assert body_hash["runtime"]["editable_deps_hash_ok"] is False
    assert any("drift" in w.lower() or "stamp" in w.lower() for w in body_hash["runtime"]["warnings"])

    # 4. Shadow install -> exit 1
    monkeypatch.setattr(doctor_mod, "check_editable_deps_drift", lambda *_a, **_kw: True)
    monkeypatch.setattr(doctor_mod, "audit_shadow_installs", lambda **_kw: _make_shadow_audit())
    assert cli_mod.main(["doctor", "--json"]) == 1
    body_shadow = json.loads(capsys.readouterr().out)
    assert body_shadow["pip_audit"]["summary"]["shadowCount"] == 1

    # 5. Relink drift > 0 -> exit 1 + warning
    monkeypatch.setattr(doctor_mod, "audit_shadow_installs", lambda **_kw: _make_clean_audit())
    rec = installed_reg.get("demo-app")
    assert rec is not None
    rec.python_path = str(tmp_path / "stale" / "python.exe")
    installed_reg.register(rec)
    assert cli_mod.main(["doctor", "--json"]) == 1
    body_drift = json.loads(capsys.readouterr().out)
    assert body_drift["profiles"][0]["relink_drift"] == 1
    assert any("relink drift" in w.lower() for w in body_drift["runtime"]["warnings"])


def test_audit_json_remains_backward_compatible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import aurasprout.cli_audit as cli_audit_mod

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    monkeypatch.setattr(cli_mod, "SproutPaths", lambda **_kw: paths)
    monkeypatch.setattr(cli_audit_mod, "MvenvManager", lambda *_a, **_kw: MvenvManager(tmp_path / "mv"))
    monkeypatch.setattr(cli_audit_mod, "audit_shadow_installs", lambda **_kw: _make_clean_audit())

    assert cli_mod.main(["audit", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload.keys()) == {
        "findings",
        "catalogApps",
        "scannedVenvs",
        "errors",
        "cancelled",
        "summary",
    }
    assert payload["summary"]["shadowCount"] == 0

    monkeypatch.setattr(cli_audit_mod, "audit_shadow_installs", lambda **_kw: _make_shadow_audit())
    assert cli_mod.main(["audit", "--json"]) == 1
    payload_shadow = json.loads(capsys.readouterr().out)
    assert payload_shadow["summary"]["shadowCount"] == 1


def test_mvenv_list_rollback_gc_cli_and_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = MvenvManager(tmp_path / "mvenvs")
    installed_reg = InstalledAppsRegistry(paths=paths)
    _, py_v1, _ = _seed_generational_profile(
        mvenv_mgr,
        "auracore",
        with_active_app_registry=installed_reg,
        app_id="demo-app",
        app_python_override=str(tmp_path / "drifted" / "python.exe"),
    )
    # Also add a non-generational venv to ensure list keeps existing keys without forcing gen keys
    legacy_dir = tmp_path / "mvenvs" / "legacy-env"
    legacy_py = _make_fake_venv_dir(legacy_dir)
    mvenv_mgr.catalog.save_record(
        MvenvRecord(
            name="legacy-env",
            path=str(legacy_dir),
            python_path=str(legacy_py),
            pip_path=str(legacy_py),
            python_version="3.12.0",
            base_interpreter=sys.executable,
            created_at="2026-12-20T00:00:00Z",
            updated_at="2026-12-20T00:00:00Z",
            is_sovereign=True,
            packages=[],
            version="1.0.0",
        )
    )

    monkeypatch.setattr(cli_mod, "SproutPaths", lambda **_kw: paths)
    monkeypatch.setattr(cli_mvenv_mod, "MvenvManager", lambda *_a, **_kw: mvenv_mgr)

    # 1. mvenv list --json includes generational summaries for auracore and preserves legacy keys
    assert cli_mod.main(["mvenv", "list", "--json"]) == 0
    list_data = json.loads(capsys.readouterr().out)
    by_name: Dict[str, dict] = {item["name"]: item for item in list_data["mvenvs"]}
    assert set(by_name.keys()) == {"auracore", "legacy-env"}
    assert by_name["auracore"]["active_generation_id"] == "gen-v2"
    assert by_name["auracore"]["retired_count"] == 1
    assert by_name["auracore"]["tombstoned_count"] == 0
    assert by_name["auracore"]["gc_deferred_count"] == 0
    assert by_name["auracore"]["relink_drift"] == 1
    assert "python_path" in by_name["legacy-env"]
    assert by_name["legacy-env"].get("active_generation_id") is None
    assert "retired_count" not in by_name["legacy-env"]
    assert "relink_drift" not in by_name["legacy-env"]

    # 2. mvenv rollback via CLI with multiple smoke imports
    assert (
        cli_mod.main(
            ["mvenv", "rollback", "auracore", "--to", "gen-v1", "--smoke-import", "json", "os", "--json"]
        )
        == 0
    )
    rb_data = json.loads(capsys.readouterr().out)
    assert rb_data["mvenv"] == "auracore"
    assert rb_data["action"] == "rolled_back"
    assert rb_data["generation_id"] == "gen-v1"
    assert rb_data["affected_apps"] == ["demo-app"]
    app_after = installed_reg.get("demo-app")
    assert app_after is not None and Path(app_after.python_path).resolve() == py_v1.resolve()

    # 3. REST/in-process rollback back to gen-v2 (now retired) + error statuses
    state = ManagementServerState(
        paths=paths, mvenv_manager=mvenv_mgr, registry=installed_reg
    )
    st_ok, rb_api = dispatch_api_json(
        state,
        "POST",
        "/api/v1/runtimes/mvenvs/auracore/rollback",
        {"target_generation_id": "gen-v2", "smoke_imports": ["json"]},
    )
    assert st_ok == 200
    assert rb_api["generation_id"] == "gen-v2"

    st_404, _ = dispatch_api_json(state, "POST", "/api/v1/runtimes/mvenvs/missing/rollback", {})
    assert st_404 == 404

    st_400, _ = dispatch_api_json(
        state,
        "POST",
        "/api/v1/runtimes/mvenvs/auracore/rollback",
        {"target_generation_id": "gen-v2"},  # already active, not retired
    )
    assert st_400 == 400

    st_bad_smoke, _ = dispatch_api_json(
        state,
        "POST",
        "/api/v1/runtimes/mvenvs/auracore/rollback",
        {"smoke_imports": "json"},
    )
    assert st_bad_smoke == 400

    def _raise_busy(*_a, **_kw):
        raise ProfileLockBusyError(tmp_path / "mvenvs" / "auracore", tmp_path / "lock", 0.0)

    monkeypatch.setattr(state.installer, "rollback_mvenv", _raise_busy)
    st_409, _ = dispatch_api_json(state, "POST", "/api/v1/runtimes/mvenvs/auracore/rollback", {})
    assert st_409 == 409

    # 4. mvenv gc via CLI (--retain-retired 0 removes retired gen-v1)
    assert cli_mod.main(["mvenv", "gc", "auracore", "--retain-retired", "0", "--blocking", "--json"]) == 0
    gc_cli = json.loads(capsys.readouterr().out)
    assert len(gc_cli["results"]) == 1
    assert gc_cli["results"][0]["profile_name"] == "auracore"
    assert "gen-v1" in gc_cli["results"][0]["deleted"]

    # 5. GC via REST/in-process API
    st_gc, gc_api = dispatch_api_json(
        state,
        "POST",
        "/api/v1/runtimes/mvenvs/gc",
        {"profile_name": "auracore", "retain_retired_count": 0, "blocking": False},
    )
    assert st_gc == 200
    assert gc_api["results"][0]["profile_name"] == "auracore"


def test_management_state_triggers_deferred_gc_sweep_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def _fake_sweep(self):
        calls.append("swept")
        raise OSError("simulated busy file")

    monkeypatch.setattr(SproutInstallerEngine, "sweep_deferred_gc_nonblocking", _fake_sweep)
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths, mvenv_manager=MvenvManager(tmp_path / "mvenvs"))
    assert state is not None
    assert calls == ["swept"]
