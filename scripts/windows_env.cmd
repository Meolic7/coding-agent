@echo off
setlocal DisableDelayedExpansion
pushd "%~dp0.." || exit /b 1
set "UV_PROJECT_ENVIRONMENT=%CD%\.venv"
set "desktop_uv=%USERPROFILE%\.local\bin\uv.exe"
if exist "%desktop_uv%" goto sync
set "desktop_uv=uv.exe"
where.exe uv.exe >nul 2>&1 && goto sync
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -I -c "import coding_harness.cli.main, webview, pypdfium2, PIL, numpy, onnxruntime, tokenizers" >nul 2>&1 && exit /b 0
)
echo Preparing uv for this Windows user. The first launch requires internet access.
winget install --id astral-sh.uv --exact --source winget --scope user
if errorlevel 1 goto unavailable
set "desktop_uv=%LOCALAPPDATA%\Microsoft\WinGet\Links\uv.exe"
if exist "%desktop_uv%" goto sync
set "desktop_uv=uv.exe"
where.exe uv.exe >nul 2>&1 || goto unavailable
:sync
"%desktop_uv%" sync --locked --no-dev --inexact --quiet
exit /b %errorlevel%
:unavailable
echo Install uv with "winget install --id astral-sh.uv --exact", then reopen the launcher. 1>&2
exit /b 1
