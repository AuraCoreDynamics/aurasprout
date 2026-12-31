"""Zero-privilege standalone installation and full OS/user cleanup for AuraSprout."""

from __future__ import annotations

import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import venv
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional, Sequence, Tuple

from aurasprout import __version__ as _AURASPROUT_VERSION
from aurasprout.contracts.paths import (
    SproutPaths,
    default_user_data_root,
    validate_within_root,
    windowless_creationflags,
)
from aurasprout.installer.autostart import (
    create_user_desktop_shortcut,
    resolve_start_menu_subfolder,
    resolve_user_desktop_dir,
    resolve_windowless_python,
    write_windowless_pyw_launcher,
)
from aurasprout.installer.registry import InstalledAppRecord, InstalledAppsRegistry
from aurasprout.launcher_preflight import default_desktop_log_path
from aurasprout.skills_bundle import stage_aurasprout_bundle

if TYPE_CHECKING:
    from aurasprout.catalog.manager import SproutCatalogManager
    from aurasprout.catalog.sources import CatalogSourcesRegistry

_LOG = logging.getLogger(__name__)


def _clean_venv_env() -> Dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    return env


def _norm_path_str(p: Path) -> str:
    return os.path.normcase(os.path.normpath(str(p.resolve())))


def _win_delete_registry_tree(subkey: str) -> List[str]:
    if platform.system().lower() != "windows":
        return []
    import winreg

    deleted: List[str] = []

    def _recurse(path: str) -> None:
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ | winreg.KEY_WRITE
            )
        except OSError:
            return
        subkeys: List[str] = []
        try:
            idx = 0
            while True:
                try:
                    subkeys.append(winreg.EnumKey(key, idx))
                    idx += 1
                except OSError:
                    break
        finally:
            winreg.CloseKey(key)

        for child in subkeys:
            _recurse(f"{path}\\{child}")

        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
            deleted.append(f"HKCU\\{path}")
        except OSError:
            pass

    _recurse(subkey)
    return deleted


def _win_read_registry_value(subkey: str, value_name: str) -> Optional[str]:
    if platform.system().lower() != "windows":
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, value_name)
            return str(val) if val is not None else None
    except OSError:
        return None


def _win_cleanup_hkcu_env(
    prefixes: Tuple[str, ...] = ("AURASPROUT_",),
    path_dirs_to_remove: Iterable[Path] = (),
    env_subkey: str = "Environment",
) -> Tuple[List[str], bool]:
    if platform.system().lower() != "windows":
        return [], False
    import winreg

    removed_vars: List[str] = []
    path_modified = False
    remove_norms = {_norm_path_str(Path(p)) for p in path_dirs_to_remove}

    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            env_subkey,
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        )
    except OSError:
        return removed_vars, path_modified

    try:
        values: List[Tuple[str, Any, int]] = []
        idx = 0
        while True:
            try:
                name, val, vtype = winreg.EnumValue(key, idx)
                values.append((name, val, vtype))
                idx += 1
            except OSError:
                break

        for name, val, vtype in values:
            upper_name = name.upper()
            if any(upper_name.startswith(p) for p in prefixes):
                try:
                    winreg.DeleteValue(key, name)
                    removed_vars.append(name)
                except OSError:
                    pass
                continue

            if upper_name == "PATH" and remove_norms and isinstance(val, str):
                parts = [seg for seg in val.split(";") if seg.strip()]
                kept: List[str] = []
                for seg in parts:
                    try:
                        norm_seg = os.path.normcase(os.path.normpath(seg.strip()))
                    except OSError:
                        norm_seg = seg.strip().lower()
                    if norm_seg in remove_norms:
                        path_modified = True
                    else:
                        kept.append(seg)
                if path_modified:
                    new_path = ";".join(kept)
                    if new_path:
                        winreg.SetValueEx(key, name, 0, vtype, new_path)
                    else:
                        winreg.DeleteValue(key, name)
    finally:
        winreg.CloseKey(key)

    return removed_vars, path_modified


def _win_add_path_dir(bin_dir: Path, env_subkey: str = "Environment") -> bool:
    if platform.system().lower() != "windows":
        return False
    import winreg

    resolved_str = str(bin_dir.resolve())
    norm_target = _norm_path_str(bin_dir)
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            env_subkey,
            0,
            winreg.KEY_READ | winreg.KEY_SET_VALUE,
        ) as key:
            try:
                cur_val, cur_type = winreg.QueryValueEx(key, "Path")
            except OSError:
                cur_val, cur_type = "", winreg.REG_EXPAND_SZ
            parts = [s for s in str(cur_val).split(";") if s.strip()]
            if any(os.path.normcase(os.path.normpath(s.strip())) == norm_target for s in parts):
                return False
            parts.append(resolved_str)
            reg_type = (
                cur_type
                if cur_type in (winreg.REG_SZ, winreg.REG_EXPAND_SZ)
                else winreg.REG_EXPAND_SZ
            )
            winreg.SetValueEx(key, "Path", 0, reg_type, ";".join(parts))
            try:
                import ctypes

                HWND_BROADCAST = 0xFFFF
                WM_SETTINGCHANGE = 0x001A
                SMTO_ABORTIFHUNG = 0x0002
                ctypes.windll.user32.SendMessageTimeoutW(
                    HWND_BROADCAST,
                    WM_SETTINGCHANGE,
                    0,
                    "Environment",
                    SMTO_ABORTIFHUNG,
                    1000,
                    ctypes.byref(ctypes.c_ulong()),
                )
            except Exception:
                pass
            return True
    except OSError:
        return False


def _detect_workspace_sources(
    explicit_source: Optional[Path] = None,
) -> Tuple[Optional[Path], List[Path]]:
    """Locate local AuraSprout source directory and sibling AuraCore dependencies if present."""
    src_root = Path(explicit_source).resolve() if explicit_source else None
    if src_root is None:
        # Try parent of `src/aurasprout/installer/self_install.py`
        candidate = Path(__file__).resolve().parents[3]
        if (candidate / "pyproject.toml").exists() and (candidate / "src" / "aurasprout").is_dir():
            src_root = candidate

    sibling_deps: List[Path] = []
    if src_root is not None:
        parent_ws = src_root.parent
        for dep_name in ("auraseed",):
            dep_dir = parent_ws / dep_name
            if dep_dir.is_dir() and (dep_dir / "pyproject.toml").exists():
                sibling_deps.append(dep_dir)
    return src_root, sibling_deps


def _stage_icon_asset(candidates: Sequence[Optional[Path]], dest: Path) -> Optional[Path]:
    """Locate the first existing icon file from candidates and stage it at `dest`."""
    for cand in candidates:
        if cand is not None and cand.exists() and cand.is_file():
            dest.parent.mkdir(parents=True, exist_ok=True)
            if cand.resolve() != dest.resolve():
                shutil.copy2(cand, dest)
            return dest.resolve()
    return None


def _python_has_tkinter(python_exe: str) -> bool:
    """Return True if *python_exe* can import ``tkinter``."""
    try:
        res = subprocess.run(
            [python_exe, "-c", "import tkinter"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            shell=False,
            timeout=10,
            creationflags=windowless_creationflags(),
        )
        return res.returncode == 0
    except Exception:
        return False


def _find_tk_capable_python() -> Optional[str]:
    """Search for an installed Python interpreter that supports ``tkinter``.

    Uses ``auraseed``'s capability-aware discovery as the primary route when
    available (e.g. in bundled installs), falling back to ``py -0p`` and
    ``PATH`` lookup when ``auraseed`` is not yet installed.
    """
    try:
        from auraseed.mvenv.manager import MvenvManager

        best = MvenvManager()._discover_best_interpreter()
        if best is not None and best.executable:
            resolved = str(Path(best.executable).resolve())
            if _python_has_tkinter(resolved):
                return resolved
    except Exception:
        pass

    candidates: list[str] = []
    if os.name == "nt":
        py_launcher = shutil.which("py")
        if py_launcher:
            try:
                res = subprocess.run(
                    [py_launcher, "-0p"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    shell=False,
                    timeout=10,
                    creationflags=windowless_creationflags(),
                )
                if res.returncode == 0:
                    for line in res.stdout.splitlines():
                        parts = line.strip().split(None, 1)
                        if len(parts) == 2 and Path(parts[1].strip()).exists():
                            candidates.append(parts[1].strip())
            except Exception:
                pass
    for name in ("python3", "python"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    if os.name != "nt" and Path("/usr/bin/python3").exists():
        candidates.append("/usr/bin/python3")

    seen: set[str] = set()
    for cand in candidates:
        resolved = str(Path(cand).resolve())
        if resolved in seen:
            continue
        seen.add(resolved)
        if _python_has_tkinter(resolved):
            return resolved
    return None


def install_standalone(
    *,
    dest_dir: Optional[Path] = None,
    user_root: Optional[Path] = None,
    cell_root: Optional[Path] = None,
    base_python: Optional[str] = None,
    source_dir: Optional[Path] = None,
    dep_sources: Optional[Sequence[Path]] = None,
    wheelhouse_dir: Optional[Path] = None,
    editable: bool = False,
    in_place: bool = False,
    register_os: bool = True,
    add_to_path: bool = False,
    create_shortcut: bool = False,
    desktop_dir: Optional[Path] = None,
    create_start_menu: bool = True,
    start_menu_dir: Optional[Path] = None,
    start_menu_subfolder: Optional[str] = None,
    offline: bool = False,
    registry_root_key: str = r"Software\AuraCore\AuraSprout",
    uninstall_reg_key: str = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AuraSprout",
    env_reg_subkey: str = "Environment",
) -> Dict[str, Any]:
    """Perform a cleanroom standalone installation of AuraSprout into an isolated venv."""
    is_win = platform.system().lower() == "windows"
    resolved_user_root = Path(user_root).resolve() if user_root else default_user_data_root()
    resolved_cell_root = Path(cell_root).resolve() if cell_root else resolved_user_root
    target_dir = (
        Path(dest_dir).resolve() if dest_dir else (resolved_user_root / "standalone").resolve()
    )

    running_inside_target = _norm_path_str(Path(sys.prefix)) == _norm_path_str(target_dir)
    reuse_existing_venv = bool(editable or in_place or running_inside_target)
    if target_dir.exists() and any(target_dir.iterdir()):
        # Recreate stale venv cleanly unless caller requested editable/in-place reuse or files are locked by a running process
        if not reuse_existing_venv and (target_dir / "pyvenv.cfg").exists():
            stale_dir = target_dir.with_name(f".{target_dir.name}.stale_{os.getpid()}")
            if stale_dir.exists():
                shutil.rmtree(stale_dir, ignore_errors=True)
            try:
                os.rename(target_dir, stale_dir)
            except OSError:
                # Active process holds a lock (e.g., running Desktop Hub / Web UI); upgrade in-place instead of corrupting
                reuse_existing_venv = True
            else:
                shutil.rmtree(stale_dir, ignore_errors=True)
                target_dir.mkdir(parents=True, exist_ok=True)
    else:
        target_dir.mkdir(parents=True, exist_ok=True)

    py_base = str(Path(base_python).resolve()) if base_python else sys.executable
    if not base_python and not _python_has_tkinter(py_base):
        tk_py = _find_tk_capable_python()
        if tk_py:
            py_base = tk_py
    if not (target_dir / "pyvenv.cfg").exists():
        if Path(py_base).resolve() == Path(sys.executable).resolve():
            venv.EnvBuilder(with_pip=True, system_site_packages=False).create(target_dir)
        else:
            subprocess.run(
                [py_base, "-m", "venv", str(target_dir)],
                check=True,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                shell=False,
                timeout=120,
                creationflags=windowless_creationflags(),
            )

    venv_py = (target_dir / "Scripts" / "python.exe") if is_win else (target_dir / "bin" / "python")
    if not venv_py.exists() and not is_win:
        venv_py = target_dir / "bin" / "python3"
    if not venv_py.exists():
        raise FileNotFoundError(f"Standalone venv Python executable not found in {target_dir}")

    resolved_src, auto_deps = _detect_workspace_sources(source_dir)
    install_deps = (
        [Path(d).resolve() for d in dep_sources] if dep_sources is not None else auto_deps
    )
    venv_env = _clean_venv_env()

    if wheelhouse_dir is not None:
        wh = Path(wheelhouse_dir).resolve()
        try:
            has_backend = (
                subprocess.run(
                    [
                        str(venv_py),
                        "-c",
                        "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('setuptools') is not None and (importlib.util.find_spec('wheel') is not None or importlib.util.find_spec('setuptools.command.bdist_wheel') is not None) else 1)",
                    ],
                    env=venv_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    shell=False,
                    timeout=60,
                    creationflags=windowless_creationflags(),
                ).returncode
                == 0
            )
        except (subprocess.TimeoutExpired, OSError):
            has_backend = False
        if not has_backend and resolved_src and resolved_src.exists():
            backend_pkgs = []
            if any(wh.glob("setuptools*")):
                backend_pkgs.append("setuptools")
            if any(wh.glob("wheel*")):
                backend_pkgs.append("wheel")
            if backend_pkgs:
                pre_res = subprocess.run(
                    [
                        str(venv_py),
                        "-m",
                        "pip",
                        "install",
                        "--no-index",
                        "--find-links",
                        str(wh),
                        *backend_pkgs,
                    ],
                    env=venv_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    shell=False,
                    timeout=180,
                    creationflags=windowless_creationflags(),
                )
                if pre_res.returncode == 0:
                    has_backend = True
        cmd = [
            str(venv_py),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--find-links",
            str(wh),
        ]
        if has_backend:
            cmd.append("--no-build-isolation")
        if resolved_src and resolved_src.exists():
            cmd.extend([str(d) for d in install_deps])
            if editable:
                cmd.append("-e")
            cmd.append(str(resolved_src))
        else:
            cmd.append("aurasprout")
        res = subprocess.run(
            cmd,
            env=venv_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
            timeout=300,
            creationflags=windowless_creationflags(),
        )
        if res.returncode != 0:
            raise RuntimeError(f"Offline standalone pip install failed: {res.stderr or res.stdout}")
    else:
        for dep in install_deps:
            dep_cmd = [str(venv_py), "-m", "pip", "install"]
            if reuse_existing_venv:
                dep_cmd.append("--upgrade")
            if editable:
                dep_cmd.extend(["-e", str(dep)])
            else:
                dep_cmd.append(str(dep))
            res = subprocess.run(
                dep_cmd,
                env=venv_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                shell=False,
                timeout=300,
                creationflags=windowless_creationflags(),
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"Failed installing dependency {dep}: {res.stderr or res.stdout}"
                )

        if reuse_existing_venv:
            try:
                from aurasprout.ui.tray import stop_running_tray

                stop_running_tray(SproutPaths(user_root=resolved_user_root))
            except Exception:
                pass
            subprocess.run(
                [str(venv_py), "-m", "pip", "uninstall", "-y", "aurasprout"],
                env=venv_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                shell=False,
                timeout=60,
                creationflags=windowless_creationflags(),
            )
            app_cmd = [str(venv_py), "-m", "pip", "install", "--upgrade"]
        else:
            app_cmd = [str(venv_py), "-m", "pip", "install"]
        if reuse_existing_venv:
            if not install_deps:
                has_seed = (
                    subprocess.run(
                        [
                            str(venv_py),
                            "-c",
                            "import auraseed, pydantic, httpx, setuptools, wheel, webview, pystray, PIL",
                        ],
                        env=venv_env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        shell=False,
                        timeout=15,
                        creationflags=windowless_creationflags(),
                    ).returncode
                    == 0
                )
                if has_seed:
                    app_cmd.extend(["--no-deps", "--no-build-isolation"])
        if resolved_src and resolved_src.exists():
            if editable:
                app_cmd.extend(["-e", str(resolved_src)])
            else:
                app_cmd.append(str(resolved_src))
        else:
            app_cmd.append("aurasprout")
        res = subprocess.run(
            app_cmd,
            env=venv_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            shell=False,
            timeout=300,
            creationflags=windowless_creationflags(),
        )
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed installing aurasprout standalone: {res.stderr or res.stdout}"
            )

    bin_dir = target_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    resolved_user_root.mkdir(parents=True, exist_ok=True)

    if offline:
        resolved_paths_offline = SproutPaths(
            cell_root=resolved_cell_root,
            user_root=resolved_user_root,
        )
        if not resolved_paths_offline.sources_file.exists():
            from aurasprout.catalog.sources import CatalogSourcesRegistry

            CatalogSourcesRegistry(
                paths=resolved_paths_offline,
                default_source_url=str(resolved_paths_offline.catalog_dir),
            )

    launchers: Dict[str, str] = {}
    if is_win:
        bat_path = bin_dir / "aurasprout.bat"
        bat_path.write_text(
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "AURASPROUT_HOME={resolved_user_root}"\r\n'
            f'set "AURASPROUT_CELL_ROOT={resolved_cell_root}"\r\n'
            f'"{venv_py}" -m aurasprout %*\r\n',
            encoding="utf-8",
        )
        launchers["bat"] = str(bat_path)

        ps1_path = bin_dir / "aurasprout.ps1"
        ps1_path.write_text(
            f'$env:AURASPROUT_HOME = "{resolved_user_root}"\n'
            f'$env:AURASPROUT_CELL_ROOT = "{resolved_cell_root}"\n'
            f'& "{venv_py}" -m aurasprout @args\n',
            encoding="utf-8",
        )
        launchers["ps1"] = str(ps1_path)

        seed_bat_path = bin_dir / "auraseed.bat"
        seed_bat_path.write_text(
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "AURASPROUT_HOME={resolved_user_root}"\r\n'
            f'set "AURASPROUT_CELL_ROOT={resolved_cell_root}"\r\n'
            f'"{venv_py}" -m auraseed %*\r\n',
            encoding="utf-8",
        )
        launchers["auraseed_bat"] = str(seed_bat_path)

        seed_ps1_path = bin_dir / "auraseed.ps1"
        seed_ps1_path.write_text(
            f'$env:AURASPROUT_HOME = "{resolved_user_root}"\n'
            f'$env:AURASPROUT_CELL_ROOT = "{resolved_cell_root}"\n'
            f'& "{venv_py}" -m auraseed @args\n',
            encoding="utf-8",
        )
        launchers["auraseed_ps1"] = str(seed_ps1_path)

        uninstall_bat_content = (
            "@echo off\r\n"
            "setlocal\r\n"
            f'set "AURASPROUT_HOME={resolved_user_root}"\r\n'
            f'set "AURASPROUT_CELL_ROOT={resolved_cell_root}"\r\n'
            f'set "AURASPROUT_STANDALONE_DIR={target_dir}"\r\n'
            'if /I "%~1"=="--yes" goto :RunUninstall\r\n'
            'if /I "%~1"=="-y" goto :RunUninstall\r\n'
            'echo This will uninstall AuraSprout and clean up its user-space installation.\r\n'
            'set /p "CONFIRM=Continue? [y/N]: "\r\n'
            'if /I not "%CONFIRM%"=="y" if /I not "%CONFIRM%"=="yes" (\r\n'
            "    echo Cancelled.\r\n"
            "    exit /b 0\r\n"
            ")\r\n"
            ":RunUninstall\r\n"
            'set "PS_ARGS=-Yes"\r\n'
            'echo %* | findstr /I "keep-apps" >nul && set "PS_ARGS=%PS_ARGS% -KeepApps"\r\n'
            'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0uninstall-aurasprout.ps1" %PS_ARGS%\r\n'
        )
        uninstall_ps1_content = (
            "param([switch]$Yes, [switch]$KeepApps)\n"
            "$ErrorActionPreference = 'Stop'\n"
            f'$env:AURASPROUT_HOME = "{resolved_user_root}"\n'
            f'$env:AURASPROUT_CELL_ROOT = "{resolved_cell_root}"\n'
            f'$env:AURASPROUT_STANDALONE_DIR = "{target_dir}"\n'
            "if (-not $Yes) {\n"
            "    $resp = Read-Host 'Uninstall AuraSprout and clean up user-space state? [y/N]'\n"
            "    if ($resp -notmatch '^(y|yes)$') { Write-Host 'Cancelled.'; exit 0 }\n"
            "}\n"
            "$uargs = @('-m', 'aurasprout', 'self-uninstall', '--yes')\n"
            "if ($KeepApps) { $uargs += '--keep-apps' }\n"
            f'$candidates = @("{venv_py}")\n'
            "$cmdPy = Get-Command 'python.exe' -ErrorAction SilentlyContinue\n"
            "if ($cmdPy -and $cmdPy.Source) { $candidates += $cmdPy.Source }\n"
            "$candidates += @(Get-ChildItem (Join-Path $HOME '.auraseed') -Recurse -Filter 'python.exe' -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName)\n"
            f'$sitePkg = "{target_dir}\\Lib\\site-packages"\n'
            "$ran = $false\n"
            "foreach ($py in ($candidates | Select-Object -Unique)) {\n"
            "    if (-not $py -or -not (Test-Path $py)) { continue }\n"
            "    try {\n"
            "        $prevPp = $env:PYTHONPATH\n"
            "        if (Test-Path $sitePkg) { $env:PYTHONPATH = if ($prevPp) { \"$sitePkg;$prevPp\" } else { $sitePkg } }\n"
            "        $prevPref = $ErrorActionPreference\n"
            "        $ErrorActionPreference = 'Continue'\n"
            "        try {\n"
            "            $null = & $py -c 'import aurasprout' 2>&1\n"
            "            $probeExit = $LASTEXITCODE\n"
            "        } finally {\n"
            "            $ErrorActionPreference = $prevPref\n"
            "        }\n"
            "        if ($probeExit -eq 0) {\n"
            "            & $py @uargs\n"
            "            $ran = $true\n"
            "            break\n"
            "        }\n"
            "    } catch {} finally {\n"
            "        $env:PYTHONPATH = $prevPp\n"
            "    }\n"
            "}\n"
            "if (-not $ran) {\n"
            "    Write-Warning 'Standalone Python unavailable; running fallback PowerShell cleanup.'\n"
            "    Remove-Item 'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\AuraSprout' -Recurse -Force -ErrorAction SilentlyContinue\n"
            f'    Remove-Item "{target_dir}" -Recurse -Force -ErrorAction SilentlyContinue\n'
            "    if (-not $KeepApps) {\n"
            f'        Remove-Item "{resolved_user_root}\\apps" -Recurse -Force -ErrorAction SilentlyContinue\n'
            f'        Remove-Item "{resolved_user_root}\\installed_apps.json" -Force -ErrorAction SilentlyContinue\n'
            "    }\n"
            "}\n"
        )
        for udir in (target_dir, bin_dir):
            (udir / "uninstall-aurasprout.bat").write_text(uninstall_bat_content, encoding="utf-8")
            (udir / "uninstall-aurasprout.ps1").write_text(uninstall_ps1_content, encoding="utf-8")
        launchers["uninstall_bat"] = str(target_dir / "uninstall-aurasprout.bat")
        launchers["uninstall_ps1"] = str(target_dir / "uninstall-aurasprout.ps1")
    else:
        sh_path = bin_dir / "aurasprout"
        sh_path.write_text(
            "#!/bin/sh\n"
            f'export AURASPROUT_HOME="{resolved_user_root}"\n'
            f'export AURASPROUT_CELL_ROOT="{resolved_cell_root}"\n'
            f'exec "{venv_py}" -m aurasprout "$@"\n',
            encoding="utf-8",
        )
        os.chmod(sh_path, 0o755)
        launchers["sh"] = str(sh_path)

        uninstall_sh_content = (
            "#!/bin/sh\n"
            f'export AURASPROUT_HOME="{resolved_user_root}"\n'
            f'export AURASPROUT_CELL_ROOT="{resolved_cell_root}"\n'
            f'export AURASPROUT_STANDALONE_DIR="{target_dir}"\n'
            f'exec "{venv_py}" -m aurasprout self-uninstall --yes "$@"\n'
        )
        for udir in (target_dir, bin_dir):
            ush = udir / "uninstall-aurasprout.sh"
            ush.write_text(uninstall_sh_content, encoding="utf-8")
            os.chmod(ush, 0o755)
        launchers["uninstall_sh"] = str(target_dir / "uninstall-aurasprout.sh")

    primary_launcher = launchers.get("bat") or launchers.get("ps1") or launchers.get("sh")
    pythonw_exe = resolve_windowless_python(venv_py) if is_win else None
    sprout_pyw: Optional[Path] = None
    seed_pyw: Optional[Path] = None
    if is_win:
        env_defaults = {
            "AURASPROUT_HOME": str(resolved_user_root),
            "AURASPROUT_STANDALONE_DIR": str(target_dir),
        }
        preflight_candidates: List[Optional[Path]] = [
            (resolved_src / "src" / "aurasprout" / "launcher_preflight.py")
            if (editable and resolved_src)
            else None,
            target_dir / "Lib" / "site-packages" / "aurasprout" / "launcher_preflight.py",
            (resolved_src / "src" / "aurasprout" / "launcher_preflight.py") if resolved_src else None,
            Path(__file__).resolve().parents[1] / "launcher_preflight.py",
        ]
        sprout_preflight = next(
            (p.resolve() for p in preflight_candidates if p is not None and p.is_file()),
            Path(__file__).resolve().parents[1] / "launcher_preflight.py",
        )
        sprout_pyw = write_windowless_pyw_launcher(
            pyw_path=bin_dir / "launch-aurasprout-desktop.pyw",
            python_exe=venv_py,
            entry_command="-m aurasprout desktop",
            mvenv_root=target_dir,
            log_path=default_desktop_log_path(),
            extra_env=env_defaults,
            preflight_path=sprout_preflight,
            dist_name="aurasprout",
        )
        seed_pyw = write_windowless_pyw_launcher(
            pyw_path=bin_dir / "launch-auraseed-gui.pyw",
            python_exe=venv_py,
            entry_command="-m auraseed gui",
            mvenv_root=target_dir,
            log_path=resolved_user_root / "auraseed-gui.log",
            extra_env=env_defaults,
            preflight_path=sprout_preflight,
        )
        launchers["pyw"] = str(sprout_pyw)

    import sysconfig

    purelib_rel = Path(sysconfig.get_path("purelib"))
    assets_dir = target_dir / "assets"
    sprout_ico_candidates: List[Optional[Path]] = [
        target_dir / "Lib" / "site-packages" / "aurasprout" / "ui" / "static" / "aurasprout.ico",
        purelib_rel / "aurasprout" / "ui" / "static" / "aurasprout.ico",
        Path(__file__).resolve().parents[1] / "ui" / "static" / "aurasprout.ico",
        (resolved_src / "assets" / "aurasprout.ico") if resolved_src else None,
    ]
    sprout_icon = _stage_icon_asset(sprout_ico_candidates, assets_dir / "aurasprout.ico")

    shortcut_path: Optional[Path] = None
    if create_shortcut and primary_launcher:
        shortcut_path = create_user_desktop_shortcut(
            app_id="aurasprout",
            display_name="AuraSprout",
            launcher_path=sprout_pyw if (pythonw_exe and sprout_pyw) else Path(primary_launcher),
            desktop_dir=desktop_dir,
            pythonw_path=pythonw_exe,
            icon_path=sprout_icon,
        )

    try:
        import auraseed as _auraseed_pkg
    except ImportError:
        _auraseed_pkg = None  # type: ignore[assignment]

    seed_ico_candidates: List[Optional[Path]] = [
        target_dir / "Lib" / "site-packages" / "auraseed" / "assets" / "auraseed.ico",
        purelib_rel / "auraseed" / "assets" / "auraseed.ico",
        (
            Path(_auraseed_pkg.__file__).resolve().parent / "assets" / "auraseed.ico"
            if _auraseed_pkg is not None and hasattr(_auraseed_pkg, "__file__")
            else None
        ),
    ]
    for dep in install_deps:
        if dep.name.lower() == "auraseed":
            seed_ico_candidates.extend(
                [
                    dep / "auraseed" / "assets" / "auraseed.ico",
                    dep / "assets" / "auraseed.ico",
                ]
            )
    seed_icon = _stage_icon_asset(seed_ico_candidates, assets_dir / "auraseed.ico")

    start_menu_shortcuts: List[str] = []
    shortcuts_disabled = (
        start_menu_dir is None
        and os.environ.get("AURASEED_DISABLE_SHORTCUTS", "").strip().lower() in ("1", "true", "yes")
    )
    if create_start_menu and (register_os or start_menu_dir is not None) and not shortcuts_disabled and primary_launcher:
        from auraseed.lifecycle import register_start_menu_launcher

        resolved_sm_subfolder = resolve_start_menu_subfolder(start_menu_subfolder)
        sprout_target = pythonw_exe if (pythonw_exe and sprout_pyw) else Path(primary_launcher)
        sprout_args = f'"{sprout_pyw}"' if (pythonw_exe and sprout_pyw) else "desktop"
        sprout_sm = register_start_menu_launcher(
            app_name="aurasprout",
            target_path=sprout_target,
            display_name="AuraSprout",
            arguments=sprout_args,
            working_dir=resolved_user_root,
            description="AuraSprout Application Catalog & Desktop Hub",
            icon_path=sprout_icon,
            subfolder=resolved_sm_subfolder,
            start_menu_dir=start_menu_dir,
            refresh_cache=False,
        )
        if sprout_sm.get("shortcut_path"):
            start_menu_shortcuts.append(str(sprout_sm["shortcut_path"]))

        if is_win and launchers.get("uninstall_bat"):
            uninstall_sm = register_start_menu_launcher(
                app_name="uninstall-aurasprout",
                target_path=Path(launchers["uninstall_bat"]),
                display_name="Uninstall AuraSprout",
                arguments="",
                working_dir=target_dir,
                description="Uninstall AuraSprout Application Catalog & Desktop Hub",
                icon_path=sprout_icon,
                subfolder=resolved_sm_subfolder,
                start_menu_dir=start_menu_dir,
                refresh_cache=False,
            )
            if uninstall_sm.get("shortcut_path"):
                start_menu_shortcuts.append(str(uninstall_sm["shortcut_path"]))

        seed_target = pythonw_exe if (pythonw_exe and seed_pyw) else venv_py
        seed_args = f'"{seed_pyw}"' if (pythonw_exe and seed_pyw) else "-m auraseed gui"
        seed_sm = register_start_menu_launcher(
            app_name="auraseed",
            target_path=seed_target,
            display_name="AuraSeed",
            arguments=seed_args,
            working_dir=resolved_user_root,
            description="AuraSeed MVenv Manager & Runtime Discovery",
            icon_path=seed_icon,
            subfolder="AuraSeed",
            start_menu_dir=start_menu_dir,
            refresh_cache=True,
        )
        if seed_sm.get("shortcut_path"):
            start_menu_shortcuts.append(str(seed_sm["shortcut_path"]))

    registered_keys: List[str] = []
    registered_env_vars: List[str] = []
    path_updated = False
    if register_os:
        if is_win:
            import winreg
            from aurasprout import __version__ as _aurasprout_version

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, registry_root_key) as rk:
                winreg.SetValueEx(rk, "InstallPath", 0, winreg.REG_SZ, str(target_dir))
                winreg.SetValueEx(rk, "UserRoot", 0, winreg.REG_SZ, str(resolved_user_root))
                winreg.SetValueEx(rk, "PythonExecutable", 0, winreg.REG_SZ, str(venv_py))
                winreg.SetValueEx(rk, "BinDir", 0, winreg.REG_SZ, str(bin_dir))
                winreg.SetValueEx(rk, "Version", 0, winreg.REG_SZ, _aurasprout_version)
            registered_keys.append(f"HKCU\\{registry_root_key}")

            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, uninstall_reg_key) as uk:
                winreg.SetValueEx(uk, "DisplayName", 0, winreg.REG_SZ, "AuraSprout (User)")
                winreg.SetValueEx(uk, "DisplayVersion", 0, winreg.REG_SZ, _aurasprout_version)
                winreg.SetValueEx(uk, "Publisher", 0, winreg.REG_SZ, "AuraCore Dynamics")
                winreg.SetValueEx(uk, "InstallLocation", 0, winreg.REG_SZ, str(target_dir))
                if sprout_icon is not None and Path(sprout_icon).is_file():
                    winreg.SetValueEx(uk, "DisplayIcon", 0, winreg.REG_SZ, str(sprout_icon))
                winreg.SetValueEx(
                    uk,
                    "UninstallString",
                    0,
                    winreg.REG_SZ,
                    f'"{venv_py}" -m aurasprout self-uninstall --yes',
                )
            registered_keys.append(f"HKCU\\{uninstall_reg_key}")

            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    env_reg_subkey,
                    0,
                    winreg.KEY_READ | winreg.KEY_SET_VALUE,
                ) as ek:
                    winreg.SetValueEx(
                        ek, "AURASPROUT_HOME", 0, winreg.REG_SZ, str(resolved_user_root)
                    )
                    winreg.SetValueEx(
                        ek, "AURASPROUT_STANDALONE_DIR", 0, winreg.REG_SZ, str(target_dir)
                    )
                    registered_env_vars.extend(["AURASPROUT_HOME", "AURASPROUT_STANDALONE_DIR"])
            except OSError:
                pass

            if add_to_path:
                path_updated = _win_add_path_dir(bin_dir, env_subkey=env_reg_subkey)
        else:
            cfg_dir = Path.home() / ".config" / "aurasprout"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "installation.json").write_text(
                json.dumps(
                    {
                        "install_dir": str(target_dir),
                        "user_root": str(resolved_user_root),
                        "python_path": str(venv_py),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            registered_keys.append(str(cfg_dir / "installation.json"))

    staged_bundle = stage_aurasprout_bundle(
        dest_dir=target_dir,
        source_dir=resolved_src if resolved_src and resolved_src.exists() else None,
    )
    registered_skill_paths = [str(p) for p in staged_bundle["skill_dirs"].values()]
    try:
        from aurasprout.installer.harness import link_skill_to_harnesses

        for skill_dir in staged_bundle["skill_dirs"].values():
            for hl in link_skill_to_harnesses(Path(skill_dir)):
                hl_str = str(hl)
                if hl_str not in registered_skill_paths:
                    registered_skill_paths.append(hl_str)
    except (ImportError, OSError):
        pass

    sprout_paths = SproutPaths(cell_root=resolved_cell_root, user_root=resolved_user_root)
    apps_registry = InstalledAppsRegistry(paths=sprout_paths)
    existing_self = apps_registry.get("aurasprout")
    app_version = _AURASPROUT_VERSION
    manifest_staged = staged_bundle.get("manifest_path")
    if isinstance(manifest_staged, Path) and manifest_staged.is_file():
        try:
            manifest_data = json.loads(manifest_staged.read_text(encoding="utf-8"))
            if isinstance(manifest_data, dict) and manifest_data.get("version"):
                app_version = str(manifest_data["version"])
        except (OSError, json.JSONDecodeError):
            pass

    is_editable_src = bool(editable and resolved_src is not None and resolved_src.exists())
    self_record = InstalledAppRecord(
        app_id="aurasprout",
        name="AuraSprout",
        version=app_version,
        install_path=str(target_dir),
        python_path=str(venv_py),
        launchers=launchers,
        registered_skills=registered_skill_paths,
        installed_at=(
            existing_self.installed_at
            if existing_self is not None
            else datetime.now(timezone.utc).isoformat()
        ),
        attached_mode="editable" if is_editable_src else "standalone",
        source_path=str(resolved_src.resolve()) if is_editable_src else None,
    )
    apps_registry.register(self_record)

    receipt_path = resolved_user_root / "standalone_install.json"
    receipt = {
        "install_dir": str(target_dir),
        "bin_dir": str(bin_dir),
        "scripts_dir": str(venv_py.parent),
        "python_path": str(venv_py),
        "user_root": str(resolved_user_root),
        "cell_root": str(resolved_cell_root),
        "base_python": str(py_base),
        "skills_dir": str((target_dir / "skills").resolve()),
        "registered_skills": registered_skill_paths,
        "installed_registry_file": str(apps_registry.registry_file),
        "launchers": launchers,
        "desktop_shortcut": str(shortcut_path) if shortcut_path else None,
        "start_menu_shortcuts": start_menu_shortcuts,
        "icons": {
            "aurasprout": str(sprout_icon) if sprout_icon else None,
            "auraseed": str(seed_icon) if seed_icon else None,
        },
        "installed_at": datetime.now(timezone.utc).isoformat(),
    }
    receipt_path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")

    # Smoke verification inside newly provisioned cleanroom interpreter
    verify = subprocess.run(
        [
            str(venv_py),
            "-c",
            "import aurasprout, auraseed, httpx, pydantic; "
            "from aurasprout.catalog.manager import SproutCatalogManager\n"
            "try:\n import auragrid\nexcept ImportError:\n pass\n"
            "print('CLEANROOM_OK')",
        ],
        env=venv_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        shell=False,
        timeout=60,
        creationflags=windowless_creationflags(),
    )
    if verify.returncode != 0 or "CLEANROOM_OK" not in verify.stdout:
        raise RuntimeError(
            f"Standalone cleanroom verification failed: {verify.stderr or verify.stdout}"
        )

    return {
        **receipt,
        "receipt_path": str(receipt_path),
        "registered_keys": registered_keys,
        "registered_env_vars": registered_env_vars,
        "path_updated": path_updated,
        "verified": True,
    }


def _version_sort_key(ver: Optional[str]) -> Tuple[Tuple[int, Any], ...]:
    parts: List[Tuple[int, Any]] = []
    for tok in str(ver or "0").replace("-", ".").split("."):
        parts.append((0, int(tok)) if tok.isdigit() else (1, tok))
    return tuple(parts)


def _current_self_install_state(paths: SproutPaths) -> Dict[str, Any]:
    receipt_file = paths.user_root / "standalone_install.json"
    receipt: Dict[str, Any] = {}
    if receipt_file.is_file():
        try:
            loaded = json.loads(receipt_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                receipt = loaded
        except (OSError, json.JSONDecodeError):
            pass

    registry = InstalledAppsRegistry(paths=paths)
    self_rec = registry.get("aurasprout")
    standalone_dir = (
        Path(receipt["install_dir"]).resolve()
        if receipt.get("install_dir")
        else (paths.user_root / "standalone").resolve()
    )
    source_path: Optional[Path] = None
    attached_mode = "standalone"
    current_version = _AURASPROUT_VERSION
    if self_rec is not None:
        attached_mode = self_rec.attached_mode or "standalone"
        if self_rec.source_path:
            source_path = Path(self_rec.source_path).resolve()
        if self_rec.version:
            current_version = self_rec.version
    if source_path is None:
        cand_repo = Path(__file__).resolve().parents[3]
        if (cand_repo / "app.manifest.json").is_file() and (cand_repo / ".git").is_dir():
            source_path = cand_repo

    current_sha = ""
    dirty = False
    if source_path is not None and (source_path / ".git").is_dir():
        from aurasprout.catalog.git_catalog import git_repo_status

        st = git_repo_status(source_path)
        current_sha = str(st.get("commitSha") or "")
        dirty = bool(st.get("dirty"))

    return {
        "hasStandaloneReceipt": bool(receipt),
        "standaloneDir": str(standalone_dir),
        "basePython": receipt.get("base_python") or sys.executable,
        "hasDesktopShortcut": bool(receipt.get("desktop_shortcut")),
        "hasStartMenuShortcut": bool(receipt.get("start_menu_shortcuts")),
        "currentVersion": current_version,
        "currentCommitSha": current_sha,
        "dirty": dirty,
        "attachedMode": attached_mode,
        "sourcePath": str(source_path) if source_path is not None else None,
    }


def check_self_update(
    *,
    paths: Optional[SproutPaths] = None,
    source: Optional[str] = None,
    channel: str = "stable",
    catalog_manager: Optional[SproutCatalogManager] = None,
    sources_registry: Optional[CatalogSourcesRegistry] = None,
) -> Dict[str, Any]:
    """Check attached catalogs (or *source*) for a newer AuraSprout version or Git commit."""
    from aurasprout.catalog.manager import SproutCatalogManager
    from aurasprout.catalog.sources import CatalogSourcesRegistry

    resolved_paths = paths or SproutPaths()
    cat_mgr = catalog_manager or SproutCatalogManager(paths=resolved_paths)
    reg = sources_registry or CatalogSourcesRegistry(paths=resolved_paths)
    state = _current_self_install_state(resolved_paths)

    candidates: List[Dict[str, Any]] = []
    if source:
        candidates.append({"url": source, "label": source, "branch": None})
    else:
        for item in reg.list_sources():
            candidates.append(item)
        local_cat = str(cat_mgr.catalog_dir)
        if not any(str(c.get("url")) == local_cat for c in candidates):
            candidates.append({"url": local_cat, "label": "Local User Catalog", "branch": None})

    best: Optional[Dict[str, Any]] = None
    errors: List[Dict[str, str]] = []
    for cand in candidates:
        src_url = str(cand["url"])
        try:
            manifest = cat_mgr.fetch_remote_manifest(
                src_url, branch=cand.get("branch"), refresh=True
            )
        except Exception as exc:
            errors.append({"source": src_url, "error": str(exc)})
            continue
        app = manifest.get_app("aurasprout")
        if app is None:
            continue
        ver_entry = app.get_version(channel=channel) or app.get_version()
        if ver_entry is None:
            continue
        cand_info = {
            "sourceUrl": src_url,
            "sourceLabel": str(cand.get("label") or src_url),
            "version": ver_entry.version,
            "channel": ver_entry.channel,
            "isGit": ver_entry.is_git,
            "gitUrl": ver_entry.git_url,
            "gitRef": ver_entry.git_ref,
            "gitCommitSha": ver_entry.git_commit_sha,
            "changelog": ver_entry.changelog,
        }
        if best is None or _version_sort_key(cand_info["version"]) > _version_sort_key(
            best["version"]
        ):
            best = cand_info

    if best is None:
        return {
            **state,
            "updateAvailable": False,
            "reason": "not_found",
            "errors": errors,
        }

    cur_key = _version_sort_key(state["currentVersion"])
    lat_key = _version_sort_key(best["version"])
    update_available = False
    reason = "up_to_date"
    if lat_key > cur_key:
        update_available = True
        reason = "newer_version"
    elif (
        lat_key == cur_key
        and best["isGit"]
        and best.get("gitCommitSha")
        and state.get("currentCommitSha")
        and best["gitCommitSha"] != state["currentCommitSha"]
    ):
        update_available = True
        reason = "newer_commit"

    return {
        **state,
        "updateAvailable": update_available,
        "reason": reason,
        "latestVersion": best["version"],
        "channel": best["channel"],
        "sourceUrl": best["sourceUrl"],
        "sourceLabel": best["sourceLabel"],
        "isGit": best["isGit"],
        "gitUrl": best["gitUrl"],
        "gitRef": best["gitRef"],
        "gitCommitSha": best["gitCommitSha"],
        "changelog": best["changelog"],
        "errors": errors,
    }


def self_update_from_catalog(
    *,
    source: Optional[str] = None,
    version: Optional[str] = None,
    channel: str = "stable",
    editable: Optional[bool] = None,
    paths: Optional[SproutPaths] = None,
    register_os: bool = True,
    create_start_menu: Optional[bool] = None,
    create_shortcut: Optional[bool] = None,
    progress_cb: Optional[Any] = None,
) -> Dict[str, Any]:
    """Update the standalone AuraSprout installation from an `.apkg` or Git-hosted catalog entry."""
    import tempfile

    from aurasprout.catalog.crypto import extract_archive_safely
    from aurasprout.catalog.git_catalog import (
        clone_or_update_git_app,
        git_repo_status,
        parse_git_source,
    )
    from aurasprout.catalog.manager import SproutCatalogManager

    def _emit(ev_type: str, **fields: Any) -> None:
        if callable(progress_cb):
            try:
                progress_cb({"type": ev_type, **fields})
            except Exception:
                pass

    _emit(
        "plan",
        steps=[
            {"id": "resolve", "label": "Resolve AuraSprout catalog entry"},
            {"id": "fetch", "label": "Fetch AuraSprout update"},
            {"id": "install", "label": "Upgrade standalone environment"},
            {"id": "finalize", "label": "Update launchers & registration"},
        ],
    )
    _emit("step", stepId="resolve", status="in_progress", detail="Checking catalogs for aurasprout")

    resolved_paths = paths or SproutPaths()
    cat_mgr = SproutCatalogManager(paths=resolved_paths)
    state = _current_self_install_state(resolved_paths)

    target_source = source
    if not target_source:
        chk = check_self_update(paths=resolved_paths, channel=channel, catalog_manager=cat_mgr)
        if not chk.get("sourceUrl"):
            raise KeyError("Application 'aurasprout' was not found in any attached catalog")
        target_source = str(chk["sourceUrl"])

    _, _, ver_entry = cat_mgr.resolve_catalog_entry(
        source=target_source,
        app_id="aurasprout",
        version=version,
        channel=channel,
    )
    _emit("step", stepId="resolve", status="completed", detail=f"aurasprout v{ver_entry.version} ({ver_entry.channel})")

    standalone_dir = Path(state["standaloneDir"]).resolve()
    base_py = str(state["basePython"] or sys.executable)
    if not Path(base_py).exists():
        base_py = sys.executable

    use_start_menu = (
        bool(state["hasStartMenuShortcut"])
        if create_start_menu is None
        else bool(create_start_menu)
    )
    use_desktop_sc = (
        bool(state["hasDesktopShortcut"])
        if create_shortcut is None
        else bool(create_shortcut)
    )

    if ver_entry.is_git:
        if not ver_entry.git_url:
            raise ValueError("Git catalog entry for 'aurasprout' is missing gitUrl")
        use_editable = True if editable is None else bool(editable)
        existing_src_str = state.get("sourcePath")
        existing_src = Path(existing_src_str).resolve() if existing_src_str else None

        target_repo_url, _ = parse_git_source(ver_entry.git_url, branch=ver_entry.git_ref)
        reuse_existing_git = False
        if use_editable and existing_src is not None and (existing_src / ".git").is_dir():
            cur_st = git_repo_status(existing_src)
            cur_remote = str(cur_st.get("remoteUrl") or "").strip()
            if cur_remote:
                try:
                    cur_norm, _ = parse_git_source(cur_remote)
                    reuse_existing_git = cur_norm == target_repo_url
                except ValueError:
                    reuse_existing_git = False

        clone_dir = (
            existing_src
            if reuse_existing_git and existing_src is not None
            else (resolved_paths.user_root / "aurasprout_source").resolve()
        )
        _emit("step", stepId="fetch", status="in_progress", detail=f"Syncing {ver_entry.git_url}")
        sync_res = clone_or_update_git_app(
            ver_entry.git_url,
            clone_dir,
            ref=ver_entry.git_ref,
        )
        _emit("step", stepId="fetch", status="completed", detail=f"Synced {sync_res.commit_sha[:12]}" if sync_res.commit_sha else "Repository synced")
        app_workspace = (
            validate_within_root(sync_res.repo_dir, ver_entry.git_subdir)
            if ver_entry.git_subdir
            else sync_res.repo_dir
        )
        _emit("step", stepId="install", status="in_progress", detail=f"Upgrading {standalone_dir}")
        report = install_standalone(
            dest_dir=standalone_dir,
            user_root=resolved_paths.user_root,
            cell_root=resolved_paths.cell_root,
            base_python=base_py,
            source_dir=app_workspace,
            dep_sources=(),
            editable=use_editable,
            in_place=True,
            register_os=register_os,
            create_shortcut=use_desktop_sc,
            create_start_menu=use_start_menu,
        )
        _emit("step", stepId="install", status="completed", detail=f"Upgraded to v{ver_entry.version}")
        _emit("step", stepId="finalize", status="completed", detail="Standalone registration updated")
        return {
            **report,
            "updated": True,
            "sourceUrl": target_source,
            "previousVersion": state["currentVersion"],
            "newVersion": ver_entry.version,
            "isGit": True,
            "editable": use_editable,
            "gitUrl": ver_entry.git_url,
            "gitRef": sync_res.branch,
            "commitSha": sync_res.commit_sha,
            "sourceDir": str(app_workspace),
            "restartRecommended": _norm_path_str(Path(sys.prefix)) == _norm_path_str(standalone_dir),
        }

    dl_dir = Path(tempfile.mkdtemp(prefix="aurasprout_selfupd_"))
    try:
        _emit("step", stepId="fetch", status="in_progress", detail=f"Downloading aurasprout v{ver_entry.version}")
        apkg_path, dl_ver = cat_mgr.download_verified_package(
            source=target_source,
            app_id="aurasprout",
            version=version,
            channel=channel,
            dest_dir=dl_dir,
        )
        _emit("step", stepId="fetch", status="completed", detail=f"Verified {apkg_path.name}")
        extract_dir = dl_dir / "extracted"
        extract_archive_safely(apkg_path, extract_dir)
        staged_src = (
            extract_dir / "src"
            if (
                (extract_dir / "src").is_dir()
                and (
                    (extract_dir / "src" / "pyproject.toml").is_file()
                    or (extract_dir / "src" / "setup.py").is_file()
                )
            )
            else extract_dir
        )
        wheels_cand = extract_dir / "wheels"
        if not wheels_cand.is_dir():
            wheels_cand = staged_src / "wheels"
        staged_wheels = wheels_cand if wheels_cand.is_dir() else None
        _emit("step", stepId="install", status="in_progress", detail=f"Upgrading {standalone_dir}")
        report = install_standalone(
            dest_dir=standalone_dir,
            user_root=resolved_paths.user_root,
            cell_root=resolved_paths.cell_root,
            base_python=base_py,
            source_dir=staged_src,
            dep_sources=(),
            wheelhouse_dir=staged_wheels,
            editable=False,
            in_place=True,
            register_os=register_os,
            create_shortcut=use_desktop_sc,
            create_start_menu=use_start_menu,
        )
        _emit("step", stepId="install", status="completed", detail=f"Upgraded to v{dl_ver.version}")
        _emit("step", stepId="finalize", status="completed", detail="Standalone registration updated")
        return {
            **report,
            "updated": True,
            "sourceUrl": target_source,
            "previousVersion": state["currentVersion"],
            "newVersion": dl_ver.version,
            "isGit": False,
            "editable": False,
            "bundleSha256": dl_ver.bundle_sha256,
            "restartRecommended": _norm_path_str(Path(sys.prefix)) == _norm_path_str(standalone_dir),
        }
    finally:
        shutil.rmtree(dl_dir, ignore_errors=True)


def uninstall_self(
    *,
    remove_apps: bool = True,
    remove_mvenvs: bool = True,
    remove_package: bool = False,
    user_root: Optional[Path] = None,
    cell_root: Optional[Path] = None,
    dest_dir: Optional[Path] = None,
    desktop_dir: Optional[Path] = None,
    start_menu_dir: Optional[Path] = None,
    config_dir: Optional[Path] = None,
    posix_bin_dir: Optional[Path] = None,
    clean_os_registry: bool = True,
    registry_root_key: str = r"Software\AuraCore\AuraSprout",
    uninstall_reg_key: str = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\AuraSprout",
    env_reg_subkey: str = "Environment",
    python_executable: Optional[str] = None,
) -> Dict[str, Any]:
    """Full user/OS cleanup of AuraSprout (apps, mvenvs, registry, HKCU env, PATH, standalone venv, data)."""
    is_win = platform.system().lower() == "windows"
    resolved_user_root = Path(user_root).resolve() if user_root else default_user_data_root()
    resolved_cell_root = Path(cell_root).resolve() if cell_root else resolved_user_root
    paths = SproutPaths(cell_root=resolved_cell_root, user_root=resolved_user_root)

    removed_apps: List[str] = []
    removed_paths: List[str] = []
    cleaned_registry: List[str] = []
    cleaned_env_vars: List[str] = []
    path_cleaned = False
    path_dirs_to_strip: List[Path] = []
    install_dirs: List[Path] = []
    base_py_for_deferred: Optional[str] = None

    if dest_dir is not None:
        d = Path(dest_dir).resolve()
        install_dirs.append(d)
        path_dirs_to_strip.extend([d / "bin", d / "Scripts"])

    receipt_file = resolved_user_root / "standalone_install.json"
    if receipt_file.exists():
        try:
            rec = json.loads(receipt_file.read_text(encoding="utf-8"))
            if rec.get("install_dir"):
                install_dirs.append(Path(rec["install_dir"]).resolve())
            if rec.get("bin_dir"):
                path_dirs_to_strip.append(Path(rec["bin_dir"]).resolve())
            if rec.get("scripts_dir"):
                path_dirs_to_strip.append(Path(rec["scripts_dir"]).resolve())
            if rec.get("desktop_shortcut"):
                sc = Path(rec["desktop_shortcut"])
                if sc.exists():
                    sc.unlink()
                    removed_paths.append(str(sc))
            for sm_item in rec.get("start_menu_shortcuts", []) or []:
                sm_p = Path(str(sm_item))
                if sm_p.exists():
                    sm_p.unlink()
                    removed_paths.append(str(sm_p))
            if rec.get("base_python"):
                base_py_for_deferred = str(rec["base_python"])
        except (OSError, json.JSONDecodeError):
            pass

    if clean_os_registry and is_win:
        reg_inst = _win_read_registry_value(registry_root_key, "InstallPath")
        if reg_inst:
            reg_p = Path(reg_inst).resolve()
            install_dirs.append(reg_p)
            path_dirs_to_strip.extend([reg_p / "bin", reg_p / "Scripts"])
        reg_bin = _win_read_registry_value(registry_root_key, "BinDir")
        if reg_bin:
            path_dirs_to_strip.append(Path(reg_bin).resolve())

    # 1. Stop any running Tray MAS, remove login autostart, and uninstall apps
    try:
        from aurasprout.ui.tray import apply_login_autostart, stop_running_tray

        stop_running_tray(paths)
        apply_login_autostart(False)
    except Exception:
        pass
    if paths.installed_registry_file.exists():
        apps_registry = InstalledAppsRegistry(paths=paths)
        apps_registry.unregister("aurasprout")
        if remove_apps:
            from aurasprout.installer.engine import SproutInstallerEngine

            engine = SproutInstallerEngine(paths=paths)
            for app_rec in list(engine.registry.list_all()):
                if engine.uninstall_app(app_rec.app_id, remove_mvenv=remove_mvenvs):
                    removed_apps.append(app_rec.app_id)

    # 2. Clean Desktop & POSIX shims/config
    desktop_candidates = (
        [Path(desktop_dir).resolve()]
        if desktop_dir is not None
        else [
            resolve_user_desktop_dir(),
            Path.home() / "Desktop",
            Path.home() / "OneDrive" / "Desktop",
        ]
    )
    for d_dir in desktop_candidates:
        for cand in (
            d_dir / "AuraSprout.lnk",
            d_dir / "aurasprout.cmd",
            d_dir / "aurasprout-aurasprout.desktop",
        ):
            try:
                if cand.exists():
                    cand.unlink()
                    if str(cand) not in removed_paths:
                        removed_paths.append(str(cand))
            except OSError:
                pass

    try:
        from auraseed.lifecycle import refresh_os_shell_cache, resolve_user_start_menu_dir

        sm_dir = (
            Path(start_menu_dir).resolve()
            if start_menu_dir is not None
            else resolve_user_start_menu_dir()
        )
        for sub in (sm_dir / "AuraSprout", sm_dir / "AuraSeed", sm_dir):
            if not sub.exists():
                continue
            for name in ("AuraSprout", "aurasprout", "Uninstall AuraSprout", "uninstall-aurasprout"):
                for ext in (".lnk", ".cmd", ".desktop", ".command"):
                    cand = sub / f"{name}{ext}"
                    if cand.exists():
                        cand.unlink()
                        if str(cand) not in removed_paths:
                            removed_paths.append(str(cand))
        for folder_name in ("AuraSprout", "AuraSeed"):
            sm_folder = sm_dir / folder_name
            if sm_folder.exists() and sm_folder.is_dir() and not any(sm_folder.iterdir()):
                sm_folder.rmdir()
        refresh_os_shell_cache(sm_dir)
    except OSError as exc:
        _LOG.debug("Failed while cleaning Start Menu shortcuts: %s", exc)

    cfg_dir = Path(config_dir).resolve() if config_dir else (Path.home() / ".config" / "aurasprout")
    if cfg_dir.exists():
        shutil.rmtree(cfg_dir, ignore_errors=True)
        removed_paths.append(str(cfg_dir))

    bin_posix = Path(posix_bin_dir).resolve() if posix_bin_dir else (Path.home() / ".local" / "bin")
    if (bin_posix / "aurasprout").exists():
        try:
            (bin_posix / "aurasprout").unlink()
            removed_paths.append(str(bin_posix / "aurasprout"))
        except OSError:
            pass

    # 3. Clean OS registry & HKCU Environment
    if clean_os_registry and is_win:
        cleaned_registry.extend(_win_delete_registry_tree(registry_root_key))
        cleaned_registry.extend(_win_delete_registry_tree(uninstall_reg_key))
        vars_del, path_cleaned = _win_cleanup_hkcu_env(
            prefixes=("AURASPROUT_",),
            path_dirs_to_remove=path_dirs_to_strip,
            env_subkey=env_reg_subkey,
        )
        cleaned_env_vars.extend(vars_del)

    # 4. Remove standalone directories & data roots (preserving apps/ when remove_apps=False!)
    cur_py_norm = _norm_path_str(Path(sys.executable))
    targets: List[Path] = []
    seen_norms = set()
    root_children_to_clean: List[Path] = (
        [resolved_user_root]
        if remove_apps
        else [
            p
            for p in (resolved_user_root.iterdir() if resolved_user_root.exists() else [])
            if p.name.lower() != "apps"
        ]
    )
    for p in [*install_dirs, *root_children_to_clean, resolved_cell_root / ".sprout"]:
        rp = Path(p).resolve()
        n = _norm_path_str(rp)
        if n not in seen_norms:
            seen_norms.add(n)
            targets.append(rp)

    # Detach any leftover active junctions inside user_root/apps before rmtree
    apps_parent = resolved_user_root / "apps"
    if remove_apps and apps_parent.is_dir():
        from aurasprout.installer.engine import SproutInstallerEngine

        for app_dir in apps_parent.iterdir():
            SproutInstallerEngine._detach_link_or_junction(app_dir / "active")

    deferred_dirs: List[Path] = []
    for target in targets:
        if not target.exists():
            continue
        target_norm = _norm_path_str(target)
        # On Windows a running python.exe locks its own directory tree while executing
        if is_win and cur_py_norm.startswith(target_norm + os.sep):
            shutil.rmtree(target, ignore_errors=True)
            if target.exists():
                deferred_dirs.append(target)
        else:
            shutil.rmtree(target, ignore_errors=True)
            removed_paths.append(str(target))

    if deferred_dirs and base_py_for_deferred and Path(base_py_for_deferred).exists():
        dirs_literal = repr([str(d) for d in deferred_dirs])
        script = (
            "import os, shutil, time\n"
            f"dirs = {dirs_literal}\n"
            "for _ in range(6):\n"
            "    time.sleep(0.5)\n"
            "    for d in dirs:\n"
            "        if os.path.exists(d):\n"
            "            shutil.rmtree(d, ignore_errors=True)\n"
        )
        kwargs: Dict[str, Any] = {"shell": False}
        if is_win:
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(
                subprocess, "DETACHED_PROCESS", 0
            )
        subprocess.Popen([base_py_for_deferred, "-c", script], **kwargs)
        removed_paths.extend(str(d) for d in deferred_dirs)

    package_removed = False
    if remove_package:
        py = python_executable or sys.executable
        res = subprocess.run(
            [str(py), "-m", "pip", "uninstall", "-y", "aurasprout"],
            capture_output=True,
            text=True,
            shell=False,
            timeout=120,
        )
        package_removed = res.returncode == 0

    return {
        "removed_apps": sorted(set(removed_apps)),
        "removed_paths": removed_paths,
        "cleaned_registry": cleaned_registry,
        "cleaned_env_vars": cleaned_env_vars,
        "path_cleaned": path_cleaned,
        "deferred_cleanup": [str(d) for d in deferred_dirs],
        "package_removed": package_removed,
    }
