"""Tests for per-role rotating logging, centralized app logs, and retention pruning."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from aurasprout.contracts.paths import SproutPaths
from aurasprout.logging_setup import (
    configure_logging,
    prune_logs,
    resolve_app_log_file,
    resolve_role_log_file,
)


def test_per_role_log_paths_and_pid_format(tmp_path: Path) -> None:
    paths = SproutPaths(user_root=tmp_path / "user", cell_root=tmp_path / "cell")
    desk = resolve_role_log_file(paths, "desktop")
    tray = resolve_role_log_file(paths, "tray")
    assert desk != tray
    assert desk.parent.name == "system"
    assert desk.name == "aurasprout-desktop.log"
    assert tray.name == "aurasprout-tray.log"

    app_log = resolve_app_log_file(paths, "auracode", "auracode-workbench")
    assert app_log.parent.name == "auracode"
    assert app_log.parent.parent.name == "apps"
    assert app_log.name == "auracode-workbench.log"

    written = configure_logging(paths, role="desktop")
    assert written == desk.resolve()
    logging.getLogger("aurasprout.test").info("hello-role-log")
    text = desk.read_text(encoding="utf-8")
    assert f"pid={os.getpid()}" in text
    assert "hello-role-log" in text


def test_prune_logs_removes_expired_and_enforces_budget(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    sys_dir = logs_dir / "system"
    app_dir = logs_dir / "apps" / "demo"
    sys_dir.mkdir(parents=True)
    app_dir.mkdir(parents=True)

    old_file = sys_dir / "old.log"
    old_file.write_bytes(b"x" * 100)
    old_ts = time.time() - (20 * 86400)
    os.utime(old_file, (old_ts, old_ts))

    older = app_dir / "svc-1.log"
    newer = app_dir / "svc-2.log"
    older.write_bytes(b"a" * 600)
    newer.write_bytes(b"b" * 600)
    now = time.time()
    os.utime(older, (now - 120, now - 120))
    os.utime(newer, (now - 10, now - 10))

    res = prune_logs(logs_dir, max_age_days=14, max_total_bytes=700)
    assert not old_file.exists()
    assert not older.exists()
    assert newer.exists()
    assert res["removedFiles"] == 2
    assert res["reclaimedBytes"] == 700
