@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
call "%~dp0scripts\windows_env.cmd"
if errorlevel 1 goto failed
start "" ".venv\Scripts\pythonw.exe" -I -X utf8 "scripts\coding_agent_desktop.py"
exit /b
:failed
echo Could not set up the desktop app. Check uv and the network, then retry.
pause
exit /b 1
