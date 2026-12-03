@echo off
setlocal
cd /d "%~dp0"

rem Keep this file ASCII-only: cmd.exe mis-parses UTF-8 Chinese in .cmd files.
rem All Chinese guidance is printed by tools\lane_wizard.py and the browser page.

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3 not found in PATH. Install it and check "Add to PATH".
  pause
  exit /b 1
)

python tools\lane_wizard.py --port COM3 --save-center
set "RC=%ERRORLEVEL%"
echo.

if "%RC%"=="0" goto wiz_pass
if "%RC%"=="1" goto wiz_fail
if "%RC%"=="3" goto wiz_busy
echo [ERROR] Could not start. Is COM3 free? Is the board plugged in?
goto wiz_end

:wiz_pass
echo [PASS] Placement OK. You can re-capture now.
goto wiz_end

:wiz_fail
echo [FAIL] Placement not OK. Follow the screen advice, then rerun.
goto wiz_end

:wiz_busy
echo [BUSY] Port 8772 is already in use. Close the old wizard window first.

:wiz_end
echo.
pause
