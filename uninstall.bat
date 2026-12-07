@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
if /I "%~1"=="--yes" goto :RunUninstall
if /I "%~1"=="-y" goto :RunUninstall
echo This will uninstall AuraSprout and clean up its user-space installation and OS entries.
set /p "CONFIRM=Continue? [y/N]: "
if /I not "%CONFIRM%"=="y" if /I not "%CONFIRM%"=="yes" (
    echo Cancelled.
    exit /b 0
)
:RunUninstall
powershell -NoProfile -ExecutionPolicy Bypass -File "%SCRIPT_DIR%uninstall.ps1" -Yes %*
exit /b %ERRORLEVEL%

