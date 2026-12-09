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


def test_stop_running_tray_discovers_untracked_windows_pid_and_waits(
    tmp_path: Path, monkeypatch
) -> None:
    import subprocess
    from aurasprout.ui import tray as tray_mod

    paths = SproutPaths(cell_root=tmp_path / "cell", user_root=tmp_path / "user")
    killed_pids = []
    waited_pids = []

    monkeypatch.setattr(tray_mod, "is_tray_running", lambda p=None: None)
    monkeypatch.setattr(tray_mod.os, "name", "nt")
    monkeypatch.setattr(tray_mod, "_find_tray_pids_windows", lambda: [43210])
    monkeypatch.setattr(
        tray_mod, "_wait_for_pid_exit", lambda pid, timeout=5.0: waited_pids.append(pid) or True
    )

    def fake_run(cmd, **kwargs):
        if cmd and cmd[0] == "taskkill":
            killed_pids.append(int(cmd[2]))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(tray_mod.subprocess, "run", fake_run)
    assert tray_mod.stop_running_tray(paths) is True
    assert killed_pids == [43210]
    assert waited_pids == [43210]


def test_uninstall_self_stops_tray_before_removing_install_dir(
    tmp_path: Path, monkeypatch
) -> None:
    from aurasprout.installer.self_install import uninstall_self
    from aurasprout.ui import tray as tray_mod

    user_root = tmp_path / "user"
    standalone_dir = tmp_path / "standalone"
    standalone_dir.mkdir(parents=True)
    locked_file = standalone_dir / "tray_lock.txt"
    locked_file.write_text("active", encoding="utf-8")

    events = []

    def fake_stop_tray(paths=None, timeout=5.0):
        assert standalone_dir.exists()
        events.append("stop_tray")
        return True

    monkeypatch.setattr(tray_mod, "stop_running_tray", fake_stop_tray)
    monkeypatch.setattr(tray_mod, "apply_login_autostart", lambda *a, **kw: None)

    report = uninstall_self(
        user_root=user_root,
        cell_root=tmp_path / "cell",
        dest_dir=standalone_dir,
        desktop_dir=tmp_path / "desktop",
        start_menu_dir=tmp_path / "start_menu",
        config_dir=tmp_path / "config",
        posix_bin_dir=tmp_path / "bin",
        clean_os_registry=False,
    )
    assert events == ["stop_tray"]
    assert not standalone_dir.exists()
    assert str(standalone_dir.resolve()) in report["removed_paths"]

