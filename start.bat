@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\manage.ps1" -Action Start
if errorlevel 1 (
    echo.
    echo Start failed. Press any key to close this window.
    pause >nul
    exit /b 1
)
endlocal
