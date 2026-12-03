@echo off
setlocal
cd /d "%~dp0"

rem Keep this file ASCII-only: cmd.exe mis-parses UTF-8 Chinese in .cmd files.
rem All Chinese guidance is printed by lr_guide.py / lane_compare.py.

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3 not found in PATH. Install it and check "Add to PATH".
  pause
  exit /b 1
)

for /f "delims=" %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set "STAMP=%%i"
set "OUT=data\lane-cmp-%STAMP%"

echo.
echo   ============================================================
echo    Lane capture - browser guide opens automatically
echo    IMPORTANT: close the dual-radar game window first (it holds COM3)
echo      stand about 1.0 m away, on the usual center line
echo      LEFT step / RIGHT step, 6 reps each, about 2.5 min
echo    Output: %OUT%
echo   ============================================================
echo.

python radar-pointcloud\lr_guide.py --port COM3 --board 1t2r --distances 1.0 --actions left,right --reps 6 --stride 0.3 --auto --lead 30 --exclude-az -90,-45 --outdir "%OUT%"

if errorlevel 1 (
  echo.
  echo [ERROR] capture did not finish. Nothing to compare.
  pause
  exit /b 1
)

echo.
if not exist "%OUT%\*.labels.jsonl" (
  echo.
  echo [ERROR] capture produced no labels. Is COM3 free and the radar on?
  pause
  exit /b 1
)

echo   Comparing rule vs ML on the new batch, sweeping thresholds...
echo.

python tools\lane_compare.py --dir "%OUT%" --sweep

echo.
echo   Done. Report is under outputs\lane-eval\
echo   Tip: pool several batches with
echo        python tools\lane_compare.py --sweep
echo.
pause
