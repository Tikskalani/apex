@echo off
rem  One-time setup for APEX on Windows. Double-click this file.
rem  It makes APEX's own Python environment in this folder, installs what it needs,
rem  puts "APEX" and "Stop APEX" on your Desktop, and opens APEX.
rem  Nothing is installed outside this folder. Safe to run again.
setlocal
cd /d "%~dp0"
title Install APEX

set "PY="
py -3.12 -c "import sys" >nul 2>&1 && set "PY=py -3.12"
if not defined PY py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY (
  echo.
  echo  APEX needs Python 3.12. Install it from https://www.python.org/downloads/
  echo  ^(tick "Add python.exe to PATH"^), then double-click this file again.
  echo.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo  [1/3] Creating APEX's Python environment...
  %PY% -m venv .venv || goto :failed
)
echo  [2/3] Installing what APEX needs ^(about a minute the first time^)...
".venv\Scripts\python.exe" -m pip install --quiet --disable-pip-version-check -r requirements.txt "playwright==1.52.0" || goto :failed
echo  [3/3] Creating the Desktop shortcuts...
".venv\Scripts\python.exe" launch_apex.pyw --install-shortcuts || goto :failed

echo.
echo  Done. "APEX" is on your Desktop: double-click it any time.
echo  Opening APEX now...
start "" ".venv\Scripts\pythonw.exe" launch_apex.pyw
timeout /t 4 >nul
exit /b 0

:failed
echo.
echo  Setup stopped with an error ^(see above^). Nothing outside this folder was changed.
pause
exit /b 1
