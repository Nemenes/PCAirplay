@echo off
setlocal
cd /d "%~dp0"

echo Starting Portable AirPlay build...
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Build-Airplay-Portable.ps1"

if errorlevel 1 (
    echo.
    echo Build failed. Review the error messages above.
) else (
    echo.
    echo Build script finished.
)

pause
endlocal
