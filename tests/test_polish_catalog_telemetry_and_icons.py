"""Tests for AuraSprout polish: default catalog, 10-min auto sync, web catalog telemetry, uninstall scripts, and icons."""

from __future__ import annotations

import json
import os
import platform
import socket
import sys
import time
import types
from pathlib import Path
from unittest import mock

import httpx

from aurasprout.catalog.manager import (
    SproutCatalogManager,
    build_catalog_client_headers,
    get_or_create_anonymous_client_id,
)
from aurasprout.catalog.models import CatalogAppEntry, CatalogManifest, AppVersionEntry
from aurasprout.catalog.sources import (
    DEFAULT_GITHUB_CATALOG_URL,
    DEFAULT_PUBLIC_CATALOG_URL,
    CatalogSourcesRegistry,
)
from aurasprout.catalog.web_server import CatalogTelemetryStore, CatalogWebServer
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.autostart import create_user_desktop_shortcut
from aurasprout.ui.server import (
    DEFAULT_CATALOG_SYNC_INTERVAL_SEC,
    ManagementServerState,
    SproutManagementServer,
)
from aurasprout.ui.webview_app import launch_pywebview_hub


def test_default_catalog_sources_include_auracoredynamics(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AURASPROUT_DEFAULT_CATALOG", raising=False)
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    reg = CatalogSourcesRegistry(paths=paths)
    sources = reg.list_sources()
    assert len(sources) == 3
    assert sources[0]["url"] == DEFAULT_PUBLIC_CATALOG_URL
    assert sources[0]["isDefault"] is True
    assert sources[0]["kind"] == "http"
    assert sources[1]["url"] == DEFAULT_GITHUB_CATALOG_URL
    assert sources[1]["isDefault"] is False
    assert sources[1]["kind"] == "git"
    assert sources[2]["url"] == str(paths.catalog_dir.resolve())
    assert sources[2]["isDefault"] is False
    assert sources[2]["kind"] == "local"


def test_client_telemetry_headers_and_web_catalog_server_tracking(tmp_path: Path) -> None:
    cat_dir = tmp_path / "web_catalog"
    cat_dir.mkdir(parents=True)
    manifest = CatalogManifest(
        catalog_name="Test Public Catalog",
        base_url="http://127.0.0.1",
        apps={
            "demo-app": CatalogAppEntry(
                app_id="demo-app",
                name="Demo App",
                display_name="Demo App",
                latest_version="1.0.0",
                versions={
                    "1.0.0": AppVersionEntry(
                        version="1.0.0",
                        channel="stable",
                        bundle_filename="demo-app-1.0.0.apkg",
                        bundle_sha256="0" * 64,
                    )
                },
            )
        },
    )
    (cat_dir / "catalog.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
    (cat_dir / "index.html").write_text("<html><body>Catalog</body></html>", encoding="utf-8")

    client_paths = SproutPaths(cell_root=tmp_path / "c_cell", user_root=tmp_path / "c_user")
    cid = get_or_create_anonymous_client_id(client_paths)
    assert len(cid) == 32
    assert socket.gethostname() not in cid
    assert get_or_create_anonymous_client_id(client_paths) == cid

    headers = build_catalog_client_headers(client_paths)
    assert headers["X-AuraSprout-Client-Id"] == cid
    assert headers["X-AuraSprout-Python"] == platform.python_version()
    assert platform.system() in headers["X-AuraSprout-OS"]
    assert "AuraSprout/" in headers["User-Agent"]

    db_path = tmp_path / "telemetry.db"
    with CatalogWebServer(
        cat_dir,
        host="127.0.0.1",
        port=0,
        db_path=db_path,
        enable_stats_endpoint=True,
    ) as srv:
        mgr = SproutCatalogManager(paths=client_paths)
        fetched1 = mgr.fetch_remote_manifest(srv.base_url)
        fetched2 = mgr.fetch_remote_manifest(srv.base_url)
        assert "demo-app" in fetched1.apps
        assert "demo-app" in fetched2.apps

        # Simulate a second distinct computer via X-Forwarded-For & different headers
        r2 = httpx.get(
            f"{srv.base_url}/catalog.json",
            headers={
                "X-Forwarded-For": "203.0.113.42, 10.0.0.1",
                "X-AuraSprout-Client-Id": "second-machine-hash-0002",
                "X-AuraSprout-OS": "Linux 6.8.0 (x86_64)",
                "X-AuraSprout-Python": "3.99.9",
                "X-AuraSprout-Version": "0.1.1",
            },
            timeout=5.0,
        )
        assert r2.status_code == 200

        stats_resp = httpx.get(f"{srv.base_url}/_telemetry/stats", timeout=5.0)
        assert stats_resp.status_code == 200
        stats = stats_resp.json()
        assert stats["uniqueClients"] == 2
        assert stats["totalChecks"] == 3
        assert stats["byPythonVersion"][platform.python_version()] == 1
        assert stats["byPythonVersion"]["3.99.9"] == 1
        assert stats["byOs"]["Linux 6.8.0 (x86_64)"] == 1
        ips = {item["clientId"]: item["ipAddress"] for item in stats["recentChecks"]}
        assert ips["second-machine-hash-0002"] == "203.0.113.42"
        assert ips[cid] == "127.0.0.1"


def test_auto_catalog_sync_10min_default_and_background_loop(tmp_path: Path) -> None:
    cat_dir = tmp_path / "remote_cat"
    cat_dir.mkdir(parents=True)
    (cat_dir / "catalog.json").write_text(
        json.dumps(CatalogManifest(catalog_name="Local Remote").to_dict()),
        encoding="utf-8",
    )

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    reg = CatalogSourcesRegistry(paths=paths, default_source_url=str(cat_dir))

    # Default interval is 600s (10 minutes)
    default_state = ManagementServerState(paths=paths, sources_registry=reg)
    assert default_state.auto_sync_interval == DEFAULT_CATALOG_SYNC_INTERVAL_SEC == 600.0

    # Short interval for deterministic background sync verification
    fast_state = ManagementServerState(
        paths=paths,
        sources_registry=reg,
        auto_sync_interval=0.05,
    )
    with SproutManagementServer(host="127.0.0.1", port=0, state=fast_state) as srv:
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if fast_state.get_sync_status()["syncCount"] >= 1:
                break
            time.sleep(0.05)
        status = fast_state.get_sync_status()
        assert status["syncCount"] >= 1
        assert status["lastSyncAt"] is not None

        with httpx.Client(
            base_url=srv.base_url,
            headers={"Origin": srv.base_url},
            timeout=5.0,
        ) as client:
            auth = client.post("/api/v1/auth/session", json={"token": srv.bootstrap_token})
            assert auth.status_code == 200
            csrf = auth.json()["csrfToken"]
            csrf_headers = {"X-CSRF-Token": csrf}
            st_resp = client.get("/api/v1/catalog/sync-status", headers=csrf_headers)
            assert st_resp.status_code == 200
            assert st_resp.json()["intervalSec"] == 0.05

            sync_resp = client.post(
                "/api/v1/catalog/sync",
                json={},
                headers=csrf_headers,
            )
            assert sync_resp.status_code == 200
            assert sync_resp.json()["syncStatus"]["syncCount"] >= 2


def test_icons_and_uninstall_scripts_present(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent
    assert (repo_root / "uninstall.bat").is_file()
    assert (repo_root / "uninstall.ps1").is_file()

    index_html = (repo_root / "src" / "aurasprout" / "ui" / "static" / "index.html").read_text(
        encoding="utf-8"
    )
    assert 'href="aurasprout.ico"' in index_html
    assert 'href="aurasprout.png"' in index_html

    # Verify desktop shortcut creates .lnk with icon on Windows (or .desktop on POSIX)
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    launcher = tmp_path / "launch.pyw"
    launcher.write_text("", encoding="utf-8")
    ico = repo_root / "assets" / "aurasprout.ico"
    sc = create_user_desktop_shortcut(
        app_id="aurasprout",
        display_name="AuraSprout",
        launcher_path=launcher,
        desktop_dir=desktop,
        pythonw_path=Path(sys.executable),
        icon_path=ico,
    )
    assert sc is not None and sc.exists()
    if os.name == "nt":
        assert sc.suffix.lower() in (".lnk", ".cmd")

    # Verify launch_pywebview_hub passes icon kwarg when webview.start supports it
    captured_start_kwargs = {}

    def _fake_start(**kwargs):
        captured_start_kwargs.update(kwargs)

    def _fake_create_window(*args, **kwargs):
        return mock.MagicMock()

    fake_webview = types.SimpleNamespace(
        create_window=_fake_create_window,
        start=_fake_start,
    )
    # Give _fake_start an explicit `icon` parameter so inspect.signature detects it
    def _fake_start_with_icon(icon=None):
        captured_start_kwargs["icon"] = icon

    fake_webview.start = _fake_start_with_icon
    paths = SproutPaths(cell_root=tmp_path / "w_cell", user_root=tmp_path / "w_user")
    with mock.patch.dict(sys.modules, {"webview": fake_webview}):
        rc = launch_pywebview_hub(paths=paths, fallback_to_browser=False)
    assert rc == 0
    assert captured_start_kwargs.get("icon") == str(
        (repo_root / "src" / "aurasprout" / "ui" / "static" / "aurasprout.ico").resolve()
    )


def test_http_web_catalog_full_e2e_auto_sync_download_and_cli_stats(
    tmp_path: Path, capsys
) -> None:
    """Full E2E: ManagementServerState auto-sync -> CatalogWebServer -> .apkg download -> SQLite ping times -> CLI stats."""
    from aurasprout.cli import main as cli_main

    # 1. Build and publish a real sample app into cat_dir
    app_src = tmp_path / "sample_app"
    pkg_dir = app_src / "http_e2e"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (app_src / "pyproject.toml").write_text(
        "[build-system]\nrequires = ['setuptools']\nbuild-backend = 'setuptools.build_meta'\n"
        "[project]\nname = 'http-e2e'\nversion = '1.0.0'\n"
        "[tool.setuptools]\npackages = ['http_e2e']\n",
        encoding="utf-8",
    )
    (app_src / "app.manifest.json").write_text(
        json.dumps(
            {
                "appId": "http-e2e",
                "name": "HTTP E2E App",
                "version": "1.0.0",
                "distribution": {"channels": ["stable"]},
            }
        ),
        encoding="utf-8",
    )

    cat_dir = tmp_path / "hosted_catalog"
    pub_paths = SproutPaths(cell_root=tmp_path / "pub_cell", user_root=tmp_path / "pub_user")
    pub_mgr = SproutCatalogManager(catalog_dir=cat_dir, paths=pub_paths)
    published = pub_mgr.publish_source_directory(app_src, channel="stable")
    pub_mgr.save(build_html=True)

    # 2. Serve catalog via Python CatalogWebServer with SQLite telemetry DB
    db_path = tmp_path / "e2e_telemetry.db"
    client_paths = SproutPaths(cell_root=tmp_path / "cli_cell", user_root=tmp_path / "cli_user")

    with CatalogWebServer(
        cat_dir,
        host="127.0.0.1",
        port=0,
        db_path=db_path,
        enable_stats_endpoint=True,
    ) as web_srv:
        # Attach live HTTP web catalog as sole default source (no external network dependency)
        reg = CatalogSourcesRegistry(paths=client_paths, default_source_url=web_srv.base_url)
        reg.attach_source(web_srv.base_url, label="Live E2E Web Catalog", set_default=True)

        # 3. Start ManagementServerState with fast auto-sync pointing at CatalogWebServer
        state = ManagementServerState(
            paths=client_paths,
            sources_registry=reg,
            auto_sync_interval=0.05,
        )
        with SproutManagementServer(host="127.0.0.1", port=0, state=state) as mgmt_srv:
            deadline = time.time() + 20.0
            while time.time() < deadline:
                if state.get_sync_status()["syncCount"] >= 1:
                    break
                time.sleep(0.05)

            status = state.get_sync_status()
            assert status["syncCount"] >= 1
            http_sources = [s for s in status["sources"] if s.get("url") == web_srv.base_url]
            assert len(http_sources) == 1
            assert http_sources[0]["appCount"] == 1
            assert http_sources[0]["apps"] == ["http-e2e"]

            # 4. Download the .apkg bundle from CatalogWebServer and verify file & SHA-256
            dl_dir = tmp_path / "downloads"
            dl_dir.mkdir(parents=True)
            apkg_path, v_entry = state.catalog_manager.download_verified_package(
                web_srv.base_url,
                "http-e2e",
                dest_dir=dl_dir,
            )
            assert apkg_path.is_file()
            assert v_entry.bundle_sha256 == published.bundle_sha256

            # 5. Trigger a second check after a small delay to verify ping-time progression
            time.sleep(0.02)
            with httpx.Client(
                base_url=mgmt_srv.base_url,
                headers={"Origin": mgmt_srv.base_url},
                timeout=5.0,
            ) as client:
                auth = client.post("/api/v1/auth/session", json={"token": mgmt_srv.bootstrap_token})
                assert auth.status_code == 200
                csrf = auth.json()["csrfToken"]
                sync_resp = client.post(
                    "/api/v1/catalog/sync",
                    json={"source": web_srv.base_url},
                    headers={"X-CSRF-Token": csrf},
                )
                assert sync_resp.status_code == 200

    # 6. Verify SQLite telemetry store & `aurasprout catalog stats --json` CLI output
    store = CatalogTelemetryStore(db_path)
    stats = store.get_stats()
    assert stats["uniqueClients"] == 1
    assert stats["totalChecks"] >= 2
    rec = stats["recentChecks"][0]
    assert rec["ipAddress"] == "127.0.0.1"
    assert rec["pythonVersion"] == platform.python_version()
    assert platform.system() in rec["os"]
    assert rec["lastSeenAt"] > rec["firstSeenAt"]

    capsys.readouterr()
    rc = cli_main(["catalog", "stats", "--db", str(db_path), "--json"])
    assert rc == 0
    cli_stats = json.loads(capsys.readouterr().out)
    assert cli_stats["uniqueClients"] == 1
    assert cli_stats["totalChecks"] == stats["totalChecks"]


