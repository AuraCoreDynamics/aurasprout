param(
    [switch]$Yes,
    [switch]$KeepApps
)

$ErrorActionPreference = "Stop"

if (-not $Yes) {
    $resp = Read-Host "Uninstall AuraSprout and clean up user-space state? [y/N]"
    if ($resp -notmatch "^(y|yes)$") {
        Write-Host "Cancelled."
        exit 0
    }
}

$LauncherPs1 = Join-Path $PSScriptRoot "aurasprout.ps1"
if (-not (Test-Path $LauncherPs1)) {
    Write-Error "[AuraSprout Uninstaller] Could not locate aurasprout.ps1 in $PSScriptRoot"
    exit 1
}

$uargs = @("self-uninstall", "--yes")
if ($KeepApps) {
    $uargs += "--keep-apps"
}

& $LauncherPs1 @uargs
exit $LASTEXITCODE

