"""Tests for optional contract dependencies, install pre-flight, and linking."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.contract_resolver import (
    plan_app_dependencies,
    resolve_contract_graph,
)
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry
from aurasprout.ui.server import ManagementServerState, dispatch_api_json


def _register_fake_app(
    tmp_path: Path,
    registry: InstalledAppsRegistry,
    app_id: str,
    version: str,
    manifest: dict,
) -> None:
    install_dir = tmp_path / "apps" / app_id
    ver_dir = install_dir / "versions" / version
    ver_dir.mkdir(parents=True, exist_ok=True)
    (ver_dir / "app.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    registry.register(
        InstalledAppRecord(
            app_id=app_id,
            name=manifest.get("name", app_id),
            version=version,
            install_path=str(install_dir),
            channel="stable",
        )
    )


def _sample_catalog_entries() -> list[dict]:
    return [
        {
            "appId": "auracode",
            "version": "1.2.0",
            "sourceUrl": "https://example.test/catalog",
            "name": "AuraCode",
            "description": "AI coding assistant",
            "manifest": {
                "appId": "auracode",
                "version": "1.2.0",
                "providesContracts": [{"id": "auracore.code", "version": "1.2.0"}],
                "dependencies": [
                    {
                        "contractId": "auracore.router",
                        "version": ">=0.7.0",
                        "preferredImplementationAppId": "aurarouter",
                        "optional": True,
                    }
                ],
            },
        },
        {
            "appId": "aurarouter",
            "version": "0.7.0",
            "sourceUrl": "https://example.test/catalog",
            "name": "AuraRouter",
            "description": "MCP routing fabric",
            "manifest": {
                "appId": "aurarouter",
                "version": "0.7.0",
                "providesContracts": [{"id": "auracore.router", "version": "0.7.0"}],
                "dependencies": [
                    {
                        "contractId": "auracore.benchwarmer",
                        "version": ">=0.1.0",
                        "preferredImplementationAppId": "benchwarmer",
                        "optional": True,
                    }
                ],
            },
        },
        {
            "appId": "benchwarmer",
            "version": "0.1.2",
            "sourceUrl": "https://example.test/catalog",
            "name": "BenchWarmer",
            "description": "Offline LLM benchmark oracle",
            "manifest": {
                "appId": "benchwarmer",
                "version": "0.1.2",
                "providesContracts": [{"id": "auracore.benchwarmer", "version": "0.1.2"}],
            },
        },
    ]


def test_optional_contract_is_non_blocking_while_required_fails(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    reg = InstalledAppsRegistry(paths=paths)

    _register_fake_app(
        tmp_path,
        reg,
        "opt-app",
        "1.0.0",
        {
            "appId": "opt-app",
            "version": "1.0.0",
            "dependencies": [
                {"contractId": "auracore.router", "version": ">=0.7.0", "optional": True}
            ],
        },
    )
    _register_fake_app(
        tmp_path,
        reg,
        "req-app",
        "1.0.0",
        {
            "appId": "req-app",
            "version": "1.0.0",
            "dependencies": [
                {"contractId": "auracore.router", "version": ">=0.7.0", "optional": False}
            ],
        },
    )

    opt_comp = resolve_contract_graph("opt-app", reg)
    assert opt_comp.ok is True
    assert opt_comp.unresolved_contracts == []
    assert any(c.kind == "optional-unsatisfied" and c.severity == "warning" for c in opt_comp.conflicts)

    req_comp = resolve_contract_graph("req-app", reg)
    assert req_comp.ok is False
    assert "auracore.router" in req_comp.unresolved_contracts


def test_plan_app_dependencies_direct_and_transitive_statuses(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    reg = InstalledAppsRegistry(paths=paths)
    entries = _sample_catalog_entries()
    root_manifest = entries[0]["manifest"]

    # Case 1: nothing installed -> both direct & transitive install_available in topo order
    plan1 = plan_app_dependencies(root_manifest, reg, catalog_entries=entries)
    assert [e.app_id for e in plan1.entries] == ["benchwarmer", "aurarouter"]
    by_id = {e.app_id: e for e in plan1.entries}
    assert set(by_id) == {"aurarouter", "benchwarmer"}
    assert by_id["aurarouter"].status == "install_available"
    assert by_id["aurarouter"].optional is True
    assert by_id["aurarouter"].required_by == "auracode"
    assert by_id["benchwarmer"].status == "install_available"
    assert by_id["benchwarmer"].required_by == "aurarouter"

    # Case 2: aurarouter already installed & compatible -> installed (will link), benchwarmer install_available
    _register_fake_app(tmp_path, reg, "aurarouter", "0.7.0", entries[1]["manifest"])
    plan2 = plan_app_dependencies(root_manifest, reg, catalog_entries=entries)
    by_id2 = {e.app_id: e for e in plan2.entries}
    assert by_id2["aurarouter"].status == "installed"
    assert by_id2["aurarouter"].compatible is True
    assert by_id2["benchwarmer"].status == "install_available"

    # Case 3: aurarouter installed with incompatible older version -> upgrade_available
    _register_fake_app(
        tmp_path,
        reg,
        "aurarouter",
        "0.5.0",
        {
            "appId": "aurarouter",
            "version": "0.5.0",
            "providesContracts": [{"id": "auracore.router", "version": "0.5.0"}],
        },
    )
    plan3 = plan_app_dependencies(root_manifest, reg, catalog_entries=entries)
    by_id3 = {e.app_id: e for e in plan3.entries}
    assert by_id3["aurarouter"].status == "upgrade_available"
    assert by_id3["aurarouter"].compatible is False
    assert by_id3["aurarouter"].available_version == "0.7.0"


def test_preflight_api_and_install_links_existing_without_reinstalling(
    tmp_path: Path, monkeypatch
) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths)
    entries = _sample_catalog_entries()

    # Register aurarouter as already installed & compatible
    _register_fake_app(tmp_path, state.registry, "aurarouter", "0.7.0", entries[1]["manifest"])
    monkeypatch.setattr(state, "_collect_catalog_preflight_entries", lambda **kw: entries)

    status, payload = dispatch_api_json(
        state,
        "POST",
        "/api/v1/apps/install/preflight",
        {"appId": "auracode", "source": "https://example.test/catalog"},
    )
    assert status == 200
    assert payload["appId"] == "auracode"
    by_id = {e["appId"]: e for e in payload["entries"]}
    assert by_id["aurarouter"]["status"] == "installed"
    assert by_id["benchwarmer"]["status"] == "install_available"

    installed_calls: list[str] = []

    def _fake_install_from_catalog(**kwargs):
        installed_calls.append(kwargs["app_id"])
        rec = MagicMock()
        rec.app_id = kwargs["app_id"]
        rec.version = kwargs.get("version") or "1.0.0"
        rec.to_summary_dict.return_value = {"appId": rec.app_id, "version": rec.version}
        return rec

    monkeypatch.setattr(state.installer, "install_from_catalog", _fake_install_from_catalog)

    # Request both aurarouter (already installed) and benchwarmer (not installed)
    summary = state._perform_install(
        {
            "appId": "auracode",
            "source": "https://example.test/catalog",
            "installDeps": ["aurarouter", "benchwarmer"],
        }
    )
    # aurarouter MUST NOT be reinstalled! Only benchwarmer and auracode are installed.
    assert installed_calls == ["benchwarmer", "auracode"]
    assert any(d["appId"] == "benchwarmer" and d["status"] == "installed" for d in summary["installedDependencies"])
    assert any(d["appId"] == "aurarouter" and d["status"] == "linked" for d in summary["linkedDependencies"])


def test_resolve_mvenv_profile_accepts_crlf_lf_normalization_only(tmp_path: Path) -> None:
    import hashlib
    import pytest
    from aurasprout.catalog.manager import SproutCatalogManager
    from aurasprout.catalog.models import MvenvProfileSpec
    from aurasprout.contracts.paths import SproutPaths

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    cat_dir = tmp_path / "cat"
    mgr = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)
    spec = MvenvProfileSpec(name="auracore", version="1.1.0", python_version="3.14", packages=["httpx"])
    mgr.publish_mvenv_profile(spec)

    # Simulate catalog.json recorded with CRLF SHA while Git checkout serves LF bytes
    yaml_path = cat_dir / "mvenvs" / "auracore.yaml"
    lf_bytes = yaml_path.read_bytes().replace(b"\r\n", b"\n")
    crlf_bytes = lf_bytes.replace(b"\n", b"\r\n")
    yaml_path.write_bytes(lf_bytes)
    mgr.manifest.custom["mvenvs"]["auracore"]["sha256"] = hashlib.sha256(crlf_bytes).hexdigest()
    mgr.save()

    resolved = mgr.resolve_mvenv_profile(str(cat_dir), "auracore")
    assert resolved is not None
    assert resolved.name == "auracore"

    # Real content tampering must still fail
    yaml_path.write_bytes(lf_bytes + b"\n# tampered\n")
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        mgr.resolve_mvenv_profile(str(cat_dir), "auracore")


def test_stop_running_tray_never_tree_kills_or_kills_parent(tmp_path: Path, monkeypatch) -> None:
    import os
    from aurasprout.contracts.paths import SproutPaths
    from aurasprout.ui import tray

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    monkeypatch.setattr(tray, "is_tray_running", lambda p=None: 99999)
    monkeypatch.setattr(tray, "_find_tray_pids_windows", lambda: [os.getppid(), os.getpid(), 99999])
    monkeypatch.setattr(tray, "_wait_for_pid_exit", lambda pid, timeout=5.0: True)

    calls: list[list[str]] = []

    class _Res:
        returncode = 0

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _Res()

    monkeypatch.setattr(tray.subprocess, "run", _fake_run)
    monkeypatch.setattr(tray.os, "name", "nt")

    assert tray.stop_running_tray(paths) is True
    assert len(calls) == 1
    assert calls[0] == ["taskkill", "/PID", "99999", "/F"]
    assert "/T" not in calls[0]
