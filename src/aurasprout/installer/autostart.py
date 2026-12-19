"""Zero-privilege user-space launchers, desktop shortcuts, and autostart registration.

Uses strictly user-writable locations (`%APPDATA%`, `HKCU`, `~/.local/share`,
`~/.config/autostart`, `~/Library/LaunchAgents`) without `_winapi` or `ctypes.windll`.
"""

from __future__ import annotations

import logging
import os
import platform
import shlex
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from aurasprout.contracts.paths import (
    validate_identifier,
    windowless_creationflags as windowless_creationflags,
)

_LOG = logging.getLogger(__name__)


def _resolve_launcher_parts(python_exe: Path, cmd_rendered: str) -> tuple[str, str]:
    """Return `(executable_or_python, arguments)` handling `-m/-c`, `.py`, `python ...`, and console scripts."""
    stripped = (cmd_rendered or "").strip()
    if not stripped:
        return str(python_exe), ""
    if stripped.startswith(("-m ", "-c ")):
        return str(python_exe), stripped

    try:
        tokens = shlex.split(stripped, posix=(platform.system().lower() != "windows"))
    except ValueError:
        tokens = stripped.split()
    if not tokens:
        return str(python_exe), ""

    first = tokens[0]
    first_unquoted = (
        first[1:-1]
        if len(first) >= 2 and first[0] == first[-1] and first[0] in ('"', "'")
        else first
    )
    rest = (
        " ".join(tokens[1:])
        if platform.system().lower() == "windows"
        else " ".join(shlex.quote(t) for t in tokens[1:])
    )
    if Path(first_unquoted).name.lower() in ("python", "python3", "python.exe"):
        return str(python_exe), rest
    if first_unquoted.lower().endswith(".py"):
        return str(python_exe), stripped

    scripts_dir = Path(python_exe).resolve().parent
    is_win = platform.system().lower() == "windows"
    script_candidates = (
        [
            scripts_dir / f"{first_unquoted}.exe",
            scripts_dir / f"{first_unquoted}.cmd",
            scripts_dir / f"{first_unquoted}.bat",
            scripts_dir / first_unquoted,
        ]
        if is_win
        else [scripts_dir / first_unquoted]
    )
    for cand in script_candidates:
        if cand.exists() and cand.is_file():
            return str(cand), rest

    return str(python_exe), f"-m {stripped}"


def resolve_entry_point_invocation(
    python_exe: Path,
    entry_command: str,
    port: int = 8000,
    mvenv_root: Optional[Path] = None,
    extra_args: Optional[List[str]] = None,
) -> tuple[List[str], Dict[str, str]]:
    """Build argv list (`shell=False`) and MVenv environment variables for launching an entry point."""
    py_path = Path(python_exe).resolve()
    cmd_rendered = (entry_command or "").replace("{port}", str(port)).strip()
    exec_bin, exec_args = _resolve_launcher_parts(py_path, cmd_rendered)
    posix_split = platform.system().lower() != "windows"
    arg_tokens: List[str] = []
    if exec_args:
        try:
            arg_tokens = shlex.split(exec_args, posix=posix_split)
        except ValueError:
            arg_tokens = exec_args.split()
        # Strip literal outer quotes preserved by Windows shlex.split(posix=False)
        if not posix_split:
            arg_tokens = [
                t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in ('"', "'") else t
                for t in arg_tokens
            ]
    if extra_args:
        arg_tokens.extend(str(a) for a in extra_args)

    venv_dir = str(Path(mvenv_root).resolve()) if mvenv_root else str(py_path.parent.parent)
    scripts_dir = str(py_path.parent)
    existing_path = os.environ.get("PATH", "")
    env_updates = {
        "VIRTUAL_ENV": venv_dir,
        "PATH": f"{scripts_dir}{os.pathsep}{existing_path}" if existing_path else scripts_dir,
        "AURASPROUT_PORT": str(port),
    }
    return [exec_bin, *arg_tokens], env_updates


def resolve_windowless_python(python_exe: Path) -> Optional[Path]:
    """Return sibling `pythonw.exe` next to `python_exe` on Windows when present."""
    if platform.system().lower() != "windows":
        return None
    py = Path(python_exe).resolve()
    cand = py.with_name("pythonw.exe")
    if cand.exists() and cand.is_file():
        return cand
    return None


def write_windowless_pyw_launcher(
    pyw_path: Path,
    python_exe: Path,
    entry_command: str,
    port: int = 8000,
    mvenv_root: Optional[Path] = None,
    log_path: Optional[Path] = None,
    extra_env: Optional[Dict[str, str]] = None,
    preflight_path: Optional[Path] = None,
    dist_name: Optional[str] = None,
    extras: Optional[Sequence[str]] = None,
) -> Path:
    """Generate a `.pyw` windowless Python launcher with stdlib crash & drift guards."""
    py_path = Path(python_exe).resolve()
    cmd_rendered = (entry_command or "").replace("{port}", str(port)).strip()
    exec_bin, exec_args = _resolve_launcher_parts(py_path, cmd_rendered)
    argv, env_updates = resolve_entry_point_invocation(
        python_exe=py_path,
        entry_command=entry_command,
        port=port,
        mvenv_root=mvenv_root,
    )
    venv_dir = env_updates["VIRTUAL_ENV"]
    scripts_dir = str(py_path.parent)
    resolved_log = str(Path(log_path).resolve()) if log_path else ""
    default_preflight = Path(__file__).resolve().parents[1] / "launcher_preflight.py"
    resolved_preflight = (
        str(Path(preflight_path).resolve()) if preflight_path is not None else str(default_preflight)
    )
    resolved_extras = tuple(str(e) for e in (extras or ()))
    extra_defaults = {str(k): str(v) for k, v in (extra_env or {}).items()}
    is_python_host = Path(exec_bin).resolve() == py_path
    script_stem = Path(exec_bin).stem
    arg_list = list(argv[1:])

    pyw_target = Path(pyw_path).resolve()
    pyw_target.parent.mkdir(parents=True, exist_ok=True)
    pyw_code = f'''"""Auto-generated windowless GUI launcher by AuraSprout."""
from __future__ import annotations

import ctypes
import importlib.metadata
import importlib.util
import os
import runpy
import subprocess
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

_log_target = {resolved_log!r}
if _log_target:
    _desktop_log = Path(_log_target)
elif os.name == "nt":
    _desktop_log = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "AuraSprout" / "logs" / "aurasprout-desktop.log"
else:
    _desktop_log = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "aurasprout" / "logs" / "aurasprout-desktop.log"


def _inline_crash_report(_exc: BaseException) -> None:
    _ts = datetime.now(timezone.utc).isoformat()
    _tb = "".join(traceback.format_exception(type(_exc), _exc, _exc.__traceback__))
    _entry = f"[{{_ts}}] executable={{sys.executable}} prefix={{sys.prefix}} argv={{sys.argv!r}}\\n{{_tb}}\\n"
    try:
        _desktop_log.parent.mkdir(parents=True, exist_ok=True)
        with open(_desktop_log, "a", encoding="utf-8") as _fh:
            _fh.write(_entry)
    except OSError:
        pass
    _suppressed = (
        os.name != "nt"
        or os.environ.get("AURASPROUT_NO_DIALOG", "").strip().lower() in ("1", "true", "yes")
        or os.environ.get("CI", "").strip().lower() not in ("", "0", "false", "no")
        or bool(os.environ.get("PYTEST_CURRENT_TEST"))
    )
    if not _suppressed:
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                f"{{type(_exc).__name__}}: {{_exc}}\\n\\nCrash log:\\n{{_desktop_log}}",
                "AuraSprout Failed to Start",
                0x10,
            )
        except Exception:
            pass


_guarded = False
try:
    os.environ["VIRTUAL_ENV"] = {venv_dir!r}
    _scripts_dir = {scripts_dir!r}
    _cur_path = os.environ.get("PATH", "")
    os.environ["PATH"] = _scripts_dir + os.pathsep + _cur_path if _cur_path else _scripts_dir
    os.environ["AURASPROUT_PORT"] = {str(port)!r}
    for _k, _v in {extra_defaults!r}.items():
        os.environ.setdefault(_k, _v)

    if sys.stdout is None or sys.stderr is None:
        try:
            if _log_target:
                _desktop_log.parent.mkdir(parents=True, exist_ok=True)
                _stream = open(_desktop_log, "a", encoding="utf-8", buffering=1)
            else:
                _stream = open(os.devnull, "a", encoding="utf-8")
        except OSError:
            _stream = open(os.devnull, "a", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = _stream
        if sys.stderr is None:
            sys.stderr = _stream

    # Load stdlib-only preflight directly by filesystem path BEFORE any package import
    # so broken/missing deps or aurasprout/__init__.py eager imports never swallow errors.
    _preflight_file = {resolved_preflight!r}
    _dist_name = {dist_name!r}
    _extras = {resolved_extras!r}
    _preflight = None
    if _preflight_file and os.path.isfile(_preflight_file):
        _spec = importlib.util.spec_from_file_location("aurasprout_launcher_preflight", _preflight_file)
        if _spec is not None and _spec.loader is not None:
            _preflight = importlib.util.module_from_spec(_spec)
            sys.modules[_spec.name] = _preflight
            _spec.loader.exec_module(_preflight)

    _args = {arg_list!r} + list(sys.argv[1:])

    def _run_target() -> int:
        if _preflight is not None and _dist_name:
            _preflight.ensure_editable_deps_synced(
                _dist_name,
                extras=_extras,
                log_path=_desktop_log,
            )
        if {is_python_host!r}:
            if _args and _args[0] == "-m" and len(_args) >= 2:
                _mod = _args[1]
                sys.argv = [_mod] + _args[2:]
                runpy.run_module(_mod, run_name="__main__", alter_sys=True)
            elif _args and _args[0] == "-c" and len(_args) >= 2:
                sys.argv = ["-c"] + _args[2:]
                exec(compile(_args[1], "<aurasprout-pyw>", "exec"), {{"__name__": "__main__"}})
            elif _args:
                sys.argv = list(_args)
                runpy.run_path(_args[0], run_name="__main__")
            return 0
        _eps = list(importlib.metadata.entry_points(group="console_scripts", name={script_stem!r}))
        if not _eps:
            _eps = list(importlib.metadata.entry_points(group="gui_scripts", name={script_stem!r}))
        if _eps:
            sys.argv = [{exec_bin!r}] + _args
            _ret = _eps[0].load()()
            return _ret if isinstance(_ret, int) else 0
        _flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return int(subprocess.call([{exec_bin!r}] + _args, creationflags=_flags))

    if _preflight is not None:
        _guarded = True
        _rc = _preflight.run_with_crash_guard(_run_target, app_name="AuraSprout", log_path=_desktop_log)
    else:
        _rc = _run_target()
    if isinstance(_rc, int) and _rc != 0:
        raise SystemExit(_rc)
except SystemExit as _se:
    if not _guarded and _se.code not in (None, 0):
        _inline_crash_report(_se)
    raise
except BaseException as _exc:
    if not _guarded:
        _inline_crash_report(_exc)
    raise SystemExit(1)
'''
    pyw_target.write_text(pyw_code, encoding="utf-8")
    return pyw_target


def generate_launchers(
    install_dir: Path,
    app_id: str,
    python_exe: Path,
    entrypoint_command: str,
    port: int = 8000,
    mvenv_root: Path | None = None,
) -> Dict[str, str]:
    """Generate native user-space launcher scripts (`bat`/`ps1`/`pyw` on Windows, `sh` on POSIX)."""
    safe_id = validate_identifier(app_id, "appId")
    target_dir = Path(install_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    py_path = Path(python_exe).resolve()
    py_str = str(py_path)
    venv_root_str = str(Path(mvenv_root).resolve()) if mvenv_root else str(target_dir)

    cmd_rendered = (entrypoint_command or f"{safe_id}").replace("{port}", str(port))
    exec_bin, exec_args = _resolve_launcher_parts(py_path, cmd_rendered)
    args_suffix = f" {exec_args}" if exec_args else ""
    launchers: Dict[str, str] = {}

    if platform.system().lower() == "windows":
        bat_path = target_dir / f"run-{safe_id}.bat"
        bat_content = (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "VIRTUAL_ENV={venv_root_str}"\r\n'
            f'set "PATH={Path(py_str).parent};%PATH%"\r\n'
            f'"{exec_bin}"{args_suffix} %*\r\n'
        )
        bat_path.write_text(bat_content, encoding="utf-8")
        launchers["bat"] = str(bat_path)

        ps1_path = target_dir / f"run-{safe_id}.ps1"
        ps1_content = (
            f'$env:VIRTUAL_ENV = "{venv_root_str}"\n'
            f'$env:PATH = "{Path(py_str).parent};$env:PATH"\n'
            f'& "{exec_bin}"{args_suffix} @args\n'
        )
        ps1_path.write_text(ps1_content, encoding="utf-8")
        launchers["ps1"] = str(ps1_path)

        app_data_dir = target_dir / "app_data"
        log_file = (app_data_dir if app_data_dir.exists() else target_dir) / f"{safe_id}-launch.log"
        pyw_path = write_windowless_pyw_launcher(
            pyw_path=target_dir / f"launch-{safe_id}.pyw",
            python_exe=py_path,
            entry_command=entrypoint_command or safe_id,
            port=port,
            mvenv_root=mvenv_root,
            log_path=log_file,
        )
        launchers["pyw"] = str(pyw_path)
        pythonw_exe = resolve_windowless_python(py_path)
        if pythonw_exe is not None:
            launchers["pythonw"] = str(pythonw_exe)
    else:
        sh_path = target_dir / f"run-{safe_id}.sh"
        if exec_args == f"-m {cmd_rendered.strip()}":
            sh_tokens = "-m " + " ".join(shlex.quote(tok) for tok in cmd_rendered.split())
        else:
            sh_tokens = exec_args
        sh_suffix = f" {sh_tokens}" if sh_tokens else ""
        sh_content = (
            "#!/bin/sh\n"
            f"export VIRTUAL_ENV={shlex.quote(venv_root_str)}\n"
            f'export PATH={shlex.quote(str(Path(py_str).parent))}:"$PATH"\n'
            f'exec {shlex.quote(exec_bin)}{sh_suffix} "$@"\n'
        )
        sh_path.write_text(sh_content, encoding="utf-8")
        try:
            os.chmod(sh_path, 0o755)
        except OSError as exc:
            _LOG.debug("Could not chmod launcher %s: %s", sh_path, exc)
        launchers["sh"] = str(sh_path)

    return launchers


def resolve_user_desktop_dir(desktop_dir: Optional[Path] = None) -> Path:
    """Resolve user's Desktop directory, respecting Windows folder redirection (e.g. OneDrive)."""
    if desktop_dir is not None:
        return Path(desktop_dir).resolve()

    home = Path.home()
    if platform.system().lower() == "windows":
        import winreg

        for subkey in (
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
        ):
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as rk:
                    raw_val, _ = winreg.QueryValueEx(rk, "Desktop")
                    expanded = os.path.expandvars(str(raw_val or "").strip())
                    if expanded:
                        cand = Path(expanded)
                        if cand.exists():
                            return cand.resolve()
            except OSError:
                continue

        onedrive_desktop = home / "OneDrive" / "Desktop"
        if (home / "Desktop").exists():
            return (home / "Desktop").resolve()
        if onedrive_desktop.exists():
            return onedrive_desktop.resolve()

    return (home / "Desktop").resolve()


DEFAULT_START_MENU_SUBFOLDER = "AuraCore"


def resolve_start_menu_subfolder(subfolder: Optional[str] = None) -> str:
    """Resolve Start Menu subfolder: explicit arg -> ``AURASPROUT_START_MENU_SUBFOLDER`` -> ``AuraCore``."""
    if subfolder is not None and subfolder.strip():
        return subfolder.strip()
    env_val = os.environ.get("AURASPROUT_START_MENU_SUBFOLDER", "").strip()
    return env_val or DEFAULT_START_MENU_SUBFOLDER


def create_user_start_menu_shortcut(
    app_id: str,
    display_name: str,
    launcher_path: Path,
    working_dir: Optional[Path] = None,
    description: str = "",
    arguments: str = "",
    icon_path: Optional[Path] = None,
    subfolder: Optional[str] = None,
    start_menu_dir: Optional[Path] = None,
    refresh_cache: bool = True,
) -> Optional[Path]:
    """Register a user-space Start Menu shortcut via AuraSeed and refresh OS shell cache."""
    if os.environ.get("AURASEED_DISABLE_SHORTCUTS", "").strip().lower() in ("1", "true", "yes"):
        return None
    from auraseed.lifecycle import register_start_menu_launcher

    safe_id = validate_identifier(app_id, "appId")
    resolved_subfolder = resolve_start_menu_subfolder(subfolder)
    res = register_start_menu_launcher(
        app_name=safe_id,
        target_path=Path(launcher_path).resolve(),
        display_name=display_name or safe_id,
        arguments=arguments,
        working_dir=working_dir,
        description=description or display_name or safe_id,
        icon_path=icon_path,
        subfolder=resolved_subfolder,
        start_menu_dir=start_menu_dir,
        refresh_cache=refresh_cache,
    )
    sc = res.get("shortcut_path")
    return Path(sc) if sc else None


def create_user_desktop_shortcut(
    app_id: str,
    display_name: str,
    launcher_path: Path,
    desktop_dir: Optional[Path] = None,
    pythonw_path: Optional[Path] = None,
    icon_path: Optional[Path] = None,
) -> Optional[Path]:
    """Create a user-space desktop shortcut (with .lnk icon on Windows when icon_path is given)."""
    safe_id = validate_identifier(app_id, "appId")
    desktop = resolve_user_desktop_dir(desktop_dir)
    if not desktop.exists():
        return None

    sys_name = platform.system().lower()
    if sys_name == "windows":
        resolved_launcher = Path(launcher_path).resolve()
        is_pyw = resolved_launcher.suffix.lower() == ".pyw" and pythonw_path is not None
        if icon_path is not None and Path(icon_path).is_file():
            lnk_name = (display_name or safe_id).strip() or safe_id
            lnk_path = desktop / f"{lnk_name}.lnk"
            target_exe = str(Path(pythonw_path).resolve()) if is_pyw else str(resolved_launcher)
            args_str = f'"{resolved_launcher}"' if is_pyw else ""
            def ps_escape(s: object) -> str:
                return str(s).replace("'", "''")
            ps_script = (
                "$ws = New-Object -ComObject WScript.Shell; "
                f"$sc = $ws.CreateShortcut('{ps_escape(lnk_path)}'); "
                f"$sc.TargetPath = '{ps_escape(target_exe)}'; "
                f"$sc.Arguments = '{ps_escape(args_str)}'; "
                f"$sc.WorkingDirectory = '{ps_escape(resolved_launcher.parent)}'; "
                f"$sc.IconLocation = '{ps_escape(Path(icon_path).resolve())},0'; "
                f"$sc.Description = '{ps_escape(display_name or safe_id)}'; "
                "$sc.Save()"
            )
            try:
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    shell=False,
                    timeout=15,
                    creationflags=windowless_creationflags(),
                )
                if res.returncode == 0 and lnk_path.is_file():
                    return lnk_path
            except Exception:
                pass

        cmd_shortcut = desktop / f"{safe_id}.cmd"
        if is_pyw and pythonw_path is not None:
            cmd_shortcut.write_text(
                f'@echo off\r\nstart "" /B "{Path(pythonw_path).resolve()}" "{resolved_launcher}" %*\r\n',
                encoding="utf-8",
            )
        else:
            cmd_shortcut.write_text(
                f'@echo off\r\ncall "{resolved_launcher}" %*\r\n',
                encoding="utf-8",
            )
        return cmd_shortcut

    desktop_entry = desktop / f"aurasprout-{safe_id}.desktop"
    resolved_exec = str(Path(launcher_path).resolve()).replace('"', '\\"')
    desktop_entry.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name={display_name or safe_id}\n"
        f'Exec="{resolved_exec}"\n'
        "Terminal=false\n",
        encoding="utf-8",
    )
    try:
        os.chmod(desktop_entry, 0o755)
    except OSError as exc:
        _LOG.debug("Could not chmod desktop file %s: %s", desktop_entry, exc)
    return desktop_entry


def configure_user_autostart(
    app_id: str,
    command: List[str],
    enabled: bool = True,
    autostart_dir: Path | None = None,
) -> Optional[Path]:
    """Enable or disable opt-in user-space login autostart for an app."""
    safe_id = validate_identifier(app_id, "appId")
    sys_name = platform.system().lower()

    if sys_name == "windows":
        if autostart_dir is None:
            appdata = os.environ.get("APPDATA")
            target_dir = (
                Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
                if appdata
                else (Path.home() / ".config" / "aurasprout" / "autostart")
            )
        else:
            target_dir = Path(autostart_dir).resolve()
        startup_script = target_dir / f"aurasprout-{safe_id}.cmd"
        if not enabled:
            if startup_script.exists():
                startup_script.unlink()
            return None
        target_dir.mkdir(parents=True, exist_ok=True)
        win_cmd = subprocess.list2cmdline([str(c) for c in command])
        startup_script.write_text(f'@echo off\r\nstart "" /B {win_cmd}\r\n', encoding="utf-8")
        return startup_script

    if sys_name == "darwin":
        from xml.sax.saxutils import escape as xml_escape

        agents_dir = (
            Path(autostart_dir).resolve()
            if autostart_dir
            else (Path.home() / "Library" / "LaunchAgents")
        )
        plist_path = agents_dir / f"io.aurasprout.{safe_id}.plist"
        if not enabled:
            if plist_path.exists():
                plist_path.unlink()
            return None
        agents_dir.mkdir(parents=True, exist_ok=True)
        args_xml = "\n    ".join(f"<string>{xml_escape(str(c))}</string>" for c in command)
        plist_path.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f"  <key>Label</key><string>io.aurasprout.{safe_id}</string>\n"
            f"  <key>ProgramArguments</key><array>\n    {args_xml}\n  </array>\n"
            "  <key>RunAtLoad</key><true/>\n"
            "</dict></plist>\n",
            encoding="utf-8",
        )
        return plist_path

    xdg_autostart = (
        Path(autostart_dir).resolve() if autostart_dir else (Path.home() / ".config" / "autostart")
    )
    desktop_path = xdg_autostart / f"aurasprout-{safe_id}.desktop"
    if not enabled:
        if desktop_path.exists():
            desktop_path.unlink()
        return None
    xdg_autostart.mkdir(parents=True, exist_ok=True)
    desktop_exec = " ".join(
        '"' + str(c).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$") + '"'
        for c in command
    )
    desktop_path.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name=AuraSprout {safe_id}\n"
        f"Exec={desktop_exec}\n"
        "X-GNOME-Autostart-enabled=true\n",
        encoding="utf-8",
    )
    return desktop_path
