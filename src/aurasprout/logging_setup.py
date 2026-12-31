"""Centralized per-role rotating file logging and retention pruning for AuraSprout."""

from __future__ import annotations

import logging
import os
import re
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict, Optional

from aurasprout.contracts.paths import SproutPaths

_HANDLER_ATTR = "_aurasprout_log_path"
_HOOKS_INSTALLED = False
_PRUNE_STARTED = False
_PRUNE_LOCK = threading.Lock()
_ROLE_SANITIZE_RE = re.compile(r"[^a-z0-9_-]+")
_ID_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9._-]+")

DEFAULT_LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 5
DEFAULT_LOG_MAX_AGE_DAYS = 14
DEFAULT_LOG_MAX_TOTAL_BYTES = 100 * 1024 * 1024


def _resolve_log_level() -> int:
    raw = (os.environ.get("AURASPROUT_LOG_LEVEL") or "INFO").strip().upper()
    return getattr(logging, raw, logging.INFO)


def sanitize_log_role(role: Optional[str]) -> str:
    """Normalize a process role token (e.g. desktop, tray, ui, cli) for safe filenames."""
    cleaned = _ROLE_SANITIZE_RE.sub("-", (role or "cli").strip().lower()).strip("-_")
    return cleaned or "cli"


def resolve_role_log_file(paths: SproutPaths, role: Optional[str] = None) -> Path:
    """Return ``<logs_dir>/system/aurasprout-<role>.log``."""
    safe_role = sanitize_log_role(role)
    return paths.logs_dir / "system" / f"aurasprout-{safe_role}.log"


def resolve_app_log_file(paths: SproutPaths, app_id: str, mas_id: str) -> Path:
    """Return ``<logs_dir>/apps/<appId>/<masId>.log``."""
    safe_app = _ID_SANITIZE_RE.sub("-", (app_id or "app").strip()).strip("-.") or "app"
    safe_mas = _ID_SANITIZE_RE.sub("-", (mas_id or "service").strip()).strip("-.") or "service"
    return paths.logs_dir / "apps" / safe_app / f"{safe_mas}.log"


def prune_logs(
    logs_dir: Path,
    *,
    max_age_days: int = DEFAULT_LOG_MAX_AGE_DAYS,
    max_total_bytes: int = DEFAULT_LOG_MAX_TOTAL_BYTES,
) -> Dict[str, int]:
    """Prune stale or oversized log files under ``logs_dir``.

    Never raises if a file is locked by another process (e.g. on Windows).
    """
    removed_files = 0
    reclaimed_bytes = 0
    if not logs_dir.is_dir():
        return {"removedFiles": 0, "reclaimedBytes": 0}

    now = time.time()
    max_age_sec = max(1, int(max_age_days)) * 86400
    candidates = []
    for p in logs_dir.rglob("*"):
        if not p.is_file():
            continue
        name = p.name.lower()
        if not (name.endswith(".log") or ".log." in name):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        candidates.append((st.st_mtime, st.st_size, p))

    kept = []
    for mtime, size, path in candidates:
        if (now - mtime) > max_age_sec:
            try:
                path.unlink()
                removed_files += 1
                reclaimed_bytes += size
                continue
            except OSError:
                pass
        kept.append((mtime, size, path))

    total_size = sum(item[1] for item in kept)
    if max_total_bytes > 0 and total_size > max_total_bytes:
        kept.sort(key=lambda item: item[0])  # oldest first
        for _, size, path in kept:
            if total_size <= max_total_bytes:
                break
            try:
                path.unlink()
                removed_files += 1
                reclaimed_bytes += size
                total_size -= size
            except OSError:
                continue

    return {"removedFiles": removed_files, "reclaimedBytes": reclaimed_bytes}


def configure_logging(
    paths: Optional[SproutPaths] = None,
    *,
    role: Optional[str] = None,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
    max_age_days: int = DEFAULT_LOG_MAX_AGE_DAYS,
    max_total_bytes: int = DEFAULT_LOG_MAX_TOTAL_BYTES,
) -> Optional[Path]:
    """Attach a per-role rotating file handler and global excepthooks.

    Files are placed in ``<logs_dir>/system/aurasprout-<role>.log`` so multiple
    AuraSprout processes (Desktop GUI, Web UI, Tray, CLI) never contend on the
    same rotating file handle. Idempotent for the same target log path.
    """
    global _HOOKS_INSTALLED

    resolved_paths = paths or SproutPaths()
    log_file = resolve_role_log_file(resolved_paths, role=role).resolve()
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

    global _PRUNE_STARTED
    with _PRUNE_LOCK:
        if not _PRUNE_STARTED:
            _PRUNE_STARTED = True
            threading.Thread(
                target=prune_logs,
                args=(resolved_paths.logs_dir,),
                kwargs={
                    "max_age_days": max_age_days,
                    "max_total_bytes": max_total_bytes,
                },
                name="aurasprout-log-prune",
                daemon=True,
            ).start()

    level = _resolve_log_level()
    root_logger = logging.getLogger()
    if root_logger.level == logging.NOTSET or root_logger.level > level:
        root_logger.setLevel(level)

    target_norm = os.path.normcase(str(log_file))
    for existing in list(root_logger.handlers):
        existing_path = getattr(existing, _HANDLER_ATTR, None)
        if existing_path == target_norm:
            return log_file
        if existing_path is not None:
            root_logger.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    try:
        handler = RotatingFileHandler(
            log_file,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
    except OSError:
        return None

    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s [%(levelname)s] [pid=%(process)d] %(name)s (%(threadName)s): %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    setattr(handler, _HANDLER_ATTR, target_norm)
    root_logger.addHandler(handler)
    handler.emit(
        logging.LogRecord(
            name="aurasprout",
            level=logging.INFO,
            pathname=__file__,
            lineno=0,
            msg="AuraSprout logging initialized (role=%s, pid=%d) -> %s",
            args=(sanitize_log_role(role), os.getpid(), str(log_file)),
            exc_info=None,
        )
    )

    if not _HOOKS_INSTALLED:
        _HOOKS_INSTALLED = True
        prev_sys_hook = sys.excepthook
        prev_thread_hook = getattr(threading, "excepthook", None)

        def _sys_excepthook(exc_type, exc_value, exc_tb):
            if not issubclass(exc_type, KeyboardInterrupt):
                logging.getLogger("aurasprout").critical(
                    "Uncaught exception on main thread",
                    exc_info=(exc_type, exc_value, exc_tb),
                )
            if prev_sys_hook is not None:
                prev_sys_hook(exc_type, exc_value, exc_tb)

        sys.excepthook = _sys_excepthook

        if prev_thread_hook is not None:
            def _thread_excepthook(args):
                if not issubclass(args.exc_type, SystemExit):
                    t_name = args.thread.name if args.thread else "unknown"
                    logging.getLogger("aurasprout").critical(
                        "Uncaught exception in thread %s",
                        t_name,
                        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
                    )
                prev_thread_hook(args)

            threading.excepthook = _thread_excepthook

    return log_file
