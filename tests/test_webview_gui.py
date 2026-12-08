"""Tests for primary pywebview Desktop Hub (no-TCP bridge) and TCP/browser fallback."""

from __future__ import annotations

import builtins
import types
from pathlib import Path
from unittest.mock import MagicMock

from aurasprout.cli import main as cli_main
from aurasprout.contracts.paths import SproutPaths
from aurasprout.ui.server import ManagementServerState, dispatch_api_json
from aurasprout.ui.webview_app import PyWebViewApi, launch_pywebview_hub


def test_dispatch_api_json_in_process_no_tcp(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths)

    status, health = dispatch_api_json(state, "GET", "/api/v1/health")
    assert status == 200
    assert health["status"] == "Healthy"

    status, apps = dispatch_api_json(state, "GET", "/api/v1/apps")
    assert status == 200
    assert apps == {"apps": []}

    status, procs = dispatch_api_json(state, "GET", "/api/v1/processes")
    assert status == 200
    assert procs["processes"] == []

    status, missing = dispatch_api_json(state, "GET", "/api/v1/nonexistent")
    assert status == 404
    assert missing["error"] == "NotFound"


def test_pywebview_api_bridge_request(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths)
    api = PyWebViewApi(ui_state=state)

    res = api.request("GET", "/api/v1/apps")
    assert res["status"] == 200
    assert res["data"] == {"apps": []}

    res_err = api.request("POST", "/api/v1/apps/install", {})
    assert res_err["status"] == 400
    assert res_err["data"]["error"] == "BadRequest"


def test_launch_pywebview_hub_uses_no_tcp_window(tmp_path: Path, monkeypatch) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    created: dict = {}

    fake_window = MagicMock()
    fake_webview = types.SimpleNamespace(
        create_window=lambda title, **kwargs: created.update({"title": title, **kwargs}) or fake_window,
        start=lambda: created.update({"started": True}),
    )
    monkeypatch.setitem(__import__("sys").modules, "webview", fake_webview)

    rc = launch_pywebview_hub(paths=paths, fallback_to_browser=True)
    assert rc == 0
    assert created["started"] is True
    assert created["url"].startswith("file://")
    assert created["url"].endswith("/index.html")
    assert isinstance(created["js_api"], PyWebViewApi)


def test_launch_pywebview_hub_falls_back_to_browser_on_webview_error(
    tmp_path: Path, monkeypatch
) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    opened_urls: list[str] = []

    real_import = builtins.__import__

    def _no_webview_import(name, *args, **kwargs):
        if name == "webview":
            raise ImportError("GTK/Qt backend unavailable")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_webview_import)
    monkeypatch.setattr("aurasprout.ui.webview_app.webbrowser.open", lambda u: opened_urls.append(u) or True)
    monkeypatch.setattr(
        "aurasprout.ui.webview_app.time.sleep",
        MagicMock(side_effect=KeyboardInterrupt),
    )

    rc = launch_pywebview_hub(paths=paths, fallback_to_browser=True)
    assert rc == 0
    assert len(opened_urls) == 1
    assert opened_urls[0].startswith("http://127.0.0.1:")


def test_cli_desktop_and_tk_routing(tmp_path: Path, monkeypatch) -> None:
    calls: list[tuple[str, dict]] = []

    monkeypatch.setattr(
        "aurasprout.cli.launch_pywebview_hub",
        lambda **kwargs: calls.append(("pywebview", kwargs)) or 0,
    )
    monkeypatch.setattr(
        "aurasprout.cli.launch_desktop_hub",
        lambda **kwargs: calls.append(("tk", kwargs)) or 0,
    )

    base = ["--user-root", str(tmp_path / "u"), "--cell-root", str(tmp_path / "c")]
    assert cli_main([*base, "desktop"]) == 0
    assert cli_main([*base, "desktop", "--browser"]) == 0
    assert cli_main([*base, "desktop", "--tk"]) == 0
    assert cli_main([*base, "tk"]) == 0

    assert calls[0][0] == "pywebview" and calls[0][1]["force_browser"] is False
    assert calls[1][0] == "pywebview" and calls[1][1]["force_browser"] is True
    assert calls[2][0] == "tk"
    assert calls[3][0] == "tk"


def test_async_install_job_api_lifecycle(tmp_path: Path, monkeypatch) -> None:
    import time
    from aurasprout.contracts.paths import SproutPaths
    from aurasprout.ui.server import ManagementServerState, dispatch_api_json

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths)

    monkeypatch.setattr(
        state,
        "_perform_install",
        lambda body: {"appId": str(body.get("appId") or "demo"), "version": "1.2.3"},
    )

    status, job = dispatch_api_json(
        state,
        "POST",
        "/api/v1/apps/install",
        body={"appId": "auracode", "async": True},
    )
    assert status == 202
    job_id = job["jobId"]

    final_job = None
    for _ in range(50):
        st_code, payload = dispatch_api_json(
            state, "GET", f"/api/v1/apps/install-jobs/{job_id}"
        )
        assert st_code == 200
        if payload["status"] in ("succeeded", "failed"):
            final_job = payload
            break
        time.sleep(0.02)

    assert final_job is not None
    assert final_job["status"] == "succeeded"
    assert final_job["result"]["appId"] == "auracode"
    assert final_job["result"]["version"] == "1.2.3"

    # Failure path records error cleanly
    monkeypatch.setattr(
        state,
        "_perform_install",
        lambda body: (_ for _ in ()).throw(RuntimeError("boom install")),
    )
    status_err, job_err = dispatch_api_json(
        state,
        "POST",
        "/api/v1/apps/install",
        body={"appId": "bad-app", "async": True},
    )
    assert status_err == 202
    err_id = job_err["jobId"]
    failed_job = None
    for _ in range(50):
        st_code, payload = dispatch_api_json(
            state, "GET", f"/api/v1/apps/install-jobs/{err_id}"
        )
        assert st_code == 200
        if payload["status"] == "failed":
            failed_job = payload
            break
        time.sleep(0.02)
    assert failed_job is not None
    assert "boom install" in failed_job["error"]


def test_async_install_job_step_progress_tracking(tmp_path: Path, monkeypatch) -> None:
    import time
    from aurasprout.contracts.paths import SproutPaths
    from aurasprout.ui.server import ManagementServerState, dispatch_api_json

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths)

    def _fake_catalog_install(**kwargs):
        cb = kwargs.get("progress_cb")
        assert cb is not None
        cb(
            {
                "type": "plan",
                "steps": [
                    {"id": "resolve", "label": "Resolve catalog entry"},
                    {"id": "fetch", "label": "Clone or update Git repository"},
                    {"id": "install", "label": "Install dependencies & package"},
                ],
            }
        )
        cb({"type": "step", "stepId": "resolve", "status": "completed", "detail": "auracode v1.1.0"})
        cb({"type": "step", "stepId": "fetch", "status": "in_progress", "detail": "Cloning repo..."})
        time.sleep(0.05)
        cb({"type": "step", "stepId": "fetch", "status": "completed", "detail": "Synced"})
        cb({"type": "step", "stepId": "install", "status": "in_progress", "detail": "pip install"})
        cb({"type": "step", "stepId": "install", "status": "completed", "detail": "Done"})

        class _Rec:
            def to_summary_dict(self):
                return {"appId": "auracode", "version": "1.1.0"}

        return _Rec()

    monkeypatch.setattr(state.installer, "install_from_catalog", _fake_catalog_install)

    status, job = dispatch_api_json(
        state,
        "POST",
        "/api/v1/apps/install",
        body={"appId": "auracode", "source": "https://example.com/catalog.json", "async": True},
    )
    assert status == 202
    assert isinstance(job["steps"], list)
    job_id = job["jobId"]

    final_job = None
    for _ in range(50):
        st_code, payload = dispatch_api_json(
            state, "GET", f"/api/v1/apps/install-jobs/{job_id}"
        )
        assert st_code == 200
        if payload["status"] == "succeeded":
            final_job = payload
            break
        time.sleep(0.02)

    assert final_job is not None
    assert [s["id"] for s in final_job["steps"]] == ["resolve", "fetch", "install"]
    assert all(s["status"] == "completed" for s in final_job["steps"])
    assert final_job["steps"][0]["detail"] == "auracode v1.1.0"
    assert final_job["currentStep"] == "Completed"

    # Failure marks the active step as failed and preserves remaining pending steps
    def _failing_install(**kwargs):
        cb = kwargs.get("progress_cb")
        cb(
            {
                "type": "plan",
                "steps": [
                    {"id": "resolve", "label": "Resolve catalog entry"},
                    {"id": "fetch", "label": "Clone or update Git repository"},
                    {"id": "install", "label": "Install dependencies & package"},
                ],
            }
        )
        cb({"type": "step", "stepId": "resolve", "status": "completed", "detail": "ok"})
        cb({"type": "step", "stepId": "fetch", "status": "in_progress", "detail": "Cloning..."})
        raise RuntimeError("git clone failed")

    monkeypatch.setattr(state.installer, "install_from_catalog", _failing_install)
    st_err, err_job = dispatch_api_json(
        state,
        "POST",
        "/api/v1/apps/install",
        body={"appId": "auracode", "source": "https://example.com/catalog.json", "async": True},
    )
    assert st_err == 202
    failed_job = None
    for _ in range(50):
        _, payload = dispatch_api_json(
            state, "GET", f"/api/v1/apps/install-jobs/{err_job['jobId']}"
        )
        if payload["status"] == "failed":
            failed_job = payload
            break
        time.sleep(0.02)

    assert failed_job is not None
    statuses = {s["id"]: s["status"] for s in failed_job["steps"]}
    assert statuses == {"resolve": "completed", "fetch": "failed", "install": "pending"}
    assert "git clone failed" in failed_job["steps"][1]["detail"]


def test_app_error_logging_to_disk_and_health_endpoint(tmp_path: Path, monkeypatch) -> None:
    import logging
    import time
    from aurasprout.contracts.paths import SproutPaths
    from aurasprout.logging_setup import configure_logging
    from aurasprout.ui.server import ManagementServerState, dispatch_api_json

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    log_path_1 = configure_logging(paths)
    log_path_2 = configure_logging(paths)
    assert log_path_1 == paths.app_log_file.resolve()
    assert log_path_2 == log_path_1

    matching_handlers = [
        h for h in logging.getLogger().handlers if getattr(h, "_aurasprout_log_path", None)
    ]
    assert len(matching_handlers) == 1

    state = ManagementServerState(paths=paths)
    st_code, health = dispatch_api_json(state, "GET", "/api/v1/health")
    assert st_code == 200
    assert health["logFile"] == str(paths.app_log_file)

    monkeypatch.setattr(
        state,
        "_perform_install",
        lambda body, progress_cb=None: (_ for _ in ()).throw(RuntimeError("disk-logged install boom")),
    )
    st_err, err_job = dispatch_api_json(
        state,
        "POST",
        "/api/v1/apps/install",
        body={"appId": "broken-app", "async": True},
    )
    assert st_err == 202
    assert err_job["logFile"] == str(paths.app_log_file)

    for _ in range(50):
        _, payload = dispatch_api_json(state, "GET", f"/api/v1/apps/install-jobs/{err_job['jobId']}")
        if payload["status"] == "failed":
            break
        time.sleep(0.02)

    for h in logging.getLogger().handlers:
        h.flush()
    log_text = paths.app_log_file.read_text(encoding="utf-8")
    assert "Install job" in log_text
    assert "disk-logged install boom" in log_text
    assert "Traceback" in log_text


def test_catalog_source_failure_logs_to_disk_and_returns_errors(
    tmp_path: Path, monkeypatch
) -> None:
    import logging
    from aurasprout.catalog import git_catalog
    from aurasprout.contracts.paths import SproutPaths
    from aurasprout.ui.server import ManagementServerState, dispatch_api_json

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    state = ManagementServerState(paths=paths)

    assert paths.app_log_file.is_file()
    assert paths.app_log_file.stat().st_size > 0

    st_code, _ = dispatch_api_json(
        state,
        "POST",
        "/api/v1/catalog/sources",
        body={"url": "https://127.0.0.1:9/nonexistent-catalog.git", "label": "unreachable-git"},
    )
    assert st_code == 200

    def _missing_git(*args, **kwargs):
        raise FileNotFoundError("git not found")

    monkeypatch.setattr(git_catalog.subprocess, "run", _missing_git)

    cat_code, cat_payload = dispatch_api_json(
        state,
        "GET",
        "/api/v1/catalog?source=https://127.0.0.1:9/nonexistent-catalog.git",
    )
    assert cat_code == 200
    assert cat_payload["apps"] == []
    assert len(cat_payload["errors"]) == 1
    assert "Git executable ('git') was not found in PATH" in cat_payload["errors"][0]["error"]

    for h in logging.getLogger().handlers:
        h.flush()
    log_text = paths.app_log_file.read_text(encoding="utf-8")
    assert "Failed to load catalog source" in log_text
    assert "Git executable ('git') was not found in PATH" in log_text


def test_dulwich_fallback_when_git_cli_missing(tmp_path: Path, monkeypatch) -> None:
    import json
    import subprocess
    from aurasprout.catalog import git_catalog
    from aurasprout.catalog.manager import SproutCatalogManager
    from aurasprout.contracts.paths import SproutPaths

    # Build a real local git repository containing catalog.json while git CLI is still available
    upstream = tmp_path / "upstream_cat"
    upstream.mkdir()
    (upstream / "catalog.json").write_text(
        json.dumps(
            {
                "catalogName": "Dulwich Test Catalog",
                "version": "1.0.0",
                "updatedAt": "2026-12-07T00:00:00Z",
                "apps": {
                    "demo-app": {
                        "appId": "demo-app",
                        "name": "Demo App",
                        "displayName": "Demo App",
                        "latestVersion": "1.0.0",
                        "versions": {
                            "1.0.0": {
                                "version": "1.0.0",
                                "releaseDate": "2026-12-07T00:00:00Z",
                                "sourceType": "git",
                                "gitUrl": str(upstream),
                            }
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=upstream, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=upstream, capture_output=True, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=upstream, capture_output=True, check=True)
    subprocess.run(["git", "add", "."], cwd=upstream, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=upstream, capture_output=True, check=True)
    sha1 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=upstream, capture_output=True, text=True, check=True
    ).stdout.strip()

    # Now simulate an environment with NO git CLI in PATH (e.g. fresh Windows 11 ARM)
    monkeypatch.setattr(git_catalog.shutil, "which", lambda _cmd: None)

    refs = git_catalog.ls_remote_refs(str(upstream))
    assert refs.get("refs/heads/main") == sha1

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    mgr = SproutCatalogManager(paths=paths)
    manifest = mgr.fetch_remote_manifest(str(upstream), branch="main")
    assert manifest.catalog_name == "Dulwich Test Catalog"
    assert "demo-app" in manifest.apps

    # Push a second commit to upstream and verify Dulwich fetch + pinned checkout
    (upstream / "extra.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=upstream, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "v2"], cwd=upstream, capture_output=True, check=True)
    sha2 = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=upstream, capture_output=True, text=True, check=True
    ).stdout.strip()

    app_dest = tmp_path / "app_clone"
    res_clone = git_catalog.clone_or_update_git_app(str(upstream), app_dest, ref="main")
    assert res_clone.commit_sha == sha2
    assert (app_dest / "extra.txt").is_file()

    st = git_catalog.git_repo_status(app_dest)
    assert st["isGit"] is True
    assert st["dirty"] is False
    assert st["commitSha"] == sha2

    # Pinned checkout to sha1 removes extra.txt
    res_pin = git_catalog.clone_or_update_git_app(
        str(upstream), app_dest, ref="main", commit_sha=sha1, pin_commit=True
    )
    assert res_pin.commit_sha == sha1
    assert not (app_dest / "extra.txt").exists()
