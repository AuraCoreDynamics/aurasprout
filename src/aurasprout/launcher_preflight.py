"""100% standalone stdlib crash guard, uv probe, and editable SHA-256 drift guard.

CRITICAL INVARIANT: This module MUST import ONLY Python 3.11+ standard library
modules — ZERO third-party packages, ZERO ``auraseed``, and ZERO ``aurasprout``
imports. It is loaded directly by filesystem path via
``importlib.util.spec_from_file_location`` from ``.pyw`` launchers *before* any
``import aurasprout`` so that missing/broken dependencies (including ``auraseed``
or ``aurasprout/__init__.py`` eager imports) can never silently swallow a crash.
"""

from __future__ import annotations

import ctypes
import hashlib
import importlib.metadata
import json
import logging
import logging.handlers
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urlparse
from urllib.request import url2pathname

_STAMP_FILENAME = ".aurasprout-deps.sha256"
_UV_EXCLUDES_FILENAME = "uv-self-heal-excludes.txt"
_LOG_MAX_BYTES = 2 * 1024 * 1024
_LOG_BACKUP_COUNT = 3
_MB_ICONERROR = 0x10
_CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)
_HEX_CHARS = frozenset("0123456789abcdef")


def _is_windows() -> bool:
    return sys.platform == "win32"


def default_desktop_log_path() -> Path:
    """Return the platform-standard rotating desktop log path."""
    if _is_windows():
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "AuraSprout" / "logs" / "aurasprout-desktop.log"
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "aurasprout" / "logs" / "aurasprout-desktop.log"


def _dialogs_suppressed() -> bool:
    """Return True when native OS error dialogs must be bypassed."""
    if not _is_windows():
        return True
    if os.environ.get("AURASPROUT_NO_DIALOG", "").strip().lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("CI", "").strip().lower() not in ("", "0", "false", "no"):
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    return False


def write_crash_log(
    exc: BaseException,
    *,
    log_path: Optional[Path] = None,
    context: Optional[str] = None,
) -> Path:
    """Append a structured crash record via ``RotatingFileHandler`` (2 MB x 3)."""
    target = Path(log_path) if log_path is not None else default_desktop_log_path()
    ts = datetime.now(timezone.utc).isoformat()
    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    lines = [
        f"[{ts}] AuraSprout launcher crash",
        f"executable={sys.executable}",
        f"prefix={sys.prefix}",
        f"argv={sys.argv!r}",
    ]
    if context:
        lines.append(f"context={context}")
    lines.append(tb_text.rstrip())
    payload = "\n".join(lines) + "\n"

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            filename=str(target),
            maxBytes=_LOG_MAX_BYTES,
            backupCount=_LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        try:
            handler.setFormatter(logging.Formatter("%(message)s"))
            record = logging.LogRecord(
                name="aurasprout.launcher_preflight",
                level=logging.ERROR,
                pathname=__file__,
                lineno=0,
                msg=payload,
                args=(),
                exc_info=None,
            )
            handler.emit(record)
            handler.flush()
        finally:
            handler.close()
    except OSError:
        if sys.stderr is not None:
            try:
                sys.stderr.write(payload)
                sys.stderr.flush()
            except OSError:
                pass
    return target


def show_native_error_dialog(title: str, message: str) -> bool:
    """Display a native Windows ``MessageBoxW`` error dialog unless suppressed."""
    if _dialogs_suppressed():
        return False
    try:
        ctypes.windll.user32.MessageBoxW(None, str(message), str(title), _MB_ICONERROR)
        return True
    except (AttributeError, OSError, TypeError, ValueError):
        return False


def run_with_crash_guard(
    fn: Callable[[], Any],
    *,
    app_name: str = "AuraSprout",
    log_path: Optional[Path] = None,
) -> int:
    """Execute ``fn()`` under a top-level ``BaseException`` guard returning an exit code."""
    try:
        result = fn()
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        exit_code = code if isinstance(code, int) else 1
        target = write_crash_log(
            exc,
            log_path=log_path,
            context=f"{app_name} exited abnormally (SystemExit code={code!r})",
        )
        show_native_error_dialog(
            f"{app_name} Failed to Start",
            f"{app_name} exited unexpectedly (code {code!r}).\n\nCrash log:\n{target}",
        )
        return exit_code
    except BaseException as exc:
        target = write_crash_log(
            exc,
            log_path=log_path,
            context=f"{app_name} unhandled {type(exc).__name__}",
        )
        summary = str(exc).strip() or type(exc).__name__
        show_native_error_dialog(
            f"{app_name} Failed to Start",
            f"{type(exc).__name__}: {summary}\n\nCrash log:\n{target}",
        )
        return 1

    if isinstance(result, int):
        return result
    return 0


def discover_uv_standalone() -> Optional[Path]:
    """Locate ``uv`` following frozen precedence with zero third-party imports.

    Precedence:
    1. ``AURASPROUT_UV_PATH``
    2. ``AURASEED_UV_PATH``
    3. ``%LOCALAPPDATA%\\AuraCore\\tools\\uv.exe`` (POSIX: ``$XDG_DATA_HOME/auracore/tools/uv``)
    4. ``<sys.prefix>\\Scripts\\uv.exe`` (POSIX: ``<sys.prefix>/bin/uv``)
    5. ``shutil.which("uv")``
    """
    candidates: List[Path] = []
    for env_key in ("AURASPROUT_UV_PATH", "AURASEED_UV_PATH"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            candidates.append(Path(raw))

    if _is_windows():
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        candidates.append(Path(local_app) / "AuraCore" / "tools" / "uv.exe")
        candidates.append(Path(sys.prefix) / "Scripts" / "uv.exe")
    else:
        xdg_data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
        candidates.append(Path(xdg_data) / "auracore" / "tools" / "uv")
        candidates.append(Path(sys.prefix) / "bin" / "uv")

    for cand in candidates:
        if cand.is_file():
            return cand

    found = shutil.which("uv")
    return Path(found) if found else None


def _file_url_to_path(url: str) -> Optional[Path]:
    """Convert a ``file:`` URI (Windows, UNC, or POSIX) into a local ``Path``."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "file":
        return None
    if parsed.netloc and parsed.netloc.lower() != "localhost":
        raw_path = f"//{parsed.netloc}{parsed.path}"
    else:
        raw_path = parsed.path
    local = url2pathname(raw_path)
    return Path(local) if local else None


def detect_editable_repo_root(dist_name: str = "aurasprout") -> Optional[Path]:
    """Return the local repo root if ``dist_name`` is an editable install, else ``None``."""
    try:
        dist = importlib.metadata.distribution(dist_name)
    except importlib.metadata.PackageNotFoundError:
        return None

    raw = dist.read_text("direct_url.json")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None

    dir_info = data.get("dir_info")
    if not isinstance(dir_info, dict) or dir_info.get("editable") is not True:
        return None

    url = data.get("url")
    if not isinstance(url, str) or not url.lower().startswith("file:"):
        return None

    return _file_url_to_path(url)


def compute_editable_deps_sha256(
    pyproject_path: Path,
    *,
    extras: Sequence[str] = (),
) -> str:
    """Compute canonical 64-hex SHA-256 over ``[project].dependencies`` plus active extras."""
    with open(pyproject_path, "rb") as fh:
        doc = tomllib.load(fh)

    project = doc.get("project") if isinstance(doc, dict) else {}
    if not isinstance(project, dict):
        project = {}

    entries: List[str] = []
    base_deps = project.get("dependencies")
    if isinstance(base_deps, list):
        entries.extend(str(item) for item in base_deps)

    opt_deps = project.get("optional-dependencies")
    if isinstance(opt_deps, dict):
        for extra in extras:
            key = str(extra).strip()
            if not key:
                continue
            extra_list = opt_deps.get(key)
            if isinstance(extra_list, list):
                entries.extend(str(item) for item in extra_list)

    normalized = sorted({entry.strip() for entry in entries if entry.strip()})
    payload = "\n".join(normalized).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def deps_stamp_path(prefix: Optional[Path] = None) -> Path:
    """Return the path to ``.aurasprout-deps.sha256`` for ``prefix`` (default ``sys.prefix``)."""
    return Path(prefix if prefix is not None else sys.prefix) / _STAMP_FILENAME


def _is_valid_sha256_hex(digest: str) -> bool:
    return len(digest) == 64 and all(ch in _HEX_CHARS for ch in digest)


def _write_file_atomic(target: Path, content: str) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        return target
    except Exception:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def write_deps_stamp_atomic(sha256_hex: str, *, prefix: Optional[Path] = None) -> Path:
    """Atomically write ``.aurasprout-deps.sha256`` via temp file + ``fsync`` + ``os.replace``."""
    digest = sha256_hex.strip().lower()
    if not _is_valid_sha256_hex(digest):
        raise ValueError(f"Expected 64-char lowercase hex SHA-256 digest, got: {sha256_hex!r}")
    return _write_file_atomic(deps_stamp_path(prefix), digest + "\n")


def check_editable_deps_drift(
    dist_name: str = "aurasprout",
    *,
    prefix: Optional[Path] = None,
    extras: Sequence[str] = (),
) -> Optional[bool]:
    """Check editable dependency drift in steady-state (< 10 ms, zero subprocesses).

    Returns:
    - ``None`` if ``dist_name`` is NOT an editable install.
    - ``True`` if the recorded SHA-256 stamp matches ``pyproject.toml``.
    - ``False`` if the stamp is missing, unreadable, malformed, or mismatched.
    """
    repo_root = detect_editable_repo_root(dist_name)
    if repo_root is None:
        return None

    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        return False

    stamp_file = deps_stamp_path(prefix)
    if not stamp_file.is_file():
        return False

    try:
        recorded = stamp_file.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return False

    if not _is_valid_sha256_hex(recorded):
        return False

    expected = compute_editable_deps_sha256(pyproject_path, extras=extras)
    return recorded == expected


def _resolve_console_python(python_exe: Optional[Path] = None) -> Path:
    """Resolve sibling ``python.exe`` when given ``pythonw.exe`` so consoles stay visible."""
    py = Path(python_exe if python_exe is not None else sys.executable)
    if py.name.lower() == "pythonw.exe":
        return py.with_name("python.exe")
    return py


def _ensure_uv_self_heal_excludes_file() -> Path:
    """Return a file listing ``uv`` so Windows ``uv pip install --excludes`` cannot self-overwrite."""
    content = "uv\n"
    candidates = [
        default_desktop_log_path().parent.parent / _UV_EXCLUDES_FILENAME,
        Path(tempfile.gettempdir()) / f"aurasprout-{_UV_EXCLUDES_FILENAME}",
    ]
    last_err: Optional[OSError] = None
    for target in candidates:
        try:
            if target.is_file() and target.read_text(encoding="utf-8") == content:
                return target
            return _write_file_atomic(target, content)
        except OSError as exc:
            last_err = exc
    if last_err is not None:
        raise last_err
    return candidates[0]


def build_self_heal_command(
    repo_root: Path,
    *,
    python_exe: Optional[Path] = None,
    extras: Sequence[str] = (),
    index_url: Optional[str] = None,
    find_links: Optional[Path] = None,
    offline: bool = False,
) -> List[str]:
    """Build the editable reinstall command preferring standalone ``uv`` with ``pip`` fallback."""
    py = str(_resolve_console_python(python_exe))
    clean_extras = [e.strip() for e in extras if e and e.strip()]
    target = f"{repo_root}[{','.join(clean_extras)}]" if clean_extras else str(repo_root)

    uv = discover_uv_standalone()
    if uv is not None:
        cmd: List[str] = [str(uv), "pip", "install", "--python", py, "--no-python-downloads"]
        # uv 0.14+ has no --no-upgrade-package flag; --excludes omits uv from resolution
        # so a running <venv>\Scripts\uv.exe cannot fail with WinError 5 / 32 self-overwrite.
        if _is_windows():
            cmd.extend(["--excludes", str(_ensure_uv_self_heal_excludes_file())])
        if offline:
            cmd.append("--offline")
        if find_links is not None:
            cmd.extend(["--no-index", "--find-links", str(find_links)])
        elif index_url:
            cmd.extend(["--index-url", index_url])
        cmd.extend(["-e", target])
        return cmd

    cmd = [py, "-m", "pip", "install"]
    if find_links is not None:
        cmd.extend(["--no-index", "--find-links", str(find_links)])
    elif offline:
        cmd.append("--no-index")
    elif index_url:
        cmd.extend(["--index-url", index_url])
    cmd.extend(["-e", target])
    return cmd


def _emit_tee_line(text: str, log_fh: Any) -> None:
    if sys.stdout is not None:
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except UnicodeEncodeError:
            enc = getattr(sys.stdout, "encoding", None) or "utf-8"
            safe = text.encode(enc, errors="replace").decode(enc, errors="replace")
            sys.stdout.write(safe)
            sys.stdout.flush()
        except OSError:
            pass
    log_fh.write(text)
    log_fh.flush()


def run_console_tee_main(argv: Sequence[str]) -> int:
    """Stream a child install command synchronously to both visible stdout and ``--log``.

    Expected CLI format:
    ``--tee-sync --log <log_path> [--stamp <stamp_path> --hash <sha256>] -- <cmd...>``

    Writes ``<stamp_path>`` atomically ONLY when the child process exits with code ``0``.
    """
    args = list(argv)
    if "--" not in args:
        if sys.stderr is not None:
            sys.stderr.write("Missing '--' separator before command.\n")
        return 2
    sep = args.index("--")
    options = args[:sep]
    child_cmd = args[sep + 1 :]
    if not child_cmd:
        if sys.stderr is not None:
            sys.stderr.write("Missing command after '--'.\n")
        return 2

    log_raw: Optional[str] = None
    stamp_raw: Optional[str] = None
    hash_raw: Optional[str] = None
    idx = 0
    while idx < len(options):
        tok = options[idx]
        if tok == "--tee-sync":
            idx += 1
        elif tok == "--log" and idx + 1 < len(options):
            log_raw = options[idx + 1]
            idx += 2
        elif tok == "--stamp" and idx + 1 < len(options):
            stamp_raw = options[idx + 1]
            idx += 2
        elif tok == "--hash" and idx + 1 < len(options):
            hash_raw = options[idx + 1]
            idx += 2
        else:
            if sys.stderr is not None:
                sys.stderr.write(f"Unknown or incomplete option: {tok}\n")
            return 2

    if not log_raw:
        if sys.stderr is not None:
            sys.stderr.write("Missing required --log option.\n")
        return 2

    log_file = Path(log_raw)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).isoformat()

    with open(log_file, "a", encoding="utf-8") as log_fh:
        _emit_tee_line(f"[{ts}] AuraSprout self-heal: {' '.join(child_cmd)}\n", log_fh)
        child_env = os.environ.copy()
        child_env["UV_PYTHON_DOWNLOADS"] = "never"
        try:
            proc = subprocess.Popen(
                child_cmd,
                env=child_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            _emit_tee_line(f"[{ts}] Failed to launch command: {exc}\n", log_fh)
            return 1

        if proc.stdout is not None:
            for line in proc.stdout:
                _emit_tee_line(line, log_fh)
            proc.stdout.close()
        rc = int(proc.wait())
        end_ts = datetime.now(timezone.utc).isoformat()
        _emit_tee_line(f"[{end_ts}] AuraSprout self-heal exited with code {rc}\n", log_fh)

    if rc == 0 and stamp_raw and hash_raw:
        digest = hash_raw.strip().lower()
        if _is_valid_sha256_hex(digest):
            _write_file_atomic(Path(stamp_raw), digest + "\n")
        else:
            return 2

    return rc


def trigger_visible_self_heal(
    repo_root: Path,
    *,
    expected_sha256: str,
    prefix: Optional[Path] = None,
    log_path: Optional[Path] = None,
    extras: Sequence[str] = (),
    index_url: Optional[str] = None,
    find_links: Optional[Path] = None,
    offline: bool = False,
) -> int:
    """Spawn a visible console tee runner to sync editable deps without pipe-blanking."""
    resolved_prefix = Path(prefix if prefix is not None else sys.prefix)
    resolved_log = Path(log_path if log_path is not None else default_desktop_log_path())
    stamp_file = deps_stamp_path(resolved_prefix)
    console_python = _resolve_console_python(Path(sys.executable))

    install_cmd = build_self_heal_command(
        repo_root,
        python_exe=console_python,
        extras=extras,
        index_url=index_url,
        find_links=find_links,
        offline=offline,
    )
    tee_cmd = [
        str(console_python),
        str(Path(__file__).resolve()),
        "--tee-sync",
        "--log",
        str(resolved_log),
        "--stamp",
        str(stamp_file),
        "--hash",
        expected_sha256.strip().lower(),
        "--",
        *install_cmd,
    ]

    # CRITICAL WINDOWS RULE: Inherit console handles (stdout=None, stderr=None)
    # so CREATE_NEW_CONSOLE renders live tee output instead of a blank window.
    run_kwargs: Dict[str, Any] = {
        "stdout": None,
        "stderr": None,
        "check": False,
    }
    if _is_windows():
        run_kwargs["creationflags"] = _CREATE_NEW_CONSOLE

    result = subprocess.run(tee_cmd, **run_kwargs)
    rc = int(result.returncode)
    if rc != 0:
        write_crash_log(
            RuntimeError(f"Editable dependency self-heal failed (exit code {rc})"),
            log_path=resolved_log,
            context=f"command={' '.join(install_cmd)}",
        )
        show_native_error_dialog(
            "AuraSprout Dependency Sync Failed",
            f"Dependency sync exited with code {rc}.\n\nSee log:\n{resolved_log}",
        )
    return rc


def ensure_editable_deps_synced(
    dist_name: str = "aurasprout",
    *,
    prefix: Optional[Path] = None,
    log_path: Optional[Path] = None,
    extras: Sequence[str] = (),
    index_url: Optional[str] = None,
    find_links: Optional[Path] = None,
    offline: bool = False,
) -> Optional[int]:
    """Trigger visible editable self-heal if and only if drift is detected."""
    if os.environ.get("AURASPROUT_SKIP_SELF_HEAL") == "1":
        return None

    drift_ok = check_editable_deps_drift(dist_name, prefix=prefix, extras=extras)
    if drift_ok is not False:
        return None

    repo_root = detect_editable_repo_root(dist_name)
    if repo_root is None:
        return None

    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        raise RuntimeError(
            f"Editable install for {dist_name!r} points to missing pyproject.toml: {pyproject_path}"
        )

    expected_sha = compute_editable_deps_sha256(pyproject_path, extras=extras)
    rc = trigger_visible_self_heal(
        repo_root,
        expected_sha256=expected_sha,
        prefix=prefix,
        log_path=log_path,
        extras=extras,
        index_url=index_url,
        find_links=find_links,
        offline=offline,
    )
    if rc != 0:
        raise RuntimeError(f"Editable dependency sync failed for {dist_name!r} (exit code {rc})")
    return 0


if __name__ == "__main__":
    if "--tee-sync" in sys.argv[1:]:
        raise SystemExit(run_console_tee_main(sys.argv[1:]))
    if sys.stderr is not None:
        sys.stderr.write(
            "Usage: python launcher_preflight.py --tee-sync "
            "--log <path> [--stamp <path> --hash <sha256>] -- <cmd...>\n"
        )
    raise SystemExit(2)
