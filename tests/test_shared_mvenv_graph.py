"""Tests for versioned shared MVenv profiles, App-MVenv graph, sync, CLI, and Web UI."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from auraseed.mvenv.models import MvenvRecord

from aurasprout.catalog.html_generator import generate_catalog_html
from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.models import AppManifest, MvenvProfileSpec
from aurasprout.cli import main as cli_main
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.ui.server import ManagementServerState, dispatch_api_json


def _make_fake_mvenv_manager(tmp_path: Path) -> MagicMock:
    store: dict[str, MvenvRecord] = {}
    mgr = MagicMock()

    def _create_venv(req):
        env_dir = tmp_path / "mvenvs" / req.name
        py_exe = env_dir / "Scripts" / "python.exe"
        py_exe.parent.mkdir(parents=True, exist_ok=True)
        py_exe.write_text("", encoding="utf-8")
        rec = MvenvRecord(
            name=req.name,
            path=str(env_dir),
            python_path=str(py_exe),
            pip_path="",
            python_version="3.12.8",
            base_interpreter=str(py_exe),
            created_at="2026-12-09T00:00:00Z",
            updated_at="2026-12-09T00:00:00Z",
            packages=list(req.packages or []),
            size_bytes=1024,
            is_sovereign=bool(req.sovereign),
            version=str(getattr(req, "version", "1.0.0") or "1.0.0"),
            metadata=dict(req.tags or {}),
        )
        store[req.name] = rec
        return rec

    def _update_venv(
        name,
        *,
        packages=None,
        constraints=None,
        version=None,
        metadata_updates=None,
        upgrade=True,
    ):
        del constraints, upgrade
        rec = store[name]
        if packages:
            for p in packages:
                if p not in rec.packages:
                    rec.packages.append(p)
        if version:
            rec.version = version
        if metadata_updates:
            rec.metadata.update(metadata_updates)
        return rec

    def _delete_venv(name):
        return store.pop(name, None) is not None

    mgr.create_venv.side_effect = _create_venv
    mgr.update_venv.side_effect = _update_venv
    mgr.delete_venv.side_effect = _delete_venv
    mgr.get_venv.side_effect = lambda name: store.get(name)
    mgr.list_venvs.side_effect = lambda: list(store.values())
    mgr.verify_venv.side_effect = lambda name: (
        {"valid": True, "name": name, "python_path": store[name].python_path, "python_version": "3.12.8"}
        if name in store
        else {"valid": False, "error": "not found"}
    )
    mgr.discover_interpreters.return_value = []
    return mgr


def _make_manifest(app_id: str, mvenv_name: str = "auracore") -> AppManifest:
    return AppManifest.from_dict(
        {
            "appId": app_id,
            "name": app_id,
            "version": "1.0.0",
            "distribution": {
                "managedVenvName": mvenv_name,
                "compatibleMvenvs": [mvenv_name],
                "mvenvVersion": "1.0.0",
            },
        }
    )


def test_shared_mvenv_installed_once_reused_and_guarded_on_uninstall(tmp_path: Path, monkeypatch) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = _make_fake_mvenv_manager(tmp_path)
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    monkeypatch.setattr(engine, "_install_dependencies_and_source", lambda *a, **kw: None)

    for app_id in ("auraseed", "aurasprout", "aurarouter", "auracode"):
        app_src = tmp_path / "src" / app_id
        app_src.mkdir(parents=True)
        (app_src / "app.manifest.json").write_text(
            json.dumps(_make_manifest(app_id).to_dict()), encoding="utf-8"
        )
        rec = engine.install_from_directory(app_src)
        assert rec.mvenv_name == "auracore"

    # Created ONCE, reused for all 4 apps
    assert mvenv_mgr.create_venv.call_count == 1
    assert [r.name for r in mvenv_mgr.list_venvs()] == ["auracore"]

    graph = engine.get_mvenv_graph()
    assert len(graph["mvenvs"]) == 1
    assert graph["mvenvs"][0]["appIds"] == ["auracode", "aurarouter", "auraseed", "aurasprout"]
    assert graph["mvenvs"][0]["shared"] is True
    assert all(a["status"] == "linked" for a in graph["apps"])

    # Uninstalling 3 apps with remove_mvenv=True must NOT delete shared 'auracore'
    for app_id in ("auracode", "aurarouter", "auraseed"):
        assert engine.uninstall_app(app_id, remove_mvenv=True) is True
        assert mvenv_mgr.get_venv("auracore") is not None

    # Uninstalling the last app DOES delete 'auracore'
    assert engine.uninstall_app("aurasprout", remove_mvenv=True) is True
    assert mvenv_mgr.get_venv("auracore") is None


def test_versioned_mvenv_profile_sync_and_catalog_html(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    cat_dir = tmp_path / "catalog"
    cat_mgr = SproutCatalogManager(catalog_dir=cat_dir, base_url="https://example.test/catalog", paths=paths)

    spec_v1 = MvenvProfileSpec(
        name="auracore",
        version="1.0.0",
        description="Shared AuraCore runtime",
        python_version=">=3.12,<3.15",
        preferred_python="3.12",
        packages=["pydantic>=2.0.0"],
        constraints=["pydantic>=2.0.0,<3.0.0"],
        compatible_apps=["auracode", "aurarouter", "auraseed", "aurasprout"],
    )
    entry_v1 = cat_mgr.publish_mvenv_profile(spec_v1)
    assert entry_v1["version"] == "1.0.0"

    html_out = generate_catalog_html(cat_mgr.manifest)
    assert "Shared MVenv:" in html_out
    assert "auracore" in html_out

    mvenv_mgr = _make_fake_mvenv_manager(tmp_path)
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)

    sync1 = engine.sync_mvenv("auracore", source=str(cat_dir))
    assert sync1["action"] == "created"
    assert sync1["version"] == "1.0.0"

    # Publish v1.1.0 update to catalog
    spec_v2 = MvenvProfileSpec(
        name="auracore",
        version="1.1.0",
        packages=["pydantic>=2.0.0", "httpx>=0.25.0"],
        compatible_apps=["auracode", "aurarouter", "auraseed", "aurasprout"],
    )
    cat_mgr.publish_mvenv_profile(spec_v2)

    graph_before = engine.get_mvenv_graph(catalog_profiles=cat_mgr.list_mvenv_profiles())
    assert graph_before["mvenvs"][0]["updateAvailable"] is True
    assert graph_before["mvenvs"][0]["catalogVersion"] == "1.1.0"

    sync2 = engine.sync_mvenv("auracore", source=str(cat_dir))
    assert sync2["action"] == "updated"
    assert sync2["version"] == "1.1.0"

    sync3 = engine.sync_mvenv("auracore", source=str(cat_dir))
    assert sync3["action"] == "up_to_date"


def test_web_ui_graph_sync_relink_and_delete_guard(tmp_path: Path, monkeypatch) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = _make_fake_mvenv_manager(tmp_path)
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    monkeypatch.setattr(engine, "_install_dependencies_and_source", lambda *a, **kw: None)

    cat_dir = tmp_path / "catalog"
    cat_mgr = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)
    cat_mgr.publish_mvenv_profile(
        MvenvProfileSpec(name="auracore", version="1.0.0", compatible_apps=["auracode", "auraseed"])
    )

    for app_id in ("auracode", "auraseed"):
        app_src = tmp_path / "src" / app_id
        app_src.mkdir(parents=True)
        (app_src / "app.manifest.json").write_text(
            json.dumps(_make_manifest(app_id).to_dict()), encoding="utf-8"
        )
        engine.install_from_directory(app_src)

    # Create a second mvenv for relinking test
    mvenv_mgr.create_venv(SimpleNamespace(name="alt-env", packages=[], sovereign=True, tags={}, version="1.0.0"))

    state = ManagementServerState(
        paths=paths,
        catalog_manager=cat_mgr,
        mvenv_manager=mvenv_mgr,
        installer=engine,
    )

    code, graph = dispatch_api_json(state, "GET", "/api/v1/runtimes/graph")
    assert code == 200
    assert len(graph["apps"]) == 2

    # Shared delete guard returns 409 Conflict
    code, err = dispatch_api_json(state, "DELETE", "/api/v1/runtimes/mvenvs/auracore")
    assert code == 409
    assert err["error"] == "SharedMvenvInUse"

    # Relink auracode -> alt-env
    code, relinked = dispatch_api_json(
        state,
        "POST",
        "/api/v1/runtimes/mvenvs/relink",
        {"appId": "auracode", "targetMvenv": "alt-env"},
    )
    assert code == 200
    assert relinked["mvenvName"] == "alt-env"

    # Verify endpoint
    code, ver = dispatch_api_json(state, "POST", "/api/v1/runtimes/mvenvs/auracore/verify", {})
    assert code == 200
    assert ver["valid"] is True


def test_cli_mvenv_define_and_graph(tmp_path: Path, capsys) -> None:
    out_yaml = tmp_path / "auracore.yaml"
    rc = cli_main(
        [
            "--cell-root",
            str(tmp_path / "cell"),
            "--user-root",
            str(tmp_path / "user"),
            "mvenv",
            "define",
            "auracore",
            "--version",
            "1.2.0",
            "--compatible-apps",
            "auracode",
            "aurarouter",
            "--out",
            str(out_yaml),
            "--json",
        ]
    )
    assert rc == 0
    assert out_yaml.is_file()
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile"]["version"] == "1.2.0"

    rc2 = cli_main(
        [
            "--cell-root",
            str(tmp_path / "cell"),
            "--user-root",
            str(tmp_path / "user"),
            "mvenv",
            "graph",
            "--json",
        ]
    )
    assert rc2 == 0
    g_payload = json.loads(capsys.readouterr().out)
    assert "mvenvs" in g_payload and "apps" in g_payload


def test_make_mvenv_from_catalog_and_auto_resolve_on_per_app_delete(
    tmp_path: Path, monkeypatch
) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mvenv_mgr = _make_fake_mvenv_manager(tmp_path)
    engine = SproutInstallerEngine(paths=paths, mvenv_manager=mvenv_mgr)
    monkeypatch.setattr(engine, "_install_dependencies_and_source", lambda *a, **kw: None)

    # 1. Install auracode with a per-app mvenv 'sprout-auracode'
    app_src = tmp_path / "src" / "auracode"
    app_src.mkdir(parents=True)
    (app_src / "app.manifest.json").write_text(
        json.dumps(_make_manifest("auracode", mvenv_name="auracore").to_dict()), encoding="utf-8"
    )
    rec = engine.install_from_directory(app_src, mvenv_name="sprout-auracode")
    assert rec.mvenv_name == "sprout-auracode"

    # 2. Catalog has curated 'auracore' profile
    cat_dir = tmp_path / "catalog"
    cat_mgr = SproutCatalogManager(catalog_dir=cat_dir, paths=paths)
    cat_mgr.publish_mvenv_profile(
        MvenvProfileSpec(
            name="auracore",
            version="1.0.0",
            compatible_apps=["auracode", "aurarouter", "auraseed", "aurasprout"],
        )
    )

    state = ManagementServerState(
        paths=paths,
        catalog_manager=cat_mgr,
        mvenv_manager=mvenv_mgr,
        installer=engine,
    )

    # 3. Fetch profiles from catalog and 'Make MVenv'
    code, graph = dispatch_api_json(state, "GET", f"/api/v1/runtimes/graph?source={cat_dir}")
    assert code == 200
    assert any(p["name"] == "auracore" and not p["installed"] for p in graph["availableProfiles"])

    code, sync_res = dispatch_api_json(
        state,
        "POST",
        "/api/v1/runtimes/mvenvs/sync",
        {"name": "auracore", "source": str(cat_dir)},
    )
    assert code == 200
    assert sync_res["action"] == "created"

    # 4. Delete app-specific 'sprout-auracode' -> 409 offers resolution, ?relink=1 executes it
    code, plan_res = dispatch_api_json(state, "DELETE", "/api/v1/runtimes/mvenvs/sprout-auracode")
    assert code == 409
    assert plan_res["allResolvable"] is True
    assert plan_res["resolutions"] == [
        {"appId": "auracode", "fromMvenv": "sprout-auracode", "toMvenv": "auracore"}
    ]

    code, del_res = dispatch_api_json(
        state, "DELETE", "/api/v1/runtimes/mvenvs/sprout-auracode?relink=1"
    )
    assert code == 200
    assert del_res["deleted"] is True
    assert del_res["relinkedApps"] == [
        {"appId": "auracode", "fromMvenv": "sprout-auracode", "toMvenv": "auracore"}
    ]
    assert engine.registry.get("auracode").mvenv_name == "auracore"


