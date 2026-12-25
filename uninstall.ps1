# 校园网自动登录 —— 卸载（删计划任务 + 删快捷方式 + 停掉残留进程）
$ErrorActionPreference = 'Continue'

$base = Split-Path -Parent $MyInvocation.MyCommand.Path

# ---- 1. 删计划任务 ----
schtasks /Delete /TN 'campus-net-keepalive' /F 2>$null | Out-Null
Write-Host "已删除计划任务：campus-net-keepalive"

# ---- 2. 停掉残留进程 ----
$killed = @()
Get-CimInstance Win32_Process |
    Where-Object { $_.CommandLine -match 'autologin\.py' } |
    ForEach-Object { $killed += $_.ProcessId; & taskkill /PID $_.ProcessId /T /F 2>$null | Out-Null }
if ($killed.Count -gt 0) { Write-Host ("已结束进程：" + ($killed -join ', ')) } else { Write-Host "没有在跑的 autologin 进程" }
Remove-Item (Join-Path $base 'watch.lock') -Force -ErrorAction SilentlyContinue

# ---- 3. 删快捷方式 ----
$targets = @(
    (Join-Path ([Environment]::GetFolderPath('Desktop')) '校园网一键连接.lnk'),
    (Join-Path ([Environment]::GetFolderPath('Startup')) '校园网自动登录(常驻).lnk'),
    (Join-Path ([Environment]::GetFolderPath('Startup')) 'campus-net-fixproxy.lnk')
)
foreach ($t in $targets) {
    if (Test-Path $t) { Remove-Item $t -Force; Write-Host "已删除：$t" }
    else { Write-Host "（本来就没有）：$t" }
}

Write-Host ""
Write-Host "卸载完成。脚本文件本身还在 $base，想彻底删掉直接删这个文件夹。" -ForegroundColor Green
