@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo [1/6] disable scheduled task campus-net-keepalive ...
schtasks /Change /TN "campus-net-keepalive" /DISABLE >nul 2>&1
if errorlevel 1 (echo     [WARN] task not found or access denied) else (echo     [OK] disabled)

echo [2/6] remove logon autostart (campus-net-fixproxy.lnk) ...
del /q "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\campus-net-fixproxy.lnk" >nul 2>&1
echo     [OK]

echo [3/6] kill autologin processes ...
powershell.exe -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'autologin\.py' } | ForEach-Object { taskkill /PID $_.ProcessId /T /F | Out-Null }" >nul 2>&1
echo     [OK]

echo [4/6] remove watch.lock ...
del /q "%~dp0watch.lock" >nul 2>&1
echo     [OK]

echo [5/6] verify ...
powershell.exe -NoProfile -Command "$t=Get-ScheduledTask -TaskName 'campus-net-keepalive' -ErrorAction SilentlyContinue; if($t){'     task state = ' + $t.State}; $p=Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'autologin\.py' }; if($p){'     still running: ' + ($p.ProcessId -join ',')}else{'     no autologin process'}; if(Test-Path (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup\campus-net-fixproxy.lnk')){'     autostart still there'}else{'     autostart removed'}"

echo.
echo [6/6] done. Auto-check is OFF; nothing will switch your WiFi or touch the proxy.
echo Turn it back on: schtasks /Change /TN "campus-net-keepalive" /ENABLE
echo (and re-create the logon shortcut by running install.ps1)
echo.
pause
