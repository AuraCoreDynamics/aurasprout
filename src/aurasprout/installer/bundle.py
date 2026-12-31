"""Builder for OS-native self-contained AuraSprout setup bundles.

Produces ready-to-run zero-privilege installer archives for Windows (and Unix):
- Contains native bootstrappers (setup.bat, setup.ps1, setup.sh)
- Bundles full source trees for `aurasprout` and `auraseed`
- Uses AuraSeed discovery to find or provision a Python runtime
- Installs AuraSprout into `%LOCALAPPDATA%\\AuraSprout\\standalone`
- Generates desktop shortcuts, start menu entries, and desktop hub launcher
- Safely handles atomic self-updating to avoid file-locking on active processes
"""

from __future__ import annotations

import logging
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Optional

from aurasprout.catalog.crypto import compute_sha256

_LOG = logging.getLogger(__name__)

SETUP_BAT_TEMPLATE = """@echo off
setlocal enabledelayedexpansion
title AuraSprout Zero-Privilege Installer

echo =======================================================
echo   AuraSprout OS-Native User-Space Installer
echo   Zero-Privilege Python Application Hub
echo =======================================================
echo.

set "SCRIPT_DIR=%~dp0"
set "FOUND_PYTHON="
set "FALLBACK_PYTHON="

:: 1. Search PATH for valid Python 3.10+ with venv + ensurepip (preferring tkinter)
for %%X in (python.exe) do (
    if exist "%%~$PATH:X" (
        for %%F in ("%%~$PATH:X") do (
            if %%~zF gtr 0 (
                call :CheckPython "%%~$PATH:X"
                if defined FOUND_PYTHON goto :RunInstaller
            )
        )
    )
)

:: 2. Search common user & system install paths
set "CANDIDATE_PATHS=%LOCALAPPDATA%\\Programs\\Python\\Python314\\python.exe %LOCALAPPDATA%\\Programs\\Python\\Python313\\python.exe %LOCALAPPDATA%\\Programs\\Python\\Python312\\python.exe %LOCALAPPDATA%\\Programs\\Python\\Python311\\python.exe %LOCALAPPDATA%\\Programs\\Python\\Python310\\python.exe %PROGRAMFILES%\\Python314\\python.exe %PROGRAMFILES%\\Python313\\python.exe %PROGRAMFILES%\\Python312\\python.exe %PROGRAMFILES%\\Python311\\python.exe %PROGRAMFILES%\\Python310\\python.exe"

for %%P in (%CANDIDATE_PATHS%) do (
    if exist "%%P" (
        call :CheckPython "%%P"
        if defined FOUND_PYTHON goto :RunInstaller
    )
)

:: 3. Check existing AuraSeed bootstrapped runtimes
set "USER_BOOTSTRAP=%LOCALAPPDATA%\\AuraSeed\\base_python\\python.exe"
if exist "%USER_BOOTSTRAP%" (
    call :CheckPython "%USER_BOOTSTRAP%"
    if defined FOUND_PYTHON goto :RunInstaller
)

:: 4. Use non-tkinter fallback only if no tkinter-capable Python was found
if defined FALLBACK_PYTHON (
    echo [AuraSprout Warning] Selected Python lacks tkinter; Desktop Hub GUI may require Tcl/Tk.
    set "FOUND_PYTHON=!FALLBACK_PYTHON!"
    goto :RunInstaller
)

:: 5. If no Python >= 3.10 with venv/ensurepip is found, delegate to PowerShell installer with automated bootstrap
if exist "%SCRIPT_DIR%setup.ps1" (
    echo [AuraSprout] No Python 3.10+ with venv/ensurepip detected. Delegating to PowerShell bootstrapper...
    powershell -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%setup.ps1" %*
    exit /b !errorlevel!
)

echo [AuraSprout Error] No Python 3.10+ runtime with venv/ensurepip found. Please install Python or PowerShell.
pause
exit /b 1

:CheckPython
"%~1" -c "import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if !errorlevel! neq 0 exit /b 1
"%~1" -c "import tkinter" >nul 2>&1
if !errorlevel! equ 0 (
    set "FOUND_PYTHON=%~1"
    exit /b 0
)
if not defined FALLBACK_PYTHON set "FALLBACK_PYTHON=%~1"
exit /b 0

:RunInstaller
echo [AuraSprout] Using Python interpreter: !FOUND_PYTHON!
"%FOUND_PYTHON%" "%SCRIPT_DIR%setup.py" %*
if !errorlevel! equ 0 (
    echo.
    echo =======================================================
    echo   AuraSprout installation completed successfully!
    echo =======================================================
) else (
    echo.
    echo [AuraSprout Error] Installation failed with exit code !errorlevel!
)
pause
exit /b !errorlevel!
"""

SETUP_PS1_TEMPLATE = """# AuraSprout OS-Native PowerShell Installer
[CmdletBinding()]
param(
    [string]$Dest = "$env:LOCALAPPDATA\\AuraSprout\\standalone",
    [switch]$NoShortcut,
    [switch]$AddToPath,
    [switch]$NoAddToPath,
    [switch]$Offline,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = 'Stop'
Write-Host "=======================================================" -ForegroundColor Cyan
Write-Host "  AuraSprout Zero-Privilege Installer (PowerShell)" -ForegroundColor Cyan
Write-Host "=======================================================" -ForegroundColor Cyan

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path

# Normalize forwarded setup.py-style flags (e.g. from setup.bat)
$PassThroughArgs = @()
if ($ExtraArgs) {
    for ($i = 0; $i -lt $ExtraArgs.Count; $i++) {
        $tok = $ExtraArgs[$i]
        if ($tok -eq "--dest" -and ($i + 1) -lt $ExtraArgs.Count) {
            $Dest = $ExtraArgs[++$i]
        } elseif ($tok -eq "--no-shortcut") {
            $NoShortcut = $true
        } elseif ($tok -eq "--no-add-to-path") {
            $NoAddToPath = $true
        } elseif ($tok -eq "--add-to-path") {
            $AddToPath = $true
        } elseif ($tok -eq "--offline") {
            $Offline = $true
        } else {
            $PassThroughArgs += $tok
        }
    }
}

# 1. Discover Python using PATH and standard locations (preferring tkinter support)
$PythonCandidates = @(
    "python.exe",
    "$env:LOCALAPPDATA\\Programs\\Python\\Python314\\python.exe",
    "$env:LOCALAPPDATA\\Programs\\Python\\Python313\\python.exe",
    "$env:LOCALAPPDATA\\Programs\\Python\\Python312\\python.exe",
    "$env:LOCALAPPDATA\\Programs\\Python\\Python311\\python.exe",
    "$env:LOCALAPPDATA\\Programs\\Python\\Python310\\python.exe",
    "$env:ProgramFiles\\Python314\\python.exe",
    "$env:ProgramFiles\\Python313\\python.exe",
    "$env:ProgramFiles\\Python312\\python.exe",
    "$env:ProgramFiles\\Python311\\python.exe",
    "$env:ProgramFiles\\Python310\\python.exe",
    "$env:LOCALAPPDATA\\AuraSeed\\base_python\\python.exe"
)

function Test-PythonProbe {
    param(
        [Parameter(Mandatory = $true)][string]$ExePath,
        [Parameter(Mandatory = $true)][string]$Code
    )
    # In Windows PowerShell 5.1, redirecting native stderr with $ErrorActionPreference='Stop'
    # raises a terminating NativeCommandError before $LASTEXITCODE can be inspected.
    $prevPref = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $null = & $ExePath -c $Code 2>&1
        return ($LASTEXITCODE -eq 0)
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $prevPref
    }
}

$ValidPython = $null
$FallbackPythonNoTk = $null
foreach ($cand in $PythonCandidates) {
    try {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        $p = if ($cmd) { $cmd.Source } else { $cand }
        if (Test-Path $p) {
            if (Test-PythonProbe -ExePath $p -Code "import sys, venv, ensurepip; sys.exit(0 if sys.version_info >= (3, 10) else 1)") {
                if (Test-PythonProbe -ExePath $p -Code "import tkinter") {
                    $ValidPython = $p
                    break
                } elseif (-not $FallbackPythonNoTk) {
                    $FallbackPythonNoTk = $p
                }
            }
        }
    } catch {}
}

if (-not $ValidPython -and $FallbackPythonNoTk) {
    $ValidPython = $FallbackPythonNoTk
    Write-Host "[AuraSprout Warning] Selected Python lacks tkinter; Desktop Hub GUI may require Tcl/Tk." -ForegroundColor Yellow
}

# 2. Automated bootstrap fallback if Python with venv+ensurepip is missing
if (-not $ValidPython) {
    Write-Host "[AuraSprout] No Python 3.10+ with venv/ensurepip found. Bootstrapping user-space Python runtime..." -ForegroundColor Yellow
    $BootstrapTarget = "$env:LOCALAPPDATA\\AuraSeed\\base_python"
    $ExtractStage = "$env:LOCALAPPDATA\\AuraSeed\\_python_stage"
    New-Item -ItemType Directory -Force -Path $BootstrapTarget | Out-Null
    New-Item -ItemType Directory -Force -Path $ExtractStage | Out-Null

    $PyVer = "3.12.8"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $BootstrappedOk = $false

    # Prefer official python.org user-space installer (includes pip + Tcl/Tk for Desktop Hub)
    try {
        $PyInstallerUrl = "https://www.python.org/ftp/python/$PyVer/python-$PyVer-amd64.exe"
        $PyInstallerExe = "$ExtractStage\\python-$PyVer-amd64.exe"
        Write-Host "[AuraSprout] Downloading user-space Python $PyVer (with pip & Tcl/Tk)..." -ForegroundColor Gray
        Invoke-WebRequest -Uri $PyInstallerUrl -OutFile $PyInstallerExe -UseBasicParsing
        $proc = Start-Process -FilePath $PyInstallerExe -ArgumentList '/quiet','InstallAllUsers=0','PrependPath=0','Include_pip=1','Include_tcltk=1','Include_launcher=0',('"TargetDir=' + $BootstrapTarget + '"') -Wait -PassThru
        if ($proc.ExitCode -eq 0 -and (Test-Path "$BootstrapTarget\\python.exe")) {
            $BootstrappedOk = $true
        } else {
            Write-Host "[AuraSprout] Official Python installer exited with code $($proc.ExitCode); falling back to NuGet package..." -ForegroundColor Yellow
        }
    } catch {
        Write-Host "[AuraSprout] Official Python installer bootstrap failed ($_); falling back to NuGet package..." -ForegroundColor Yellow
    }

    if (-not $BootstrappedOk) {
        $PkgUrl = "https://www.nuget.org/api/v2/package/python/$PyVer"
        $PkgDest = "$ExtractStage\\python-$PyVer.zip"
        Write-Host "[AuraSprout] Downloading fallback user-space Python $PyVer runtime..." -ForegroundColor Gray
        Invoke-WebRequest -Uri $PkgUrl -OutFile $PkgDest -UseBasicParsing
        Expand-Archive -Path $PkgDest -DestinationPath $ExtractStage -Force
        $ToolsDir = Join-Path $ExtractStage "tools"
        if (Test-Path $ToolsDir) {
            Copy-Item -Path "$ToolsDir\\*" -Destination $BootstrapTarget -Recurse -Force
        }
    }

    Remove-Item -Path $ExtractStage -Recurse -Force -ErrorAction SilentlyContinue
    $ValidPython = "$BootstrapTarget\\python.exe"

    if (-not (Test-PythonProbe -ExePath $ValidPython -Code "import tkinter")) {
        Write-Host "[AuraSprout Warning] Bootstrapped Python lacks tkinter; CLI and Web UI will work, Desktop Hub GUI requires Tcl/Tk." -ForegroundColor Yellow
    }
}

Write-Host "[AuraSprout] Executing installer with $ValidPython..." -ForegroundColor Green
$SetupPy = Join-Path $ScriptDir "setup.py"

$ArgsList = @($SetupPy, "--dest", $Dest)
if ($NoShortcut) { $ArgsList += "--no-shortcut" } else { $ArgsList += "--shortcut" }
if ($NoAddToPath -and -not $AddToPath) { $ArgsList += "--no-add-to-path" } else { $ArgsList += "--add-to-path" }
if ($Offline) { $ArgsList += "--offline" }
if ($PassThroughArgs) { $ArgsList += $PassThroughArgs }

& $ValidPython @ArgsList
if ($LASTEXITCODE -eq 0) {
    $BinDir = Join-Path $Dest "bin"
    if (-not ($NoAddToPath -and -not $AddToPath) -and (Test-Path $BinDir)) {
        $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
        $MachinePath = [Environment]::GetEnvironmentVariable("Path", "Machine")
        $env:Path = (@($MachinePath, $UserPath) | Where-Object { $_ }) -join ";"
        Write-Host "[AuraSprout] CLI shims registered in $BinDir (available: aurasprout, auraseed)." -ForegroundColor Gray
    }
    Write-Host "`n[AuraSprout] Installation completed successfully!" -ForegroundColor Green
} else {
    Write-Host "`n[AuraSprout Error] Installation failed with exit code $LASTEXITCODE" -ForegroundColor Red
}
"""

SETUP_SH_TEMPLATE = """#!/usr/bin/env bash
set -e

echo "======================================================="
echo "  AuraSprout OS-Native User-Space Installer (Unix)"
echo "======================================================="

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FOUND_PYTHON=""
FOUND_WITHOUT_VENV=""

for cmd in python3 python; do
    if command -v "$cmd" >/dev/null 2>&1; then
        if "$cmd" -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" 2>/dev/null; then
            if "$cmd" -c "import venv, ensurepip" 2>/dev/null; then
                FOUND_PYTHON="$cmd"
                break
            elif [ -z "$FOUND_WITHOUT_VENV" ]; then
                FOUND_WITHOUT_VENV="$cmd"
            fi
        fi
    fi
done

if [ -z "$FOUND_PYTHON" ]; then
    if [ -n "$FOUND_WITHOUT_VENV" ]; then
        echo "[AuraSprout Error] Python 3.10+ ($FOUND_WITHOUT_VENV) is missing 'venv' or 'ensurepip'."
        echo "  On Debian/Ubuntu, install it with: sudo apt-get install python3-venv"
    else
        echo "[AuraSprout Error] Python 3.10+ with venv/ensurepip is required but not found in PATH."
    fi
    exit 1
fi

echo "[AuraSprout] Using Python interpreter: $($FOUND_PYTHON -c 'import sys; print(sys.executable)')"
"$FOUND_PYTHON" "$SCRIPT_DIR/setup.py" "$@"
"""

SETUP_PY_TEMPLATE = """\"\"\"AuraSprout Standalone Setup Script (Runs within the unpacked installer).\"\"\"
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Optional

# Add bundled packages to PYTHONPATH
SCRIPT_DIR = Path(__file__).resolve().parent
BUNDLED_DIR = SCRIPT_DIR / "packages"
if (BUNDLED_DIR / "aurasprout" / "src").is_dir():
    sys.path.insert(0, str(BUNDLED_DIR / "aurasprout" / "src"))
if (BUNDLED_DIR / "auraseed").is_dir():
    sys.path.insert(0, str(BUNDLED_DIR / "auraseed"))

from aurasprout.installer.self_install import install_standalone

def main() -> int:
    parser = argparse.ArgumentParser(description="AuraSprout Standalone Installer")
    parser.add_argument("--dest", default=None, help="Target standalone directory")
    parser.add_argument("--shortcut", action="store_true", default=True, help="Create desktop shortcut")
    parser.add_argument("--no-shortcut", dest="shortcut", action="store_false")
    parser.add_argument("--add-to-path", action="store_true", default=True, help="Add to user PATH")
    parser.add_argument("--no-add-to-path", dest="add_to_path", action="store_false")
    parser.add_argument("--no-register-os", dest="register_os", action="store_false", default=True)
    parser.add_argument(
        "--offline",
        action="store_true",
        default=False,
        help="Skip seeding default remote catalogs when catalogs.json does not exist yet",
    )
    args = parser.parse_args()

    sprout_src = BUNDLED_DIR / "aurasprout"
    seed_src = BUNDLED_DIR / "auraseed"

    print("[AuraSprout] Installing standalone environment...")
    result = install_standalone(
        dest_dir=Path(args.dest) if args.dest else None,
        source_dir=sprout_src,
        dep_sources=[seed_src] if seed_src.is_dir() else None,
        add_to_path=args.add_to_path,
        create_shortcut=args.shortcut,
        register_os=args.register_os,
        offline=args.offline,
    )

    print(f"[AuraSprout] Installed to: {result.get('install_dir')}")
    print(f"[AuraSprout] Desktop Shortcut: {result.get('desktop_shortcut')}")
    print("[AuraSprout] Setup complete! You can now launch AuraSprout from your desktop or start menu.")
    return 0

if __name__ == "__main__":
    sys.exit(main())
"""


def _stage_installer_payload(
    stage_dir: Path,
    aurasprout_dir: Path,
    auraseed_dir: Path,
) -> None:
    """Stage setup scripts and bundled packages into *stage_dir*."""
    (stage_dir / "setup.bat").write_text(SETUP_BAT_TEMPLATE, encoding="utf-8")
    (stage_dir / "setup.ps1").write_text(SETUP_PS1_TEMPLATE, encoding="utf-8")
    (stage_dir / "setup.sh").write_text(SETUP_SH_TEMPLATE, encoding="utf-8")
    (stage_dir / "setup.py").write_text(SETUP_PY_TEMPLATE, encoding="utf-8")

    pkg_dir = stage_dir / "packages"
    pkg_dir.mkdir(parents=True, exist_ok=True)
    ignore = shutil.ignore_patterns(
        "__pycache__",
        "*.pyc",
        ".git",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".venv",
        "venv",
        ".bootstrapped_python",
        ".python*",
        "*.egg-info",
        "dist",
        "build",
        "pip",
    )
    shutil.copytree(aurasprout_dir, pkg_dir / "aurasprout", dirs_exist_ok=True, ignore=ignore)
    shutil.copytree(auraseed_dir, pkg_dir / "auraseed", dirs_exist_ok=True, ignore=ignore)


def build_native_installer_zip(
    out_dir: Path,
    aurasprout_dir: Path,
    auraseed_dir: Path,
    version: str = "0.2.0",
) -> Path:
    """Build a zero-privilege, ready-to-run `aurasprout-<version>-installer.zip` bundle."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"aurasprout-{version}-installer.zip"

    stage_dir = Path(tempfile.mkdtemp(prefix="sprout_bundle_"))
    try:
        _stage_installer_payload(stage_dir, aurasprout_dir, auraseed_dir)

        if zip_path.exists():
            zip_path.unlink()

        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(stage_dir.rglob("*")):
                if item.is_file():
                    arcname = item.relative_to(stage_dir).as_posix()
                    zf.write(item, arcname)

        sha256 = compute_sha256(zip_path)
        sha_file = Path(str(zip_path) + ".sha256")
        sha_file.write_text(f"{sha256} *{zip_path.name}\n", encoding="utf-8")

        _LOG.info("Built native installer archive: %s (SHA-256: %s)", zip_path, sha256)
        return zip_path
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def build_native_installer_exe(
    out_dir: Path,
    aurasprout_dir: Path,
    auraseed_dir: Path,
    version: str = "0.2.0",
    *,
    zip_path: Optional[Path] = None,
    optional: bool = False,
) -> Optional[Path]:
    """Build a self-extracting Windows `.exe` installer via `iexpress.exe`."""
    import subprocess

    iexpress = shutil.which("iexpress")
    if not iexpress:
        if optional:
            _LOG.warning("Skipping .exe installer build: iexpress.exe not found in PATH")
            return None
        raise RuntimeError("iexpress.exe is required to build .exe installer on Windows")

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    exe_path = out_dir / f"aurasprout-{version}-installer.exe"

    resolved_zip = (
        Path(zip_path).resolve()
        if zip_path is not None and Path(zip_path).is_file()
        else build_native_installer_zip(out_dir, aurasprout_dir, auraseed_dir, version=version)
    )

    work_dir = Path(tempfile.mkdtemp(prefix="sprout_exe_"))
    try:
        zip_copy = work_dir / resolved_zip.name
        shutil.copy2(resolved_zip, zip_copy)
        run_cmd = work_dir / "run_setup.cmd"
        run_cmd.write_text(
            "@echo off\r\n"
            f'tar -xf "{resolved_zip.name}" 2>nul || powershell -NoProfile -Command "Expand-Archive -LiteralPath \'{resolved_zip.name}\' -DestinationPath . -Force"\r\n'
            "call setup.bat\r\n",
            encoding="utf-8",
        )
        sed_file = work_dir / "installer.sed"
        sed_file.write_text(
            "[Version]\r\n"
            "Class=IEXPRESS\r\n"
            "SEDVersion=3\r\n"
            "[Options]\r\n"
            "PackagePurpose=InstallApp\r\n"
            "ShowInstallProgramWindow=1\r\n"
            "HideExtractAnimation=0\r\n"
            "UseLongFileName=1\r\n"
            "InsideCompressed=0\r\n"
            "CAB_FixedSize=0\r\n"
            "CAB_ResvCodeSigning=0\r\n"
            "RebootMode=N\r\n"
            "InstallPrompt=%InstallPrompt%\r\n"
            "DisplayLicense=%DisplayLicense%\r\n"
            "FinishMessage=%FinishMessage%\r\n"
            "TargetName=%TargetName%\r\n"
            "FriendlyName=%FriendlyName%\r\n"
            "AppLaunched=%AppLaunched%\r\n"
            "PostInstallCmd=%PostInstallCmd%\r\n"
            "AdminQuietInstCmd=%AdminQuietInstCmd%\r\n"
            "UserQuietInstCmd=%UserQuietInstCmd%\r\n"
            "SourceFiles=SourceFiles\r\n"
            "[Strings]\r\n"
            "InstallPrompt=\r\n"
            "DisplayLicense=\r\n"
            "FinishMessage=\r\n"
            f"TargetName={exe_path}\r\n"
            f"FriendlyName=AuraSprout {version} Installer\r\n"
            "AppLaunched=cmd /c run_setup.cmd\r\n"
            "PostInstallCmd=<None>\r\n"
            "AdminQuietInstCmd=\r\n"
            "UserQuietInstCmd=\r\n"
            f"FILE0={resolved_zip.name}\r\n"
            "FILE1=run_setup.cmd\r\n"
            "[SourceFiles]\r\n"
            f"SourceFiles0={work_dir}\r\n"
            "[SourceFiles0]\r\n"
            "%FILE0%=\r\n"
            "%FILE1%=\r\n",
            encoding="utf-8",
        )
        res = subprocess.run(
            [iexpress, "/N", str(sed_file)],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if res.returncode != 0 or not exe_path.is_file():
            msg = f"iexpress failed ({res.returncode}): {res.stderr or res.stdout}"
            if optional:
                _LOG.warning("Skipping .exe installer build: %s", msg)
                return None
            raise RuntimeError(msg)

        sha256 = compute_sha256(exe_path)
        Path(str(exe_path) + ".sha256").write_text(
            f"{sha256} *{exe_path.name}\n", encoding="utf-8"
        )
        _LOG.info("Built native .exe installer: %s (SHA-256: %s)", exe_path, sha256)
        return exe_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def build_native_installer_msi(
    out_dir: Path,
    aurasprout_dir: Path,
    auraseed_dir: Path,
    version: str = "0.2.0",
    *,
    zip_path: Optional[Path] = None,
    optional: bool = True,
) -> Optional[Path]:
    """Build a per-user Windows `.msi` installer using WiX v4+ (`wix build`) when available."""
    import subprocess
    import xml.sax.saxutils as saxutils

    wix_bin = shutil.which("wix")
    if not wix_bin:
        if optional:
            _LOG.warning("Skipping .msi installer build: WiX Toolset ('wix') not found in PATH")
            return None
        raise RuntimeError("WiX Toolset ('wix') is required to build .msi installer")

    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    msi_path = out_dir / f"aurasprout-{version}-installer.msi"

    resolved_zip = (
        Path(zip_path).resolve()
        if zip_path is not None and Path(zip_path).is_file()
        else build_native_installer_zip(out_dir, aurasprout_dir, auraseed_dir, version=version)
    )

    # Normalize version to Major.Minor.Patch for MSI ProductVersion
    ver_parts = [p for p in str(version).split("+")[0].split("-")[0].split(".") if p.isdigit()]
    msi_ver = ".".join((ver_parts + ["0", "0", "0"])[:3])

    work_dir = Path(tempfile.mkdtemp(prefix="sprout_msi_"))
    try:
        zip_copy = work_dir / resolved_zip.name
        shutil.copy2(resolved_zip, zip_copy)
        run_cmd = work_dir / "run_setup.cmd"
        run_cmd.write_text(
            "@echo off\r\n"
            f'tar -xf "{resolved_zip.name}" 2>nul || powershell -NoProfile -Command "Expand-Archive -LiteralPath \'{resolved_zip.name}\' -DestinationPath . -Force"\r\n'
            "call setup.bat\r\n",
            encoding="utf-8",
        )
        wxs_path = work_dir / "aurasprout.wxs"
        zip_src_esc = saxutils.escape(str(zip_copy))
        cmd_src_esc = saxutils.escape(str(run_cmd))
        wxs_path.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<Wix xmlns="http://wixtoolset.org/schemas/v4/wxs">\n'
            f'  <Package Name="AuraSprout" Manufacturer="AuraCore Dynamics" Version="{msi_ver}" '
            'UpgradeCode="7B9E2A40-4E3C-4C12-9B8D-8D3A1F0E2B51" Scope="perUser">\n'
            '    <MajorUpgrade DowngradeErrorMessage="A newer version of AuraSprout is already installed." />\n'
            '    <MediaTemplate EmbedCab="yes" />\n'
            '    <StandardDirectory Id="LocalAppDataFolder">\n'
            '      <Directory Id="AuraSproutDir" Name="AuraSprout">\n'
            '        <Directory Id="INSTALLFOLDER" Name="installer">\n'
            '          <Component Id="InstallerZipComp" Guid="*">\n'
            f'            <File Id="InstallerZip" Source="{zip_src_esc}" KeyPath="yes" />\n'
            '          </Component>\n'
            '          <Component Id="RunSetupCmdComp" Guid="*">\n'
            f'            <File Id="RunSetupCmd" Source="{cmd_src_esc}" KeyPath="yes" />\n'
            '          </Component>\n'
            '        </Directory>\n'
            '      </Directory>\n'
            '    </StandardDirectory>\n'
            '    <Feature Id="MainFeature" Title="AuraSprout" Level="1">\n'
            '      <ComponentRef Id="InstallerZipComp" />\n'
            '      <ComponentRef Id="RunSetupCmdComp" />\n'
            '    </Feature>\n'
            '    <CustomAction Id="RunSetup" Directory="INSTALLFOLDER" ExeCommand="cmd.exe /c run_setup.cmd" Execute="deferred" Return="check" Impersonate="yes" />\n'
            '    <InstallExecuteSequence>\n'
            '      <Custom Action="RunSetup" After="InstallFiles" Condition="NOT Installed" />\n'
            '    </InstallExecuteSequence>\n'
            '  </Package>\n'
            '</Wix>\n',
            encoding="utf-8",
        )
        res = subprocess.run(
            [wix_bin, "build", "-o", str(msi_path), str(wxs_path)],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if res.returncode != 0 or not msi_path.is_file():
            msg = f"wix build failed ({res.returncode}): {res.stderr or res.stdout}"
            if optional:
                _LOG.warning("Skipping .msi installer build: %s", msg)
                return None
            raise RuntimeError(msg)

        sha256 = compute_sha256(msi_path)
        Path(str(msi_path) + ".sha256").write_text(
            f"{sha256} *{msi_path.name}\n", encoding="utf-8"
        )
        _LOG.info("Built native .msi installer: %s (SHA-256: %s)", msi_path, sha256)
        return msi_path
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
