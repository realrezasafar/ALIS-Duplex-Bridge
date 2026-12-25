@echo off
rem ALIS ^| Reza Safarzadeh Fallahhesar ^| helloalis.com
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 (
  py -3 -c "import sys; raise SystemExit(not sys.version_info >= (3,10))" >nul 2>nul
  if not errorlevel 1 (
    py -3 agent_control.py %*
    exit /b
  )
)
where python >nul 2>nul
if not errorlevel 1 (
  python -c "import sys; raise SystemExit(not sys.version_info >= (3,10))" >nul 2>nul
  if not errorlevel 1 (
    python agent_control.py %*
    exit /b
  )
)
echo Python 3.10 or newer is required. Install it from https://www.python.org/downloads/ and reopen this launcher.
pause
exit /b 1
