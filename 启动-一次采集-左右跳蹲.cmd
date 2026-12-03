@echo off
setlocal
cd /d "%~dp0"

rem Keep this file ASCII-only: cmd.exe mis-parses UTF-8 Chinese in .cmd files.
rem Chinese guidance is printed by lr_guide.py / segment_capture.py / lane_compare.py.

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3 not found in PATH. Install it and check "Add to PATH".
  pause
  exit /b 1
)

for /f "delims=" %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set "STAMP=%%i"
set "OUT=data\mixed-%STAMP%"
set "JD=data\jumpduck_battery\alt-%STAMP%"

echo.
echo   ================================================================
echo    ONE-SHOT CAPTURE - browser screen + countdown + voice
echo      big page opens automatically at http://127.0.0.1:8770
echo.
echo      close the dual-radar game window first (it holds COM3)
echo      stand about 1.0 m away, on the usual center line
echo      keep ~0.3 m free on both sides for the lane steps
echo.
echo      sequence L R J D repeating x10 each (40 moves, about 8 min)
echo      the screen and the voice tell you exactly what to do next
echo      left/right = big step sideways, then stand still
echo      jump/duck  = 3 slow reps in 3 s, then stand still
echo   ================================================================
echo.

python radar-pointcloud\lr_guide.py --port COM3 --board 1t2r --distances 1.0 --actions left,right,jump,duck --reps 10 --interleave --stride 0.3 --move 3.0 --auto --lead 30 --no-compare --exclude-az -90,-45 --outdir "%OUT%" --web-port 8770

if not exist "%OUT%\*.labels.jsonl" (
  echo.
  echo [ERROR] no labels captured. Is COM3 free and the radar powered on?
  pause
  exit /b 1
)

echo.
echo   [1/2] lane: rule vs ML on this batch, sweeping thresholds...
echo.
python tools\lane_compare.py --dir "%OUT%" --sweep

echo.
echo   [2/2] jump/duck: converting bin to frames.npz and retraining...
echo.
python tools\bin_to_jd.py --dir "%OUT%" --out "%JD%"
if errorlevel 1 (
  echo [WARN] conversion failed, skip jump/duck training.
  pause
  exit /b 1
)
if exist ".deepworks\tmp\jd_feat_cache.npz" del /q ".deepworks\tmp\jd_feat_cache.npz"
python tools\train_jumpduck_1t2r.py

echo.
echo   ================================================================
echo    Done.
echo      lane report : outputs\lane-eval\lane-compare-*.md
echo      jd session  : %JD%
echo    Re-run later without recapturing:
echo      python tools\lane_compare.py --sweep
echo      python tools\train_jumpduck_1t2r.py
echo   ================================================================
echo.
pause
