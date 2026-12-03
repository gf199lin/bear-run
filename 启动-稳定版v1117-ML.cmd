@echo off
title v1117 + ML switch (DEV)
cd /d "%~dp0work\v1117-ml"

if not exist "tools\dual_radar_manager.py" (
  echo.
  echo [ERROR] Development copy not found: work\v1117-ml
  echo Recreate it from: backup\v-1117-verified-20261203
  echo.
  pause
  exit /b 1
)

echo ============================================================
echo   v1117 + ML switch   (DEVELOPMENT COPY)
echo.
echo   default judge : threshold (thr)
echo   switch        : bottom-right button "Judge", or press M
echo ============================================================
echo.
echo   Browser: http://127.0.0.1:8778/radar-connect-dual.html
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
