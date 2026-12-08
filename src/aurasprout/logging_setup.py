"""Centralized rotating file logging setup for AuraSprout."""

from __future__ import annotations

import logging
import os
import sys
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from aurasprout.contracts.paths import SproutPaths

_HANDLER_ATTR = "_aurasprout_log_path"
_HOOKS_INSTALLED = False


def _resolve_log_level() -> int:
    raw = (os.environ.get("AURASPROUT_LOG_LEVEL") or "INFO").strip().upper()
    return getattr(logging, raw, logging.INFO)


def configure_logging(
    paths: Optional[SproutPaths] = None,
    *,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
) -> Optional[Path]:
    """Attach a rotating file handler at ``paths.app_log_file`` and global excepthooks.

    Idempotent: calling multiple times for the same log path will not attach
    duplicate handlers. Returns the active log file path, or ``None`` if the
    log directory could not be created/opened.
    """
    global _HOOKS_INSTALLED

    resolved_paths = paths or SproutPaths()
    log_file = resolved_paths.app_log_file.resolve()
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None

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
            # User root changed (e.g. across tests or --user-root override); replace old file handler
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
            "%(asctime)s [%(levelname)s] %(name)s (%(threadName)s): %(message)s",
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
            msg="AuraSprout logging initialized -> %s",
            args=(str(log_file),),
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
