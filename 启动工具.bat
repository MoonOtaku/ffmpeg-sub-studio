@echo off
cd /d "%~dp0"
set "PY="
if exist "..\jav-sub\.venv\Scripts\python.exe" set "PY=..\jav-sub\.venv\Scripts\python.exe"
if "%PY%"=="" (
  for /d %%D in ("..\jav-sub\.python\cpython-*") do (
    if exist "%%D\python.exe" set "PY=%%D\python.exe"
  )
)
if "%PY%"=="" set "PY=python"
echo Starting FFmpeg Sub Studio...
"%PY%" server.py
pause