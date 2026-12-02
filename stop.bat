@echo off
setlocal
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\manage.ps1" -Action Stop
if errorlevel 1 (
    echo.
    echo Stop failed. Press any key to close this window.
    pause >nul
    exit /b 1
)
echo.
timeout /t 2 /nobreak >nul
endlocal
