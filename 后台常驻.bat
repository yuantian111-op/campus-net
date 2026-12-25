@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
echo.
echo [campus-net] check once: only acts when there is NO network at all.
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0tools\keepalive.ps1"
echo.
echo --- last lines of logs\keepalive.log ---
powershell.exe -NoProfile -Command "Get-Content '%~dp0logs\keepalive.log' -Tail 6 -Encoding UTF8" 2>nul
echo.
pause
