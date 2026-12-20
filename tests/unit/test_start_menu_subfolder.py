"""Unit tests for configurable Start Menu subfolder and test-time shortcut cleanup."""

from __future__ import annotations

import shutil
from pathlib import Path

from aurasprout.installer.autostart import (
    DEFAULT_START_MENU_SUBFOLDER,
    create_user_start_menu_shortcut,
    resolve_start_menu_subfolder,
)


def test_resolve_start_menu_subfolder_precedence(monkeypatch) -> None:
    monkeypatch.delenv("AURASPROUT_START_MENU_SUBFOLDER", raising=False)
    assert DEFAULT_START_MENU_SUBFOLDER == "AuraCore"
    assert resolve_start_menu_subfolder() == "AuraCore"

    monkeypatch.setenv("AURASPROUT_START_MENU_SUBFOLDER", "CustomEnvFolder")
    assert resolve_start_menu_subfolder() == "CustomEnvFolder"

    assert resolve_start_menu_subfolder("ExplicitFolder") == "ExplicitFolder"
    assert resolve_start_menu_subfolder("   ") == "CustomEnvFolder"


def test_create_and_cleanup_start_menu_shortcut_in_custom_subfolder(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("AURASEED_DISABLE_SHORTCUTS", raising=False)
    launcher = tmp_path / "dummy-launcher.bat"
    launcher.write_text("@echo off\n", encoding="utf-8")

    sm_root = tmp_path / "StartMenuPrograms"
    sm_root.mkdir(parents=True)
    subfolder = "AuraCore-Test-Unit"

    shortcut = create_user_start_menu_shortcut(
        app_id="sample-app",
        display_name="Sample App",
        launcher_path=launcher,
        subfolder=subfolder,
        start_menu_dir=sm_root,
        refresh_cache=False,
    )
    assert shortcut is not None
    assert shortcut.exists()
    import os

    if os.name == "nt":
        assert shortcut.parent == sm_root / subfolder
        shutil.rmtree(sm_root / subfolder)
        assert not (sm_root / subfolder).exists()
    else:
        assert shortcut.parent == sm_root
        shortcut.unlink()
        assert not shortcut.exists()
