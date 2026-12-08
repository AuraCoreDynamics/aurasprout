"""Tests for AuraSprout OS Tray MAS, background sync, update notifications, and login autostart."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from aurasprout.catalog.models import AppVersionEntry, CatalogAppEntry, CatalogManifest
from aurasprout.catalog.sources import CatalogSourcesRegistry
from aurasprout.catalog.web_server import CatalogWebServer
from aurasprout.contracts.paths import SproutPaths
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry
from aurasprout.ui.server import ManagementServerState, SproutManagementServer
from aurasprout.ui.tray import (
    DEFAULT_TRAY_SYNC_INTERVAL_SEC,
    SproutTrayAgent,
    TraySettingsStore,
    apply_login_autostart,
    ensure_tray_running,
)


def test_tray_settings_defaults_and_persistence(tmp_path: Path) -> None:
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    store = TraySettingsStore(paths)
    defaults = store.load_settings()
    assert defaults["autoStartOnDesktop"] is True
    assert defaults["autoStartOnLogin"] is False
    assert defaults["notificationsEnabled"] is True
    assert defaults["syncIntervalSec"] == DEFAULT_TRAY_SYNC_INTERVAL_SEC == 600.0

    saved = store.save_settings(
        {
            "autoStartOnDesktop": False,
            "autoStartOnLogin": True,
            "notificationsEnabled": False,
        }
    )
    assert saved["autoStartOnDesktop"] is False
    assert saved["autoStartOnLogin"] is True
    assert saved["notificationsEnabled"] is False
    assert store.load_settings() == saved


def test_tray_sync_detects_deployed_app_updates_and_deduplicates_toasts(tmp_path: Path) -> None:
    cat_dir = tmp_path / "web_cat"
    cat_dir.mkdir(parents=True)
    manifest = CatalogManifest(
        catalog_name="Update Test Catalog",
        apps={
            "my-app": CatalogAppEntry(
                app_id="my-app",
                name="My App",
                display_name="My App",
                latest_version="1.2.0",
                versions={
                    "1.2.0": AppVersionEntry(
                        version="1.2.0",
                        channel="stable",
                        bundle_filename="my-app-1.2.0.apkg",
                        bundle_sha256="a" * 64,
                    )
                },
            )
        },
    )
    (cat_dir / "catalog.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    app_install_dir = tmp_path / "apps" / "my-app"
    app_install_dir.mkdir(parents=True)
    app_reg = InstalledAppsRegistry(paths=paths)
    app_reg.register(
        InstalledAppRecord(
            app_id="my-app",
            name="My App",
            version="1.0.0",
            channel="stable",
            install_path=str(app_install_dir),
            mvenv_name="sprout-my-app",
        )
    )
    toasts = []
    with CatalogWebServer(cat_dir, host="127.0.0.1", port=0) as web_srv:
        src_reg = CatalogSourcesRegistry(paths=paths, default_source_url=web_srv.base_url)
        agent = SproutTrayAgent(
            paths=paths,
            sources_registry=src_reg,
            apps_registry=app_reg,
            notify_callback=lambda title, msg: toasts.append((title, msg)),
        )
        st1 = agent.sync_and_notify()
        assert len(st1["availableUpdates"]) == 1
        assert st1["availableUpdates"][0]["availableVersion"] == "1.2.0"
        assert len(toasts) == 1
        assert "1.2.0" in toasts[0][1]

        # Second sync with same version must not re-toast
        st2 = agent.sync_and_notify()
        assert len(st2["availableUpdates"]) == 1
        assert len(toasts) == 1

        # Opting out of notifications suppresses new toasts
        agent.store.save_settings({"notificationsEnabled": False})
        manifest.apps["my-app"].versions["1.3.0"] = AppVersionEntry(
            version="1.3.0",
            channel="stable",
            bundle_filename="my-app-1.3.0.apkg",
            bundle_sha256="b" * 64,
        )
        manifest.apps["my-app"].latest_version = "1.3.0"
        (cat_dir / "catalog.json").write_text(json.dumps(manifest.to_dict()), encoding="utf-8")
        st3 = agent.sync_and_notify()
        assert st3["availableUpdates"][0]["availableVersion"] == "1.3.0"
        assert len(toasts) == 1


def test_login_autostart_and_desktop_opt_out(tmp_path: Path, monkeypatch) -> None:
    autostart_dir = tmp_path / "autostart"
    created = apply_login_autostart(True, autostart_dir=autostart_dir)
    assert created is not None and created.exists()
    removed = apply_login_autostart(False, autostart_dir=autostart_dir)
    assert removed is None
    assert not created.exists()

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    monkeypatch.delenv("AURASPROUT_DISABLE_TRAY", raising=False)
    TraySettingsStore(paths).save_settings({"autoStartOnDesktop": False})
    assert ensure_tray_running(paths) is False


def test_management_api_tray_settings_and_sync(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AURASPROUT_DISABLE_TRAY", "1")
    cat_dir = tmp_path / "cat"
    cat_dir.mkdir()
    (cat_dir / "catalog.json").write_text(
        json.dumps(CatalogManifest(catalog_name="API Tray Test").to_dict()),
        encoding="utf-8",
    )
    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    reg = CatalogSourcesRegistry(paths=paths, default_source_url=str(cat_dir))
    state = ManagementServerState(paths=paths, sources_registry=reg, auto_sync_interval=0)

    with SproutManagementServer(host="127.0.0.1", port=0, state=state) as srv:
        with httpx.Client(
            base_url=srv.base_url,
            headers={"Origin": srv.base_url},
            timeout=5.0,
        ) as client:
            auth = client.post("/api/v1/auth/session", json={"token": srv.bootstrap_token})
            assert auth.status_code == 200
            csrf_headers = {"X-CSRF-Token": auth.json()["csrfToken"]}

            get_r = client.get("/api/v1/tray/settings", headers=csrf_headers)
            assert get_r.status_code == 200
            assert get_r.json()["settings"]["autoStartOnDesktop"] is True

            post_r = client.post(
                "/api/v1/tray/settings",
                json={"autoStartOnDesktop": False, "notificationsEnabled": False},
                headers=csrf_headers,
            )
            assert post_r.status_code == 200
            assert post_r.json()["settings"]["autoStartOnDesktop"] is False
            assert post_r.json()["settings"]["notificationsEnabled"] is False

            sync_r = client.post("/api/v1/tray/sync", json={}, headers=csrf_headers)
            assert sync_r.status_code == 200
            assert sync_r.json()["state"]["syncCount"] == 1

