@echo off
chcp 65001 >nul
setlocal
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"

set "PY="
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not defined PY for /f "delims=" %%P in ('where python 2^>nul') do if not defined PY set "PY=%%P"

if not defined PY (
    echo [ERROR] Python 3 not found.
    echo Please install Python 3, or edit this file and set PY manually.
    pause
    exit /b 1
)

echo Running: "%PY%" recover.py
echo.
"%PY%" recover.py
set "RC=%ERRORLEVEL%"
echo.
echo ================= exit code = %RC% =================

rem 无论如何都停住，别让窗口一闪就没
pause
