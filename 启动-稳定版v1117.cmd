@echo off
title Stable v-1117-verified
cd /d "%~dp0backup\v-1117-verified-20261203"

if not exist "tools\dual_radar_manager.py" (
  echo.
  echo [ERROR] Backup folder not found:
  echo         backup\v-1117-verified-20261203
  echo.
  echo Restore it from the external backup, or see:
  echo         docs\stable-1117-verified-20261203.md
  echo.
  pause
  exit /b 1
)

echo ============================================================
echo   Stable v-1117-verified   (field-confirmed 2026-12-03)
echo   jump/duck: accurate    left/right: usable
echo   COM3=lr  COM6=ud  lr_flip=on
echo ============================================================
echo.
echo   Browser will open:
echo     http://127.0.0.1:8778/radar-connect-dual.html
echo.
echo   Stand still for the first 3 seconds after start (zero lock).
echo   Stop: Ctrl+C, or close this window.
echo.
echo   Do NOT open another radar launcher at the same time.
echo.

python tools\dual_radar_manager.py

if errorlevel 1 (
  echo.
  echo [START FAILED] Screenshot the error above for troubleshooting.
  pause
)
