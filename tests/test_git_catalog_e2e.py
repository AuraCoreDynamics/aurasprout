"""End-to-end tests for Git-backed AuraSprout catalogs (clone, pull, update, push, API)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from auraseed.mvenv.manager import MvenvManager
from auraseed.mvenv.models import MvenvCreateRequest

from aurasprout.catalog.git_catalog import is_git_source, parse_git_source
from aurasprout.catalog.manager import SproutCatalogManager
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.cli import main as cli_main
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.engine import SproutInstallerEngine
from aurasprout.ui.server import ManagementServerState, SproutManagementServer


def _git(args: list[str], cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        shell=False,
        check=True,
    )
    return proc.stdout.strip()


def _create_sample_app(root: Path, app_id: str, version: str, greeting: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    pkg = root / app_id.replace("-", "_")
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        f'__version__ = "{version}"\nGREETING = "{greeting}"\n',
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text(
        f"[project]\nname = '{app_id}'\nversion = '{version}'\n",
        encoding="utf-8",
    )
    (root / "app.manifest.json").write_text(
        json.dumps(
            {
                "$schema": "https://auragrid.io/schemas/app.manifest.schema.json",
                "appId": app_id,
                "name": f"{app_id} ({version})",
                "version": version,
                "description": f"Git catalog test app {app_id}",
                "services": [
                    {
                        "masId": f"{app_id}-svc",
                        "displayName": f"{app_id} Service",
                        "mode": "LocalOnly",
                        "runtime": "Python",
                        "pythonConfig": {
                            "pythonExecutable": "python",
                            "arguments": "-c 'print(1)'",
                        },
                    }
                ],
                "distribution": {"channels": ["stable"], "tags": ["git-e2e"]},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return root


def _init_bare_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(["init", "--bare", "--initial-branch=main", str(path)])
    return path


def test_git_source_detection_and_arg_safety(tmp_path: Path) -> None:
    bare = _init_bare_repo(tmp_path / "catalog-bare.git")
    plain_dir = tmp_path / "plain_catalog"
    plain_dir.mkdir()
    (plain_dir / "catalog.json").write_text("{}", encoding="utf-8")

    assert is_git_source("https://git.corp.local/apps/catalog.git")
    assert is_git_source("git+https://git.corp.local/apps/catalog#release")
    assert is_git_source("ssh://git@gitlab.internal/team/catalog.git")
    assert is_git_source("git@gitlab.internal:team/catalog.git")
    assert is_git_source(str(bare))
    assert is_git_source(bare.as_uri())
    assert not is_git_source(str(plain_dir))
    assert not is_git_source("https://example.com/catalog")

    url, br = parse_git_source("git+https://git.corp.local/apps/catalog.git#main")
    assert url == "https://git.corp.local/apps/catalog.git"
    assert br == "main"

    with pytest.raises(ValueError):
        parse_git_source("--upload-pack=evil")


def test_e2e_git_catalog_push_pull_install_and_api_refresh(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Full E2E: bare git remote -> publisher push_git -> API source attach -> update/push -> pull/API/install."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("AURASEED_DISABLE_SHORTCUTS", "1")
    monkeypatch.setenv("AURASPROUT_BASE_PYTHON", sys.executable)

    bare_remote = _init_bare_repo(tmp_path / "remote" / "team-catalog.git")

    # 1. Publisher creates a catalog, publishes v1.0.0, and pushes it to the bare Git repo
    pub_paths = SproutPaths(cell_root=tmp_path / "pub_cell", user_root=tmp_path / "pub_user")
    pub_cat = SproutCatalogManager(catalog_dir=tmp_path / "pub_catalog", paths=pub_paths)
    app_v1 = _create_sample_app(tmp_path / "src_v1", "git-demo", "1.0.0", "hello-v1")
    pub_cat.publish_source_directory(app_v1, channel="stable", changelog="initial v1")
    push1 = pub_cat.push_git(
        remote_url=str(bare_remote),
        branch="main",
        commit_message="publish git-demo 1.0.0",
    )
    assert push1["action"] == "push"
    assert push1["changed"] is True
    assert push1["commitSha"]
    assert push1["appCount"] == 1

    # 2. Consumer node attaches the Git repo (filesystem path & file:// URI) and starts local API
    cons_paths = SproutPaths(cell_root=tmp_path / "cons_cell", user_root=tmp_path / "cons_user")
    cons_sources = CatalogSourcesRegistry(paths=cons_paths)
    attached = cons_sources.attach_source(
        str(bare_remote), label="Offline GitLab Catalog", branch="main"
    )
    assert attached["kind"] == "git"
    assert attached["branch"] == "main"

    mvenv_mgr = MvenvManager(tmp_path / "cons_mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-git-demo", base_python=sys.executable, sovereign=False)
    )
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-git-extra", base_python=sys.executable, sovereign=False)
    )

    token = "test-git-catalog-token"
    state = ManagementServerState(
        paths=cons_paths,
        bootstrap_token=token,
        sources_registry=cons_sources,
        mvenv_manager=mvenv_mgr,
    )
    with SproutManagementServer(state=state, host="127.0.0.1", port=0) as srv:
        with httpx.Client(base_url=srv.base_url, timeout=60.0) as client:
            auth = client.post("/api/v1/auth/session", json={"token": token})
            assert auth.status_code == 200
            headers = {"X-CSRF-Token": auth.json()["csrfToken"]}

            # Verify initial catalog query sees git-demo 1.0.0 from the Git source
            cat1 = client.get("/api/v1/catalog", headers=headers)
            assert cat1.status_code == 200
            apps1 = {a["appId"]: a for a in cat1.json()["apps"]}
            assert apps1["git-demo"]["latestVersion"] == "1.0.0"

            # Verify local /catalog/apps/git-demo/download streams verified bundle from Git source
            dl1 = client.get("/api/v1/catalog/apps/git-demo/download", headers=headers)
            assert dl1.status_code == 200 and len(dl1.content) > 0

            # 3. Publisher releases git-demo 1.1.0 + second app git-extra 0.2.0 and pushes to Git
            app_v2 = _create_sample_app(tmp_path / "src_v2", "git-demo", "1.1.0", "hello-v2")
            pub_cat.publish_source_directory(app_v2, channel="stable", changelog="upgrade to 1.1.0")
            app_extra = _create_sample_app(tmp_path / "src_extra", "git-extra", "0.2.0", "extra")
            pub_cat.publish_source_directory(app_extra, channel="stable", changelog="new extra app")
            push2 = pub_cat.push_git(commit_message="publish git-demo 1.1.0 and git-extra 0.2.0")
            assert push2["changed"] is True
            assert push2["commitSha"] != push1["commitSha"]

            # 4. Trigger pull via API & verify /api/v1/catalog immediately reflects v1.1.0 + git-extra
            pull_resp = client.post("/api/v1/catalog/pull", json={}, headers=headers)
            assert pull_resp.status_code == 200
            synced = pull_resp.json()["syncedSources"]
            assert any(
                "git-demo" in s.get("apps", []) and "git-extra" in s.get("apps", []) for s in synced
            )

            cat2 = client.get("/api/v1/catalog", headers=headers)
            assert cat2.status_code == 200
            apps2 = {a["appId"]: a for a in cat2.json()["apps"]}
            assert apps2["git-demo"]["latestVersion"] == "1.1.0"
            assert apps2["git-extra"]["latestVersion"] == "0.2.0"

            # 5. Also pull directly into SproutCatalogManager's local catalog_dir via /api/v1/catalog/pull
            pull_local = client.post(
                "/api/v1/catalog/pull",
                json={"source": bare_remote.as_uri(), "branch": "main"},
                headers=headers,
            )
            assert pull_local.status_code == 200
            assert pull_local.json()["pulledLocal"]["appCount"] == 2

            # Verify /catalog/catalog.json served by the local AuraSprout API reflects pulled updates
            static_cat = client.get("/catalog/catalog.json")
            assert static_cat.status_code == 200
            static_apps = static_cat.json()["apps"]
            assert static_apps["git-demo"]["latestVersion"] == "1.1.0"
            assert static_apps["git-extra"]["latestVersion"] == "0.2.0"

            # Verify installing git-demo@1.1.0 through local API succeeds
            inst = client.post(
                "/api/v1/apps/install",
                json={"appId": "git-demo", "version": "1.1.0"},
                headers=headers,
            )
            assert inst.status_code == 200
            assert inst.json()["appId"] == "git-demo"
            assert inst.json()["version"] == "1.1.0"

    # 6. Verify CLI `catalog pull` + `catalog git-push` + direct installer install_from_catalog(git_url)
    cli_pull_dir = tmp_path / "cli_pulled_catalog"
    assert (
        cli_main(
            [
                "--user-root",
                str(cons_paths.user_root),
                "catalog",
                "pull",
                str(bare_remote),
                "--catalog-dir",
                str(cli_pull_dir),
                "--branch",
                "main",
                "--json",
            ]
        )
        == 0
    )
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["appCount"] == 2
    assert "git-demo" in cli_out["apps"]

    engine = SproutInstallerEngine(paths=cons_paths, mvenv_manager=mvenv_mgr)
    rec_extra = engine.install_from_catalog(
        source=bare_remote.as_uri(),
        app_id="git-extra",
        version="0.2.0",
        channel="stable",
    )
    assert rec_extra.app_id == "git-extra"
    assert rec_extra.version == "0.2.0"
