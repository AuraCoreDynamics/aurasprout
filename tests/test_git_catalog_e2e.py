"""End-to-end tests for Git-backed AuraSprout catalogs (clone, pull, update, push, API)."""

from __future__ import annotations

import json
import os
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
    assert is_git_source("https://github.com/AuraCoreDynamics/aurasprout-catalog")
    assert is_git_source("git+https://git.corp.local/apps/catalog#release")
    assert is_git_source("ssh://git@gitlab.internal/team/catalog.git")
    assert is_git_source("git@gitlab.internal:team/catalog.git")
    assert is_git_source(str(bare))
    assert is_git_source(bare.as_uri())
    assert not is_git_source(str(plain_dir))
    assert not is_git_source("https://example.com/catalog")
    assert not is_git_source("https://github.com/AuraCoreDynamics/aurasprout-catalog/releases/download/v1/catalog.json")
    assert not is_git_source("https://auracoredynamics.github.io/aurasprout-catalog")

    from aurasprout.catalog.git_catalog import _ensure_dulwich_ssl_certs

    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("SSL_CERT_FILE", raising=False)
        ca_path = _ensure_dulwich_ssl_certs()
        assert ca_path is not None
        assert Path(ca_path).is_file()
        assert os.environ.get("SSL_CERT_FILE") == ca_path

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
    cons_sources = CatalogSourcesRegistry(paths=cons_paths, default_source_url=str(bare_remote))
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


def test_e2e_git_hosted_editable_app_catalog_and_desktop_hub(
    tmp_path: Path, monkeypatch
) -> None:
    """E2E: publish Git-hosted app to remote Git catalog, install as editable workspace, update, and verify Desktop Hub."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("AURASEED_DISABLE_SHORTCUTS", "1")
    monkeypatch.setenv("AURASPROUT_BASE_PYTHON", sys.executable)

    # 1. Create a Git-hosted application repository (bare remote + initial commit)
    app_remote = _init_bare_repo(tmp_path / "remotes" / "editable-app.git")
    app_seed = _create_sample_app(tmp_path / "app_seed", "editable-app", "0.1.0", "live-v1")
    (app_seed / "pyproject.toml").write_text(
        "[build-system]\nrequires = ['setuptools']\nbuild-backend = 'setuptools.build_meta'\n"
        "[project]\nname = 'editable-app'\nversion = '0.1.0'\n"
        "[tool.setuptools]\npackages = ['editable_app']\n",
        encoding="utf-8",
    )
    _git(["init", "--initial-branch=main"], cwd=app_seed)
    _git(["config", "user.name", "Test Author"], cwd=app_seed)
    _git(["config", "user.email", "test@auracore.local"], cwd=app_seed)
    _git(["add", "-A"], cwd=app_seed)
    _git(["commit", "-m", "initial commit"], cwd=app_seed)
    _git(["remote", "add", "origin", str(app_remote)], cwd=app_seed)
    _git(["push", "-u", "origin", "main"], cwd=app_seed)

    # 2. Create an empty bare Git catalog remote (simulating a fresh GitHub catalog repo)
    cat_remote = _init_bare_repo(tmp_path / "remotes" / "public-catalog.git")

    pub_paths = SproutPaths(cell_root=tmp_path / "pub_cell", user_root=tmp_path / "pub_user")
    pub_mgr = SproutCatalogManager(paths=pub_paths)
    work_mgr = pub_mgr.open_writable_catalog(str(cat_remote), branch="main")
    ver_entry = work_mgr.publish_git_app(
        str(app_remote),
        branch="main",
        channel="stable",
        changelog="Initial Git source release",
    )
    assert ver_entry.is_git is True
    assert ver_entry.source_type == "git"
    assert ver_entry.git_url == str(app_remote)
    assert ver_entry.git_ref == "main"
    assert ver_entry.git_commit_sha

    # Verify catalog.json validates against auragrid-api catalog.schema.json
    schema_path = (
        Path(__file__).resolve().parents[2] / "auragrid-api" / "schemas" / "catalog.schema.json"
    )
    if schema_path.is_file():
        from jsonschema import Draft7Validator, FormatChecker

        catalog_schema = json.loads(schema_path.read_text(encoding="utf-8"))
        catalog_data = json.loads((work_mgr.catalog_dir / "catalog.json").read_text(encoding="utf-8"))
        Draft7Validator(catalog_schema, format_checker=FormatChecker()).validate(catalog_data)
    html_text = (work_mgr.catalog_dir / "index.html").read_text(encoding="utf-8")
    assert "Git Repo" in html_text
    assert "Download .apkg" not in html_text

    push_res = work_mgr.push_git(remote_url=str(cat_remote), branch="main", commit_message="add editable-app")
    assert push_res["appCount"] == 1

    # 3. Consumer connects to the Git catalog and installs editable-app
    cons_paths = SproutPaths(cell_root=tmp_path / "cons_cell", user_root=tmp_path / "cons_user")
    mvenv_mgr = MvenvManager(tmp_path / "cons_mvenvs")
    mvenv_mgr.create_venv(
        MvenvCreateRequest(name="sprout-editable-app", base_python=sys.executable, sovereign=False)
    )
    engine = SproutInstallerEngine(paths=cons_paths, mvenv_manager=mvenv_mgr)
    rec = engine.install_from_catalog(
        source=str(cat_remote),
        app_id="editable-app",
        channel="stable",
    )
    assert rec.attached_mode == "workspace"
    assert rec.source_path is not None
    cloned_src = Path(rec.source_path)
    assert (cloned_src / ".git").is_dir()
    assert rec.repository_url == str(app_remote)

    # Verify editable install: modifying cloned_src/editable_app/__init__.py takes effect immediately
    probe = subprocess.run(
        [rec.python_path, "-c", "import editable_app; print(editable_app.GREETING)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.strip() == "live-v1"

    init_file = cloned_src / "editable_app" / "__init__.py"
    init_file.write_text('__version__ = "0.1.0"\nGREETING = "edited-locally"\n', encoding="utf-8")
    probe2 = subprocess.run(
        [rec.python_path, "-c", "import editable_app; print(editable_app.GREETING)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe2.stdout.strip() == "edited-locally"

    # Dirty local checkout protects user edits on catalog update
    with pytest.raises(RuntimeError, match="uncommitted local changes"):
        engine.install_from_catalog(source=str(cat_remote), app_id="editable-app", channel="stable")

    # Commit local change or test Desktop Hub panel wiring if Tkinter is available
    try:
        import tkinter as tk
    except (ImportError, ModuleNotFoundError):
        return
    try:
        root = tk.Tk()
    except tk.TclError:
        return

    from aurasprout.ui.desktop import SproutDesktopHub

    hub = None
    try:
        hub = SproutDesktopHub(
            root=root, paths=pub_paths, mvenv_manager=mvenv_mgr, installer_engine=engine
        )
        assert hub.catalog_panel.show_manage_actions is True
        hub.sources_registry.attach_source(str(cat_remote), label="Public Git Catalog", branch="main", set_default=True)
        hub.refresh_sources(select_url=str(cat_remote))
        hub.catalog_panel._on_catalog_loaded(work_mgr.manifest, str(cat_remote), work_dir=work_mgr.catalog_dir)
        assert "editable-app" in hub.catalog_tree.get_children()
        hub.catalog_tree.selection_set("editable-app")
        hub.catalog_panel._on_catalog_app_selected()
        ver_children = list(hub.catalog_versions_tree.get_children())
        assert ver_children == ["0.1.0"]
        ver_vals = hub.catalog_versions_tree.item("0.1.0", "values")
        assert ver_vals[2] == "git"
        assert hub.catalog_panel.install_editable_var.get() is True

        # Verify animated busy indicator & progress bar toggle cleanly
        hub._set_busy(True, "Syncing Git catalog...")
        root.update_idletasks()
        assert hub._busy_count == 1
        assert hub.status_var.get() == "Syncing Git catalog..."
        assert hub.progress_bar.winfo_manager() == "pack"
        hub._set_busy(False)
        root.update_idletasks()
        assert hub._busy_count == 0
        assert hub.progress_bar.winfo_manager() == ""
    finally:
        import gc

        if hub is not None:
            hub.close()
        else:
            root.destroy()
        del hub, root
        gc.collect()


def test_e2e_aurasprout_catalog_self_update_from_git(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """E2E: standalone AuraSprout checks attached Git catalog and self-updates 0.2.0 -> 0.2.1."""
    import shutil
    from aurasprout.installer.self_install import (
        check_self_update,
        install_standalone,
        self_update_from_catalog,
    )

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("AURASEED_DISABLE_SHORTCUTS", "1")

    repo_root = Path(__file__).resolve().parents[1]
    sibling_seed = repo_root.parent / "auraseed"

    # Stage a Git repo for aurasprout at 0.2.0 -> push -> bump to 0.2.1 -> push
    sprout_remote = _init_bare_repo(tmp_path / "remotes" / "aurasprout.git")
    sprout_work = tmp_path / "aurasprout_upstream"
    shutil.copytree(
        repo_root,
        sprout_work,
        ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "*.pyc", ".pytest_cache", ".ruff_cache", "dist", "build", "*.egg-info"
        ),
    )
    _git(["init", "--initial-branch=main"], cwd=sprout_work)
    _git(["config", "user.name", "Test Author"], cwd=sprout_work)
    _git(["config", "user.email", "test@auracore.local"], cwd=sprout_work)
    _git(["add", "-A"], cwd=sprout_work)
    _git(["commit", "-m", "aurasprout 0.2.0"], cwd=sprout_work)
    _git(["remote", "add", "origin", str(sprout_remote)], cwd=sprout_work)
    _git(["push", "-u", "origin", "main"], cwd=sprout_work)

    # Install standalone AuraSprout (0.2.0) into isolated user_root
    client_user = tmp_path / "client_user"
    client_cell = tmp_path / "client_cell"
    client_standalone = tmp_path / "client_standalone"
    dep_sources = (sibling_seed,) if (sibling_seed / "pyproject.toml").is_file() else ()
    inst_rep = install_standalone(
        dest_dir=client_standalone,
        user_root=client_user,
        cell_root=client_cell,
        base_python=sys.executable,
        source_dir=sprout_work,
        dep_sources=dep_sources,
        editable=False,
        register_os=False,
        add_to_path=False,
        create_shortcut=False,
        create_start_menu=False,
    )
    standalone_py = Path(inst_rep["python_path"])
    assert standalone_py.is_file()

    # Bump upstream aurasprout repo to next patch version and publish Git pointer to catalog remote
    from aurasprout import __version__ as cur_ver

    _parts = cur_ver.split(".")
    next_ver = ".".join([*_parts[:-1], str(int(_parts[-1]) + 1)])

    init_py = sprout_work / "src" / "aurasprout" / "__init__.py"
    init_py.write_text(
        init_py.read_text(encoding="utf-8").replace(
            f'__version__ = "{cur_ver}"', f'__version__ = "{next_ver}"'
        ),
        encoding="utf-8",
    )
    for fname in ("pyproject.toml", "app.manifest.json"):
        fpath = sprout_work / fname
        fpath.write_text(
            fpath.read_text(encoding="utf-8").replace(cur_ver, next_ver),
            encoding="utf-8",
        )
    _git(["add", "-A"], cwd=sprout_work)
    _git(["commit", "-m", f"bump to {next_ver}"], cwd=sprout_work)
    _git(["push", "origin", "main"], cwd=sprout_work)

    cat_remote = _init_bare_repo(tmp_path / "remotes" / "aurasprout-catalog.git")
    pub_paths = SproutPaths(cell_root=tmp_path / "pub_cell", user_root=tmp_path / "pub_user")
    cat_work = SproutCatalogManager(paths=pub_paths).open_writable_catalog(str(cat_remote), branch="main")
    cat_work.publish_git_app(str(sprout_remote), branch="main", changelog=f"Release {next_ver}")
    cat_work.push_git(remote_url=str(cat_remote), branch="main", commit_message=f"publish aurasprout {next_ver}")

    # Client attaches catalog and runs check_self_update + self_update_from_catalog
    client_paths = SproutPaths(cell_root=client_cell, user_root=client_user)
    CatalogSourcesRegistry(paths=client_paths).attach_source(
        str(cat_remote), label="AuraCore Public", branch="main", set_default=True
    )

    chk = check_self_update(paths=client_paths)
    assert chk["updateAvailable"] is True
    assert chk["reason"] == "newer_version"
    assert chk["currentVersion"] == cur_ver
    assert chk["latestVersion"] == next_ver
    assert chk["isGit"] is True

    # CLI --check smoke
    assert (
        cli_main(
            [
                "--user-root",
                str(client_user),
                "--cell-root",
                str(client_cell),
                "self-update",
                "--check",
                "--json",
            ]
        )
        == 0
    )
    cli_chk = json.loads(capsys.readouterr().out)
    assert cli_chk["updateAvailable"] is True
    assert cli_chk["latestVersion"] == next_ver

    # Perform self-update (editable Git attach into standalone)
    upd = self_update_from_catalog(
        paths=client_paths,
        register_os=False,
        create_start_menu=False,
        create_shortcut=False,
    )
    assert upd["updated"] is True
    assert upd["previousVersion"] == cur_ver
    assert upd["newVersion"] == next_ver
    assert upd["editable"] is True
    assert Path(upd["sourceDir"]).is_dir()

    clean_env = os.environ.copy()
    clean_env.pop("PYTHONPATH", None)
    clean_env.pop("PYTHONHOME", None)
    ver_out = subprocess.run(
        [
            str(standalone_py),
            "-c",
            "import aurasprout; print(aurasprout.__version__, aurasprout.__file__)",
        ],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert ver_out.stdout.strip().startswith(f"{next_ver} "), f"Got: {ver_out.stdout!r}"

    # Re-checking now reports up_to_date
    chk2 = check_self_update(paths=client_paths)
    assert chk2["updateAvailable"] is False
    assert chk2["reason"] == "up_to_date"
    assert chk2["currentVersion"] == next_ver
