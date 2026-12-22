@echo off
setlocal
pushd "%~dp0.."
set "PY=%CD%\.venv\Scripts\python.exe"
if exist "runtime\.venv\Scripts\python.exe" set "PY=%CD%\runtime\.venv\Scripts\python.exe"
if exist "python\python.exe" set "PY=%CD%\python\python.exe"
if not exist "%PY%" (
  if /i "%~1"=="join" goto guest
  echo Complete setup.py and uv sync --frozen in runtime first.
  goto done
)
if /i "%~1"=="server" goto server
"%PY%" -B -X utf8 "%~dp0battle-connect.py" %1 %2
goto done
:guest
where uv.exe >nul 2>&1
if errorlevel 1 (
  echo Install uv from https://docs.astral.sh/uv/ then reopen Battle-Join.cmd.
  goto done
)
uv run --no-project --script "%~dp0battle-connect.py" join %2
goto done
:server
set "DW_RELAY_STATE=%~dp0battle-state.json"
if exist "runtime\launch_windows.py" cd runtime
if not exist "launch_windows.py" (
  echo Run setup.py first.
  goto done
)
findstr /C:"viewer=None" "game_sync_server\entralinked\network\matchmaking\addresses.py" >nul
if errorlevel 1 (
  echo Update your server with tools\apply-source.py before hosting.
  goto done
)
"%PY%" -B -X utf8 launch_windows.py
:done
popd
pause
