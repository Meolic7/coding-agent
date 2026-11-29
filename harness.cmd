@echo off
setlocal DisableDelayedExpansion
set "project=%~dp0"
call "%project%scripts\windows_env.cmd"
if errorlevel 1 exit /b 1
rem Include Docker Desktop even in terminals opened before it was installed.
if exist "%LOCALAPPDATA%\Programs\DockerDesktop\resources\bin\docker.exe" set "PATH=%PATH%;%LOCALAPPDATA%\Programs\DockerDesktop\resources\bin"
if exist "%ProgramFiles%\Docker\Docker\resources\bin\docker.exe" set "PATH=%PATH%;%ProgramFiles%\Docker\Docker\resources\bin"
"%project%.venv\Scripts\python.exe" -I -X utf8 -m coding_harness %*
exit /b %errorlevel%
