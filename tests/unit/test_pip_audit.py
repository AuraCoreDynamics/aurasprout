"""Unit tests for AuraSprout Shadow / Rogue Pip-Install Audit & Remediation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import List
from unittest.mock import patch

import pytest

from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.pip_audit import (
    CancelToken,
    PipInstallFinding,
    audit_pip_installs,
    is_active_interpreter,
    normalize_package_name,
    remove_pip_installs,
)
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry
from aurasprout.ui.server import ManagementServerState, dispatch_api_json


def _make_venv(root: Path, *, with_python: bool = True) -> tuple[Path, Path]:
    """Create a minimal fake venv directory with a Windows/POSIX site-packages layout."""
    sp = root / "Lib" / "site-packages"
    sp.mkdir(parents=True, exist_ok=True)
    if with_python:
        if sys.platform == "win32":
            py = root / "Scripts" / "python.exe"
        else:
            py = root / "bin" / "python"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_text("", encoding="utf-8")
    return root, sp


def _add_dist_info(
    site_packages: Path,
    name: str,
    version: str,
    direct_url: dict | None = None,
) -> Path:
    norm = name.replace("-", "_")
    dist = site_packages / f"{norm}-{version}.dist-info"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n\nSummary text.\n",
        encoding="utf-8",
    )
    if direct_url is not None:
        (dist / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")
    return dist


def test_normalize_package_name() -> None:
    assert normalize_package_name("Aura_Router.Core") == "aura-router-core"
    assert normalize_package_name("grdl") == "grdl"
    assert normalize_package_name("my--app__pkg") == "my-app-pkg"


def test_audit_parses_dist_info_direct_url_egg_link_and_editable_pth(tmp_path: Path) -> None:
    venv, sp = _make_venv(tmp_path / "venv_a")
    src_dir = tmp_path / "src" / "aurarouter"
    src_dir.mkdir(parents=True)

    # Editable via dist-info + direct_url.json
    _add_dist_info(
        sp,
        "aurarouter",
        "0.9.1",
        direct_url={"url": src_dir.as_uri(), "dir_info": {"editable": True}},
    )
    # Duplicate editable pth should NOT create a second finding
    (sp / "__editable__.aurarouter-0.9.1.pth").write_text(f"{src_dir}\n", encoding="utf-8")

    # Standard wheel (no direct_url.json)
    _add_dist_info(sp, "grdl", "1.2.3")

    # Legacy .egg-link editable install
    egg_src = tmp_path / "src" / "legacy-app"
    egg_src.mkdir(parents=True)
    (sp / "legacy-app.egg-link").write_text(f"{egg_src}\n.\n", encoding="utf-8")

    # PEP 660 editable .pth without matching .dist-info
    pth_src = tmp_path / "src" / "pth-only"
    pth_src.mkdir(parents=True)
    (sp / "__editable__.pth_only-2.0.0.pth").write_text(f"{pth_src}\n", encoding="utf-8")

    # Non-catalog package should be ignored
    _add_dist_info(sp, "unrelated-lib", "9.9.9")

    report = audit_pip_installs(
        catalog_app_names=["aurarouter", "grdl", "legacy-app", "pth-only"],
        venv_paths=[venv],
    )

    assert len(report.findings) == 4
    by_app = {f.app_name: f for f in report.findings}

    ar = by_app["aurarouter"]
    assert ar.installed_version == "0.9.1"
    assert ar.install_type == "editable"
    assert ar.target_path is not None
    assert Path(ar.target_path).resolve() == src_dir.resolve()
    assert ar.classification == "shadow"  # not registered as installed

    grdl = by_app["grdl"]
    assert grdl.installed_version == "1.2.3"
    assert grdl.install_type == "wheel"
    assert grdl.target_path is None
    assert grdl.classification == "shadow"

    legacy = by_app["legacy-app"]
    assert legacy.install_type == "editable"
    assert legacy.target_path == str(egg_src)
    assert legacy.source == "egg-link"

    pth_only = by_app["pth-only"]
    assert pth_only.install_type == "editable"
    assert pth_only.installed_version == "2.0.0"
    assert pth_only.source == "editable-pth"


def test_audit_classifies_managed_vs_shadow(tmp_path: Path) -> None:
    managed_venv, managed_sp = _make_venv(tmp_path / "managed_mvenv")
    rogue_venv, rogue_sp = _make_venv(tmp_path / "rogue_venv")

    _add_dist_info(managed_sp, "aurarouter", "1.0.0")
    _add_dist_info(rogue_sp, "aurarouter", "0.8.0")
    _add_dist_info(rogue_sp, "grdl", "2.1.0")

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    registry = InstalledAppsRegistry(paths=paths)
    app_dir = tmp_path / "apps" / "aurarouter"
    app_dir.mkdir(parents=True)
    registry.register(
        InstalledAppRecord(
            app_id="aurarouter",
            name="AuraRouter",
            version="1.0.0",
            install_path=str(app_dir),
            mvenv_name="sprout-aurarouter",
            mvenv_path=str(managed_venv),
        )
    )

    progress_events: List[tuple[int, int, str]] = []
    report = audit_pip_installs(
        registry=registry,
        catalog_app_names=["aurarouter", "grdl"],
        venv_paths=[managed_venv, rogue_venv],
        progress_callback=lambda c, t, m: progress_events.append((c, t, m)),
    )

    assert len(progress_events) == 2
    assert progress_events[-1][0] == 2
    assert progress_events[-1][1] == 2
    assert len(report.managed_findings) == 1
    assert len(report.shadow_findings) == 2

    managed = report.managed_findings[0]
    assert managed.app_name == "aurarouter"
    assert Path(managed.venv_path).resolve() == managed_venv.resolve()

    shadow_pairs = {(f.app_name, Path(f.venv_path).resolve()) for f in report.shadow_findings}
    assert shadow_pairs == {
        ("aurarouter", rogue_venv.resolve()),
        ("grdl", rogue_venv.resolve()),
    }


def test_audit_cancel_token_stops_scan(tmp_path: Path) -> None:
    v1, sp1 = _make_venv(tmp_path / "v1")
    v2, sp2 = _make_venv(tmp_path / "v2")
    _add_dist_info(sp1, "grdl", "1.0.0")
    _add_dist_info(sp2, "grdl", "1.0.0")

    token = CancelToken()

    def _on_progress(cur: int, tot: int, msg: str) -> None:
        if cur >= 1:
            token.cancel()

    report = audit_pip_installs(
        catalog_app_names=["grdl"],
        venv_paths=[v1, v2],
        progress_callback=_on_progress,
        cancel_token=token,
    )
    assert report.cancelled is True
    assert len(report.scanned_venvs) == 1


def test_active_interpreter_is_protected() -> None:
    active_prefix = Path(sys.prefix).resolve()
    assert is_active_interpreter(active_prefix) is True

    finding = PipInstallFinding(
        app_name="aurarouter",
        package_name="aurarouter",
        installed_version="1.0.0",
        venv_path=str(active_prefix),
        site_packages_path=str(active_prefix / "Lib" / "site-packages"),
        install_type="editable",
        classification="shadow",
        is_active_interpreter=True,
    )

    res = remove_pip_installs([finding], scope="single", app_name="aurarouter", allow_managed=True)
    assert len(res.blocked) == 1
    assert len(res.succeeded) == 0
    assert "active running interpreter" in (res.blocked[0].error or "").lower()


def test_bulk_remove_excludes_managed_and_handles_partial_failures(tmp_path: Path) -> None:
    v_managed, sp_managed = _make_venv(tmp_path / "v_managed")
    v_ok, sp_ok = _make_venv(tmp_path / "v_ok")
    v_lock, sp_lock = _make_venv(tmp_path / "v_lock")
    v_nopip, sp_nopip = _make_venv(tmp_path / "v_nopip")

    _add_dist_info(sp_managed, "aurarouter", "1.0.0")
    ok_dist = _add_dist_info(sp_ok, "aurarouter", "0.9.0")
    _add_dist_info(sp_lock, "aurarouter", "0.8.0")
    _add_dist_info(sp_nopip, "aurarouter", "0.7.0")

    findings = [
        PipInstallFinding(
            app_name="aurarouter",
            package_name="aurarouter",
            installed_version="1.0.0",
            venv_path=str(v_managed),
            site_packages_path=str(sp_managed),
            install_type="wheel",
            classification="managed",
        ),
        PipInstallFinding(
            app_name="aurarouter",
            package_name="aurarouter",
            installed_version="0.9.0",
            venv_path=str(v_ok),
            site_packages_path=str(sp_ok),
            install_type="wheel",
            classification="shadow",
        ),
        PipInstallFinding(
            app_name="aurarouter",
            package_name="aurarouter",
            installed_version="0.8.0",
            venv_path=str(v_lock),
            site_packages_path=str(sp_lock),
            install_type="wheel",
            classification="shadow",
        ),
        PipInstallFinding(
            app_name="aurarouter",
            package_name="aurarouter",
            installed_version="0.7.0",
            venv_path=str(v_nopip),
            site_packages_path=str(sp_nopip),
            install_type="wheel",
            classification="shadow",
        ),
    ]

    def fake_run(cmd, **kwargs):
        exe = Path(cmd[0])
        if "--version" in cmd:
            if "v_nopip" in str(exe):
                return SimpleNamespace(returncode=1, stdout="", stderr="No module named pip")
            return SimpleNamespace(returncode=0, stdout="pip 24.0", stderr="")
        if "uninstall" in cmd:
            if "v_lock" in str(exe):
                raise PermissionError("Access is denied: file locked by running process")
            if "v_ok" in str(exe):
                # Simulate pip uninstall deleting the dist-info directory
                import shutil

                shutil.rmtree(ok_dist)
                return SimpleNamespace(returncode=0, stdout="Successfully uninstalled aurarouter", stderr="")
        raise AssertionError(f"Unexpected subprocess call: {cmd}")

    with patch("aurasprout.installer.pip_audit.subprocess.run", side_effect=fake_run):
        res = remove_pip_installs(findings, scope="all")

    assert len(res.skipped) == 1
    assert Path(res.skipped[0].venv_path).resolve() == v_managed.resolve()
    assert len(res.succeeded) == 1
    assert Path(res.succeeded[0].venv_path).resolve() == v_ok.resolve()
    assert res.succeeded[0].verified is True
    assert len(res.failed) == 2
    err_by_venv = {Path(r.venv_path).name: (r.error or "").lower() for r in res.failed}
    assert "permission denied" in err_by_venv["v_lock"]
    assert "pip is not available" in err_by_venv["v_nopip"]


def test_single_remove_requires_allow_managed_and_verifies_still_present(tmp_path: Path) -> None:
    v_managed, sp_managed = _make_venv(tmp_path / "v_managed")
    _add_dist_info(sp_managed, "grdl", "1.0.0")

    finding = PipInstallFinding(
        app_name="grdl",
        package_name="grdl",
        installed_version="1.0.0",
        venv_path=str(v_managed),
        site_packages_path=str(sp_managed),
        install_type="wheel",
        classification="managed",
    )

    # Without allow_managed=True -> skipped
    res_skip = remove_pip_installs([finding], scope="single", app_name="grdl", venv_path=str(v_managed))
    assert len(res_skip.skipped) == 1

    # With allow_managed=True, simulate pip returning 0 but leaving files behind -> verification fails
    def fake_run(cmd, **kwargs):
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "pip 24.0", "")
        return subprocess.CompletedProcess(cmd, 0, "Successfully uninstalled grdl", "")

    with patch("aurasprout.installer.pip_audit.subprocess.run", side_effect=fake_run):
        res_fail = remove_pip_installs(
            [finding],
            scope="single",
            app_name="grdl",
            venv_path=str(v_managed),
            allow_managed=True,
        )
    assert len(res_fail.failed) == 1
    assert res_fail.failed[0].verified is False
    assert "still present" in (res_fail.failed[0].error or "").lower()


def test_remove_invalid_scope_raises() -> None:
    with pytest.raises(ValueError, match="Unsupported removal scope"):
        remove_pip_installs([], scope="bogus")


def test_server_pip_audit_routes(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths)

    status_code, body = dispatch_api_json(state, "GET", "/api/v1/runtimes/pip-audit/status")
    assert status_code == 200
    assert body["state"] == "idle"

    status_code, body = dispatch_api_json(state, "POST", "/api/v1/runtimes/pip-audit/remove", {"scope": "all"})
    assert status_code == 400
    assert "Run an audit first" in body["detail"]


def test_public_api_exports_and_wrappers(tmp_path: Path) -> None:
    import aurasprout
    from aurasprout.installer import pip_audit

    expected_exports = {
        "CancelToken",
        "PipAuditReport",
        "PipInstallFinding",
        "ProgressCallback",
        "RemovalBatchResult",
        "RemovalItemResult",
        "audit_shadow_installs",
        "remove_shadow_install",
        "remove_shadow_installs",
    }
    assert expected_exports.issubset(set(aurasprout.__all__))
    assert expected_exports.issubset(set(pip_audit.__all__))
    for name in expected_exports:
        assert hasattr(aurasprout, name)

    venv, sp = _make_venv(tmp_path / "venv_api")
    _add_dist_info(sp, "aurarouter", "1.0.0")
    _add_dist_info(sp, "grdl", "2.0.0")

    report = aurasprout.audit_shadow_installs(
        app_name="aurarouter",
        catalog_app_names=["aurarouter", "grdl"],
        venv_paths=[venv],
    )
    assert len(report.findings) == 1
    assert report.findings[0].app_name == "aurarouter"

    # Unmatched single removal returns skipped RemovalItemResult
    unmatched = aurasprout.remove_shadow_install(
        report.findings,
        app_name="nonexistent",
        venv_path=str(venv),
    )
    assert unmatched.status == "skipped"


def test_cli_audit_readonly_and_removal_exit_codes(tmp_path: Path, capsys) -> None:
    from aurasprout.cli import main as cli_main
    from aurasprout.installer.pip_audit import PipAuditReport, RemovalBatchResult, RemovalItemResult

    cell_root = tmp_path / "cell"
    user_root = tmp_path / "user"

    clean_report = PipAuditReport(catalog_apps=["aurarouter"], scanned_venvs=[str(tmp_path / "v1")])
    with patch("aurasprout.cli_audit.audit_shadow_installs", return_value=clean_report):
        rc = cli_main(["--cell-root", str(cell_root), "--user-root", str(user_root), "audit", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["shadowCount"] == 0

    shadow_finding = PipInstallFinding(
        app_name="aurarouter",
        package_name="aurarouter",
        installed_version="0.8.0",
        venv_path=str(tmp_path / "rogue"),
        site_packages_path=str(tmp_path / "rogue" / "Lib" / "site-packages"),
        install_type="editable",
        classification="shadow",
    )
    shadow_report = PipAuditReport(
        findings=[shadow_finding],
        catalog_apps=["aurarouter"],
        scanned_venvs=[str(tmp_path / "rogue")],
    )
    with patch("aurasprout.cli_audit.audit_shadow_installs", return_value=shadow_report):
        rc = cli_main(["--cell-root", str(cell_root), "--user-root", str(user_root), "audit", "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["shadowCount"] == 1

    ok_batch = RemovalBatchResult(
        scope="all",
        results=[
            RemovalItemResult(
                app_name="aurarouter",
                package_name="aurarouter",
                venv_path=str(tmp_path / "rogue"),
                status="removed",
                verified=True,
            )
        ],
    )
    with (
        patch("aurasprout.cli_audit.audit_shadow_installs", return_value=shadow_report),
        patch("aurasprout.cli_audit.remove_shadow_installs", return_value=ok_batch),
    ):
        rc = cli_main(
            [
                "--cell-root",
                str(cell_root),
                "--user-root",
                str(user_root),
                "audit",
                "--remove-shadow",
                "--yes",
                "--json",
            ]
        )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["removal"]["summary"]["removedCount"] == 1

    fail_batch = RemovalBatchResult(
        scope="all",
        results=[
            RemovalItemResult(
                app_name="aurarouter",
                package_name="aurarouter",
                venv_path=str(tmp_path / "rogue"),
                status="blocked",
                verified=False,
                error="active interpreter",
            )
        ],
    )
    with (
        patch("aurasprout.cli_audit.audit_shadow_installs", return_value=shadow_report),
        patch("aurasprout.cli_audit.remove_shadow_installs", return_value=fail_batch),
    ):
        rc = cli_main(
            [
                "--cell-root",
                str(cell_root),
                "--user-root",
                str(user_root),
                "audit",
                "--remove-shadow",
                "--yes",
                "--json",
            ]
        )
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["removal"]["summary"]["blockedCount"] == 1


def test_agentic_skill_includes_audit_workflow_and_parity() -> None:
    repo_root = Path(__file__).resolve().parent.parent.parent
    bundled = (repo_root / "skills" / "aurasprout" / "SKILL.md").read_text(encoding="utf-8")
    agent_copy = (repo_root / ".agents" / "skills" / "aurasprout" / "SKILL.md").read_text(encoding="utf-8")

    assert bundled == agent_copy
    assert "aurasprout audit --json" in bundled
    assert "aurasprout audit --remove-shadow --yes --json" in bundled
    assert "sys.prefix" in bundled
    assert "managed" in bundled and "shadow" in bundled
