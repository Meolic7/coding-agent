@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\harness.exe" goto setup
".venv\Scripts\python.exe" -I -c "import webview" >nul 2>&1
if not errorlevel 1 goto launch
:setup
set "desktop_uv=uv.exe"
if exist "%USERPROFILE%\.local\bin\uv.exe" set "desktop_uv=%USERPROFILE%\.local\bin\uv.exe"
set "UV_PROJECT_ENVIRONMENT=%CD%\.venv"
"%desktop_uv%" sync --locked --no-dev --inexact
if errorlevel 1 goto failed
:launch
start "" ".venv\Scripts\pythonw.exe" -I -X utf8 "scripts\deepseek_desktop.py"
exit /b
:failed
echo Could not set up the desktop app. Check uv and the network, then retry.
pause
exit /b 1
