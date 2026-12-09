"""Windows Sandbox (.wsb) generator, bootstrap provisioning, and multi-instance spawner."""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import uuid
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Sequence
from xml.dom import minidom

from aurasprout.contracts.paths import validate_identifier
from aurasprout.demo.sandbox.catalog_host import DemoCatalogHost

SandboxMode = Literal["interactive", "noninteractive"]
SandboxUiMode = Literal["desktop", "web", "none"]

DEFAULT_PYTHON_INSTALLER_URL = "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe"
DEFAULT_GIT_INSTALLER_URL = "https://github.com/git-for-windows/git/releases/download/v2.47.1.windows.1/Git-2.47.1-64-bit.exe"

SANDBOX_ROOT_WIN = r"C:\AuraDemo"
SANDBOX_REMOTE_GIT_DIR = r"C:\AuraDemo\remote\demo-catalog.git"
SANDBOX_BOOTSTRAP_DIR = r"C:\AuraDemo\bootstrap"
SANDBOX_INSTANCE_DIR = r"C:\AuraDemo\instance"
SANDBOX_OUTPUT_DIR = r"C:\AuraDemo\output"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _detect_auracore_sources() -> Dict[str, Optional[Path]]:
    repo_root = Path(__file__).resolve().parents[4]
    ws_root = repo_root.parent
    aurasprout_src = repo_root if (repo_root / "pyproject.toml").is_file() else None
    auraseed_cand = ws_root / "auraseed"
    auraseed_src = (
        auraseed_cand
        if auraseed_cand.is_dir() and (auraseed_cand / "pyproject.toml").is_file()
        else None
    )
    return {"aurasprout": aurasprout_src, "auraseed": auraseed_src}


@dataclass
class MappedFolderSpec:
    """Host-to-Sandbox folder mapping entry in a `.wsb` configuration."""

    host_folder: Path
    sandbox_folder: str
    read_only: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hostFolder": str(self.host_folder),
            "sandboxFolder": self.sandbox_folder,
            "readOnly": self.read_only,
        }


@dataclass
class SandboxLaunchSpec:
    """Configuration describing a single Windows Sandbox instance launch."""

    instance_id: str
    mode: SandboxMode = "interactive"
    ui_mode: SandboxUiMode = "desktop"
    networking: bool = True
    vgpu: bool = True
    memory_mb: int = 4096
    branch: str = "main"
    preinstall_apps: List[str] = field(default_factory=list)
    noninteractive_command: Optional[str] = None
    auto_shutdown_hint: bool = False
    python_installer_url: str = DEFAULT_PYTHON_INSTALLER_URL
    git_installer_url: str = DEFAULT_GIT_INSTALLER_URL
    aurasprout_source: Optional[Path] = None
    auraseed_source: Optional[Path] = None
    wheelhouse_dir: Optional[Path] = None
    install_method: str = "self_install"
    extra_mapped_folders: List[MappedFolderSpec] = field(default_factory=list)


@dataclass
class SandboxInstanceRecord:
    """Persisted metadata for a spawned Windows Sandbox instance."""

    instance_id: str
    created_at: str
    mode: str
    ui_mode: str
    networking: bool
    memory_mb: int
    wsb_path: str
    bootstrap_script: str
    instance_dir: str
    output_dir: str
    result_file: str
    log_file: str
    remote_repo: str
    dry_run: bool = False
    pid: Optional[int] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def generate_wsb_xml(
    mapped_folders: Sequence[MappedFolderSpec],
    logon_command: str,
    *,
    networking: bool = True,
    vgpu: bool = True,
    memory_mb: int = 4096,
    audio_input: bool = False,
    video_input: bool = False,
) -> str:
    """Render a valid Windows Sandbox `.wsb` XML configuration document."""
    root = ET.Element("Configuration")
    ET.SubElement(root, "VGpu").text = "Enable" if vgpu else "Disable"
    ET.SubElement(root, "Networking").text = "Enable" if networking else "Disable"
    ET.SubElement(root, "AudioInput").text = "Enable" if audio_input else "Disable"
    ET.SubElement(root, "VideoInput").text = "Enable" if video_input else "Disable"
    if int(memory_mb) > 0:
        ET.SubElement(root, "MemoryInMB").text = str(int(memory_mb))

    folders_el = ET.SubElement(root, "MappedFolders")
    for mf in mapped_folders:
        mf_el = ET.SubElement(folders_el, "MappedFolder")
        ET.SubElement(mf_el, "HostFolder").text = str(Path(mf.host_folder).resolve())
        ET.SubElement(mf_el, "SandboxFolder").text = str(mf.sandbox_folder)
        ET.SubElement(mf_el, "ReadOnly").text = "true" if mf.read_only else "false"

    logon_el = ET.SubElement(root, "LogonCommand")
    ET.SubElement(logon_el, "Command").text = logon_command

    raw_bytes = ET.tostring(root, encoding="utf-8")
    pretty = minidom.parseString(raw_bytes).toprettyxml(indent="  ", encoding="utf-8")
    return pretty.decode("utf-8")


def _ps_single_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def build_bootstrap_ps1(spec: SandboxLaunchSpec) -> str:
    """Generate the PowerShell LogonCommand script that provisions and runs inside Sandbox."""
    preinstall_json = json.dumps(list(spec.preinstall_apps or []))
    noninteractive_cmd = (spec.noninteractive_command or "").strip()

    return f"""# Auto-generated AuraSprout Windows Sandbox Bootstrap ({spec.instance_id})
param(
    [string]$RemoteGitRepo = '',
    [string]$BootstrapDir = '',
    [string]$InstanceDir = '',
    [string]$OutputDir = '',
    [string]$UserRoot = '',
    [string]$CellRoot = '',
    [string]$StandaloneDest = '',
    [string]$MvenvRoot = '',
    [string]$BasePython = '',
    [switch]$SkipToolInstall,
    [switch]$NoRegisterOs
)

$ErrorActionPreference = 'Stop'

if (-not $RemoteGitRepo) {{ $RemoteGitRepo = '{SANDBOX_REMOTE_GIT_DIR}' }}
if (-not $BootstrapDir) {{ $BootstrapDir = '{SANDBOX_BOOTSTRAP_DIR}' }}
if (-not $InstanceDir) {{ $InstanceDir = '{SANDBOX_INSTANCE_DIR}' }}
if (-not $OutputDir) {{ $OutputDir = '{SANDBOX_OUTPUT_DIR}' }}

$CacheDir = Join-Path $BootstrapDir 'cache'
$WheelhouseDir = Join-Path $BootstrapDir 'wheelhouse'
$LogFile = Join-Path $OutputDir 'bootstrap.log'
$ResultFile = Join-Path $OutputDir 'result.json'
$Mode = {_ps_single_quote(spec.mode)}
$UiMode = {_ps_single_quote(spec.ui_mode)}
$Branch = {_ps_single_quote(spec.branch)}
$InstanceId = {_ps_single_quote(spec.instance_id)}
$PythonUrl = {_ps_single_quote(spec.python_installer_url)}
$GitUrl = {_ps_single_quote(spec.git_installer_url)}
$InstallMethod = {_ps_single_quote(spec.install_method)}
$PreinstallJson = {_ps_single_quote(preinstall_json)}
$CustomNonInteractiveCmd = {_ps_single_quote(noninteractive_cmd)}
$OfflineOnly = ${"true" if not spec.networking else "false"}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
Start-Transcript -Path $LogFile -Force | Out-Null

function Refresh-ProcessPath {{
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $parts = @()
    if ($userPath) {{ $parts += $userPath }}
    if ($machinePath) {{ $parts += $machinePath }}
    $env:Path = ($parts -join ';')
}}

function Ensure-Python {{
    if ($BasePython -and (Test-Path $BasePython)) {{
        return $BasePython
    }}
    if (-not $SkipToolInstall) {{
        Refresh-ProcessPath
    }}
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) {{
        Write-Host "[Sandbox] Python available: $($cmd.Source)"
        return $cmd.Source
    }}
    if ($SkipToolInstall) {{
        throw 'Python executable not found and -SkipToolInstall was specified.'
    }}
    $cached = $null
    if (Test-Path $CacheDir) {{
        $cached = Get-ChildItem -Path $CacheDir -Filter 'python-*.exe' -File -ErrorAction SilentlyContinue | Select-Object -First 1
    }}
    $installer = $null
    if ($cached) {{
        $installer = $cached.FullName
        Write-Host "[Sandbox] Using cached Python installer: $installer"
    }} else {{
        $installer = Join-Path $env:TEMP 'python-installer.exe'
        Write-Host "[Sandbox] Downloading Python installer from $PythonUrl ..."
        Invoke-WebRequest -Uri $PythonUrl -OutFile $installer -UseBasicParsing
    }}
    Write-Host "[Sandbox] Installing Python silently (with Tcl/Tk & pip)..."
    $proc = Start-Process -FilePath $installer -ArgumentList '/quiet','InstallAllUsers=0','PrependPath=1','Include_pip=1','Include_tcltk=1','Include_launcher=1' -Wait -PassThru
    if ($proc.ExitCode -ne 0) {{
        throw "Python installer failed with exit code $($proc.ExitCode)"
    }}
    Refresh-ProcessPath
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $cmd) {{
        throw 'Python executable still not found on PATH after installation.'
    }}
    return $cmd.Source
}}

function Ensure-Git {{
    if (-not $SkipToolInstall) {{
        Refresh-ProcessPath
    }}
    $cmd = Get-Command git -ErrorAction SilentlyContinue
    if (-not $cmd) {{
        if ($SkipToolInstall) {{
            throw 'Git executable not found and -SkipToolInstall was specified.'
        }}
        $cached = $null
        if (Test-Path $CacheDir) {{
            $cached = Get-ChildItem -Path $CacheDir -Filter 'Git-*.exe' -File -ErrorAction SilentlyContinue | Select-Object -First 1
        }}
        $installer = $null
        if ($cached) {{
            $installer = $cached.FullName
            Write-Host "[Sandbox] Using cached Git installer: $installer"
        }} else {{
            $installer = Join-Path $env:TEMP 'git-installer.exe'
            Write-Host "[Sandbox] Downloading Git installer from $GitUrl ..."
            Invoke-WebRequest -Uri $GitUrl -OutFile $installer -UseBasicParsing
        }}
        Write-Host "[Sandbox] Installing Git silently..."
        $proc = Start-Process -FilePath $installer -ArgumentList '/VERYSILENT','/NORESTART','/NOCANCEL','/SP-' -Wait -PassThru
        if ($proc.ExitCode -ne 0) {{
            throw "Git installer failed with exit code $($proc.ExitCode)"
        }}
        Refresh-ProcessPath
        $cmd = Get-Command git -ErrorAction SilentlyContinue
        if (-not $cmd) {{
            throw 'Git executable still not found on PATH after installation.'
        }}
    }}
    # Mapped bare repo on C:\\AuraDemo\\remote is owned by host SID; trust it inside Sandbox.
    if (-not $SkipToolInstall) {{
        & git config --global --add safe.directory '*' | Out-Null
    }}
    Write-Host "[Sandbox] Git ready: $($cmd.Source)"
}}

$exitSuccess = $false
$summary = @{{
    instanceId = $InstanceId
    mode = $Mode
    startedAt = (Get-Date).ToString('o')
    auraseedReady = $false
    aurasproutReady = $false
    installedApps = @()
    success = $false
    error = $null
}}

try {{
    $pyExe = Ensure-Python
    Ensure-Git

    if ($UserRoot) {{
        New-Item -ItemType Directory -Force -Path $UserRoot | Out-Null
        $env:AURASPROUT_HOME = $UserRoot
    }}
    if ($CellRoot) {{
        New-Item -ItemType Directory -Force -Path $CellRoot | Out-Null
        $env:AURASPROUT_CELL_ROOT = $CellRoot
    }}
    if ($MvenvRoot) {{
        New-Item -ItemType Directory -Force -Path $MvenvRoot | Out-Null
        $env:AURASEED_MVENV_ROOT = $MvenvRoot
    }}

    if (Test-Path $WheelhouseDir) {{
        $env:PIP_FIND_LINKS = $WheelhouseDir
        Write-Host "[Sandbox] Offline/cached wheelhouse enabled: $WheelhouseDir"
    }}

    # Copy staged sources to writable TEMP inside Sandbox before pip/self-install.
    $StageWork = Join-Path $env:TEMP ('aurasprout_stage_' + $InstanceId)
    New-Item -ItemType Directory -Force -Path $StageWork | Out-Null

    $BootstrapSrc = Join-Path $BootstrapDir 'src'
    $LocalSproutSrc = Join-Path $BootstrapSrc 'aurasprout'
    $LocalSeedSrc = Join-Path $BootstrapSrc 'auraseed'
    $TempSproutSrc = $null
    $TempSeedSrc = $null

    if (Test-Path $LocalSproutSrc) {{
        $TempSproutSrc = Join-Path $StageWork 'aurasprout'
        if (Test-Path $TempSproutSrc) {{ Remove-Item -Recurse -Force $TempSproutSrc }}
        Copy-Item -Path $LocalSproutSrc -Destination $TempSproutSrc -Recurse -Force
    }}
    if (Test-Path $LocalSeedSrc) {{
        $TempSeedSrc = Join-Path $StageWork 'auraseed'
        if (Test-Path $TempSeedSrc) {{ Remove-Item -Recurse -Force $TempSeedSrc }}
        Copy-Item -Path $LocalSeedSrc -Destination $TempSeedSrc -Recurse -Force
    }}

    if (-not $SkipToolInstall) {{
        if ($TempSeedSrc) {{
            Write-Host "[Sandbox] Installing auraseed (non-editable)..."
            if ((Test-Path $WheelhouseDir) -and $OfflineOnly) {{
                & $pyExe -m pip install --no-index --find-links $WheelhouseDir $TempSeedSrc
            }} elseif (Test-Path $WheelhouseDir) {{
                & $pyExe -m pip install --find-links $WheelhouseDir $TempSeedSrc
            }} else {{
                & $pyExe -m pip install $TempSeedSrc
            }}
        }}
        if ($TempSproutSrc) {{
            Write-Host "[Sandbox] Installing aurasprout bootstrapper (non-editable)..."
            if ((Test-Path $WheelhouseDir) -and $OfflineOnly) {{
                & $pyExe -m pip install --no-index --find-links $WheelhouseDir $TempSproutSrc
            }} elseif (Test-Path $WheelhouseDir) {{
                & $pyExe -m pip install --find-links $WheelhouseDir $TempSproutSrc
            }} else {{
                & $pyExe -m pip install $TempSproutSrc
            }}
        }}
    }}

    if ($InstallMethod -eq 'zip') {{
        Write-Host "[Sandbox] Performing standalone cleanroom aurasprout zip installer..."
        $ZipPkg = Get-ChildItem -Path $InstanceDir -Filter 'aurasprout-*-installer.zip' -File -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $ZipPkg) {{
            throw "Installer zip not found in $InstanceDir"
        }}
        $ZipUnpack = Join-Path $StageWork 'zip_installer'
        if (Test-Path $ZipUnpack) {{ Remove-Item -Recurse -Force $ZipUnpack }}
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        [System.IO.Compression.ZipFile]::ExtractToDirectory($ZipPkg.FullName, $ZipUnpack)
        $SetupPy = Join-Path $ZipUnpack 'setup.py'
        if (-not (Test-Path $SetupPy)) {{
            throw "setup.py missing from unpacked zip: $ZipUnpack"
        }}
        $zipArgs = @($SetupPy)
        if ($StandaloneDest) {{ $zipArgs += @('--dest', $StandaloneDest) }}
        if ($NoRegisterOs) {{
            $zipArgs += @('--no-shortcut', '--no-add-to-path', '--no-register-os')
        }}
        if ($UserRoot) {{ $env:AURASPROUT_HOME = $UserRoot }}
        if ($CellRoot) {{ $env:AURAGRID_CELL_ROOT = $CellRoot }}
        & $pyExe @zipArgs
        if ($LASTEXITCODE -ne 0) {{
            throw "zip setup.py failed ($LASTEXITCODE)"
        }}
        $receiptRoot = if ($UserRoot) {{ $UserRoot }} else {{ Join-Path $env:LOCALAPPDATA 'AuraSprout' }}
        $receiptFile = Join-Path $receiptRoot 'standalone_install.json'
        if (-not (Test-Path $receiptFile)) {{
            throw "standalone_install.json missing after zip install: $receiptFile"
        }}
        $siData = Get-Content -Path $receiptFile -Raw | ConvertFrom-Json
    }} else {{
        Write-Host "[Sandbox] Performing standalone cleanroom aurasprout self-install..."
        $selfInstallArgs = @('-m', 'aurasprout')
        if ($UserRoot) {{ $selfInstallArgs += @('--user-root', $UserRoot) }}
        if ($CellRoot) {{ $selfInstallArgs += @('--cell-root', $CellRoot) }}
        $selfInstallArgs += @('self-install', '--base-python', $pyExe, '--json')
        if ($StandaloneDest) {{
            $selfInstallArgs += @('--dest', $StandaloneDest)
        }}
        if ($NoRegisterOs) {{
            $selfInstallArgs += '--no-register'
        }} else {{
            $selfInstallArgs += @('--add-to-path', '--shortcut')
        }}
        if ($TempSproutSrc) {{
            $selfInstallArgs += @('--source', $TempSproutSrc)
        }}
        if ($TempSeedSrc) {{
            $selfInstallArgs += @('--dep', $TempSeedSrc)
        }}
        if ((Test-Path $WheelhouseDir) -and $OfflineOnly) {{
            $selfInstallArgs += @('--wheelhouse', $WheelhouseDir)
        }}
        $prevPyPath = $env:PYTHONPATH
        $bootPaths = @()
        if ($TempSproutSrc) {{ $bootPaths += (Join-Path $TempSproutSrc 'src') }}
        if ($TempSeedSrc) {{ $bootPaths += $TempSeedSrc }}
        if ($bootPaths.Count -gt 0) {{
            $env:PYTHONPATH = ($bootPaths -join ';')
        }}
        try {{
            $siOut = (& $pyExe @selfInstallArgs | Out-String)
            $siExit = $LASTEXITCODE
        }} finally {{
            if ($null -eq $prevPyPath) {{
                Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
            }} else {{
                $env:PYTHONPATH = $prevPyPath
            }}
        }}
        if ($siExit -ne 0) {{
            throw "aurasprout self-install failed ($siExit): $siOut"
        }}
        $siData = ConvertFrom-Json -InputObject $siOut
    }}
    $StandalonePy = $siData.python_path
    if (-not $StandalonePy -or -not (Test-Path $StandalonePy)) {{
        throw "Standalone python executable missing from self-install report: $siOut"
    }}
    $SproutCmd = $siData.launchers.bat
    if (-not $SproutCmd -or -not (Test-Path $SproutCmd)) {{
        $SproutCmd = $StandalonePy
    }}
    if (-not $NoRegisterOs) {{
        Refresh-ProcessPath
    }}

    & $StandalonePy -m auraseed mvenv list --json | Out-Null
    if ($LASTEXITCODE -eq 0) {{
        $summary.auraseedReady = $true
    }}
    & $SproutCmd catalog list --installed --json | Out-Null
    if ($LASTEXITCODE -eq 0) {{
        $summary.aurasproutReady = $true
    }}

    if (Test-Path $RemoteGitRepo) {{
        Write-Host "[Sandbox] Attaching & pulling Git Demo Catalog ($RemoteGitRepo)..."
        & $SproutCmd catalog add-source $RemoteGitRepo --label 'Remote Demo Catalog (Git)' --branch $Branch --default | Out-Null
        & $SproutCmd catalog pull $RemoteGitRepo --branch $Branch | Out-Null
    }} else {{
        Write-Warning "[Sandbox] Remote Git repo not found at $RemoteGitRepo"
    }}

    $preApps = @()
    if ($PreinstallJson) {{
        $parsedPre = ConvertFrom-Json -InputObject $PreinstallJson
        if ($parsedPre) {{
            $preApps = @($parsedPre)
        }}
    }}
    foreach ($appId in $preApps) {{
        Write-Host "[Sandbox] Pre-installing '$appId' (non-editable) from Git catalog..."
        if ($NoRegisterOs) {{
            & $SproutCmd install $appId --from-catalog $RemoteGitRepo --json | Out-Null
        }} else {{
            & $SproutCmd install $appId --from-catalog $RemoteGitRepo --shortcut --json | Out-Null
        }}
        $summary.installedApps += $appId
    }}

    if ($Mode -eq 'noninteractive') {{
        if ($CustomNonInteractiveCmd) {{
            Write-Host "[Sandbox] Running custom non-interactive command..."
            Invoke-Expression $CustomNonInteractiveCmd
            if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) {{
                throw "Non-interactive command exited with code $LASTEXITCODE"
            }}
        }} else {{
            Write-Host "[Sandbox] Running default non-interactive E2E lifecycle verification..."
            $catJson = & $SproutCmd catalog list --remote $RemoteGitRepo --json | Out-String
            $catData = ConvertFrom-Json -InputObject $catJson
            $apps = @($catData.apps)
            $summary.catalogAppCount = $apps.Count
            if ($apps.Count -gt 0) {{
                $firstId = $apps[0].appId
                Write-Host "[Sandbox] Installing '$firstId' from Git catalog..."
                & $SproutCmd install $firstId --from-catalog $RemoteGitRepo --json | Out-Null
                $instJson = & $SproutCmd catalog list --installed --json | Out-String
                $instData = ConvertFrom-Json -InputObject $instJson
                $summary.installedApps = @($instData.apps | ForEach-Object {{ $_.appId }})
                Write-Host "[Sandbox] Cleaning up '$firstId'..."
                & $SproutCmd cleanup app $firstId --json | Out-Null
                $summary.verifiedAppId = $firstId
            }}
        }}
        $summary.standaloneDir = $siData.install_dir
        $summary.standalonePython = $StandalonePy
        $summary.launcher = $SproutCmd
        $summary.success = $true
        $summary.finishedAt = (Get-Date).ToString('o')
        $summary | ConvertTo-Json -Depth 6 | Set-Content -Path $ResultFile -Encoding UTF8
        Write-Host "[Sandbox] Non-interactive verification succeeded -> $ResultFile"
    }} else {{
        $summary.standaloneDir = $siData.install_dir
        $summary.standalonePython = $StandalonePy
        $summary.launcher = $SproutCmd
        $summary.success = $true
        $summary.finishedAt = (Get-Date).ToString('o')
        $summary | ConvertTo-Json -Depth 6 | Set-Content -Path $ResultFile -Encoding UTF8
        if ($UiMode -eq 'desktop') {{
            Write-Host "[Sandbox] Launching AuraSprout Desktop Hub..."
            Start-Process -FilePath $SproutCmd -ArgumentList 'desktop'
        }} elseif ($UiMode -eq 'web') {{
            $TokenFile = Join-Path $OutputDir 'ui_session.json'
            Write-Host "[Sandbox] Starting AuraSprout Web UI..."
            Start-Process -FilePath $SproutCmd -ArgumentList @('ui', '--token-file', $TokenFile) -WindowStyle Minimized
            for ($i = 0; $i -lt 30; $i++) {{
                if (Test-Path $TokenFile) {{ break }}
                Start-Sleep -Milliseconds 300
            }}
            if (Test-Path $TokenFile) {{
                $uiMeta = ConvertFrom-Json -InputObject (Get-Content -Path $TokenFile -Raw)
                if ($uiMeta.url) {{
                    Start-Process $uiMeta.url
                }}
            }}
        }}
    }}
    $exitSuccess = $true
}} catch {{
    $summary.success = $false
    $summary.error = $_.Exception.Message
    $summary.finishedAt = (Get-Date).ToString('o')
    $summary | ConvertTo-Json -Depth 6 | Set-Content -Path $ResultFile -Encoding UTF8
    Write-Error $_
}} finally {{
    Stop-Transcript | Out-Null
}}
if (-not $exitSuccess -and $Mode -eq 'noninteractive') {{
    exit 1
}}
"""


class SandboxSpawner:
    """Stages host bootstrap assets and spawns isolated interactive or non-interactive Windows Sandboxes."""

    def __init__(
        self,
        catalog_host: DemoCatalogHost,
        *,
        sandbox_exe: Optional[Path] = None,
    ) -> None:
        self.host = catalog_host
        self.sandbox_exe = (
            Path(sandbox_exe).resolve()
            if sandbox_exe is not None
            else Path(os.environ.get("WINDIR", r"C:\Windows")) / "System32" / "WindowsSandbox.exe"
        )
        self.bootstrap_src_dir = self.host.bootstrap_cache_dir / "src"
        self.bootstrap_installers_dir = self.host.bootstrap_cache_dir / "cache"
        self.bootstrap_wheelhouse_dir = self.host.bootstrap_cache_dir / "wheelhouse"

    @staticmethod
    def _copy_clean_repo(src: Path, dst: Path) -> None:
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        ignore = shutil.ignore_patterns(
            ".git",
            ".github",
            ".venv",
            "venv",
            ".bootstrapped_python",
            ".python*",
            ".ruff_cache",
            ".mypy_cache",
            "__pycache__",
            "*.pyc",
            "*.pyo",
            "*.egg-info",
            "dist",
            "build",
            ".pytest_cache",
            "demo_sandbox",
        )
        shutil.copytree(src, dst, ignore=ignore)

    def stage_runtime_sources(
        self,
        *,
        aurasprout_source: Optional[Path] = None,
        auraseed_source: Optional[Path] = None,
    ) -> Dict[str, Optional[str]]:
        """Copy clean `aurasprout` and `auraseed` source trees into read-only `bootstrap_cache/src`."""
        detected = _detect_auracore_sources()
        sprout_src = (
            Path(aurasprout_source).resolve() if aurasprout_source else detected["aurasprout"]
        )
        seed_src = Path(auraseed_source).resolve() if auraseed_source else detected["auraseed"]
        self.bootstrap_src_dir.mkdir(parents=True, exist_ok=True)
        self.bootstrap_installers_dir.mkdir(parents=True, exist_ok=True)

        staged: Dict[str, Optional[str]] = {"aurasprout": None, "auraseed": None}
        if sprout_src and sprout_src.is_dir():
            dst = self.bootstrap_src_dir / "aurasprout"
            self._copy_clean_repo(sprout_src, dst)
            staged["aurasprout"] = str(dst)
        if seed_src and seed_src.is_dir():
            dst = self.bootstrap_src_dir / "auraseed"
            self._copy_clean_repo(seed_src, dst)
            staged["auraseed"] = str(dst)
        return staged

    @staticmethod
    def _new_instance_id() -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        return f"sbx-{stamp}-{uuid.uuid4().hex[:6]}"

    def prepare_instance(self, spec: Optional[SandboxLaunchSpec] = None) -> SandboxInstanceRecord:
        """Create per-instance staging, `bootstrap.ps1`, `instance.json`, and `<id>.wsb`."""
        if not self.host.is_initialized():
            self.host.init_catalog()

        resolved_spec = spec or SandboxLaunchSpec(instance_id=self._new_instance_id())
        safe_id = validate_identifier(resolved_spec.instance_id, "instance_id")
        resolved_spec.instance_id = safe_id
        resolved_spec.branch = resolved_spec.branch or self.host.branch

        self.stage_runtime_sources(
            aurasprout_source=resolved_spec.aurasprout_source,
            auraseed_source=resolved_spec.auraseed_source,
        )

        inst_root = self.host.instances_dir / safe_id
        inst_stage = inst_root / "stage"
        inst_output = inst_root / "output"
        inst_stage.mkdir(parents=True, exist_ok=True)
        inst_output.mkdir(parents=True, exist_ok=True)

        bootstrap_ps1 = inst_stage / "bootstrap.ps1"
        bootstrap_ps1.write_text(build_bootstrap_ps1(resolved_spec), encoding="utf-8")

        if resolved_spec.install_method == "zip":
            from aurasprout.installer.bundle import build_native_installer_zip

            sprout_staged = self.bootstrap_src_dir / "aurasprout"
            seed_staged = self.bootstrap_src_dir / "auraseed"
            if sprout_staged.is_dir() and seed_staged.is_dir():
                build_native_installer_zip(inst_stage, sprout_staged, seed_staged)

        mapped: List[MappedFolderSpec] = [
            MappedFolderSpec(
                host_folder=self.host.remote_repo_dir,
                sandbox_folder=SANDBOX_REMOTE_GIT_DIR,
                read_only=True,
            ),
            MappedFolderSpec(
                host_folder=self.host.bootstrap_cache_dir,
                sandbox_folder=SANDBOX_BOOTSTRAP_DIR,
                read_only=True,
            ),
            MappedFolderSpec(
                host_folder=inst_stage,
                sandbox_folder=SANDBOX_INSTANCE_DIR,
                read_only=True,
            ),
            MappedFolderSpec(
                host_folder=inst_output,
                sandbox_folder=SANDBOX_OUTPUT_DIR,
                read_only=False,
            ),
            *resolved_spec.extra_mapped_folders,
        ]
        if resolved_spec.wheelhouse_dir and Path(resolved_spec.wheelhouse_dir).is_dir():
            # Ensure extra wheelhouse maps cleanly if user passed one outside bootstrap_cache_dir
            ext_wh = Path(resolved_spec.wheelhouse_dir).resolve()
            if ext_wh != self.bootstrap_wheelhouse_dir.resolve():
                self.bootstrap_wheelhouse_dir.mkdir(parents=True, exist_ok=True)
                for whl in ext_wh.glob("*.whl"):
                    shutil.copy2(whl, self.bootstrap_wheelhouse_dir / whl.name)

        logon_cmd = (
            "powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass "
            f"-File {SANDBOX_INSTANCE_DIR}\\bootstrap.ps1"
        )
        wsb_xml = generate_wsb_xml(
            mapped,
            logon_cmd,
            networking=resolved_spec.networking,
            vgpu=resolved_spec.vgpu,
            memory_mb=resolved_spec.memory_mb,
        )
        wsb_path = inst_root / f"{safe_id}.wsb"
        wsb_path.write_text(wsb_xml, encoding="utf-8")

        record = SandboxInstanceRecord(
            instance_id=safe_id,
            created_at=_now_iso(),
            mode=resolved_spec.mode,
            ui_mode=resolved_spec.ui_mode,
            networking=resolved_spec.networking,
            memory_mb=resolved_spec.memory_mb,
            wsb_path=str(wsb_path),
            bootstrap_script=str(bootstrap_ps1),
            instance_dir=str(inst_root),
            output_dir=str(inst_output),
            result_file=str(inst_output / "result.json"),
            log_file=str(inst_output / "bootstrap.log"),
            remote_repo=str(self.host.remote_repo_dir),
            dry_run=False,
            pid=None,
        )
        (inst_root / "instance.json").write_text(
            json.dumps(record.to_dict(), indent=2), encoding="utf-8"
        )
        return record

    def spawn(
        self,
        spec: Optional[SandboxLaunchSpec] = None,
        *,
        dry_run: bool = False,
        launcher: Optional[Callable[[Path], int]] = None,
    ) -> SandboxInstanceRecord:
        """Prepare a unique Sandbox instance and spawn `WindowsSandbox.exe` (unless *dry_run* is True)."""
        record = self.prepare_instance(spec)
        record.dry_run = bool(dry_run)

        if not dry_run:
            if launcher is not None:
                record.pid = launcher(Path(record.wsb_path))
            else:
                if platform.system().lower() != "windows" or not self.sandbox_exe.is_file():
                    raise FileNotFoundError(
                        f"Windows Sandbox executable not available at {self.sandbox_exe}"
                    )
                proc = subprocess.Popen(
                    [str(self.sandbox_exe), record.wsb_path],
                    shell=False,
                )
                record.pid = proc.pid

        inst_meta = Path(record.instance_dir) / "instance.json"
        inst_meta.write_text(json.dumps(record.to_dict(), indent=2), encoding="utf-8")
        return record

    def list_instances(self) -> List[Dict[str, Any]]:
        """List all prepared/spawned sandbox instances along with any completion `result.json`."""
        if not self.host.instances_dir.is_dir():
            return []
        items: List[Dict[str, Any]] = []
        for child in sorted(self.host.instances_dir.iterdir(), reverse=True):
            meta_file = child / "instance.json"
            if not child.is_dir() or not meta_file.is_file():
                continue
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            res_file = Path(str(meta.get("result_file", child / "output" / "result.json")))
            result_data: Optional[Dict[str, Any]] = None
            if res_file.is_file():
                try:
                    result_data = json.loads(res_file.read_text(encoding="utf-8-sig"))
                except (OSError, json.JSONDecodeError):
                    pass
            state = "prepared" if meta.get("dry_run") else "launched"
            if result_data is not None:
                state = "passed" if result_data.get("success") else "failed"
            items.append({**meta, "state": state, "result": result_data})
        return items
