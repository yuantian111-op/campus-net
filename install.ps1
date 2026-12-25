# 校园网自动登录 —— 安装
#   · 桌面「一键连接」：手动触发时才连校园网
#   · 计划任务：每分钟自查（清死代理、校园网掉线时补认证），绝不切换 WiFi
#   · 启动文件夹：登录后连跑 4 轮自查（约 80 秒后自动退出，不留进程）
# 用 -ExecutionPolicy Bypass 运行；直接双击「安装快捷方式.bat」也行。
$ErrorActionPreference = 'Stop'

$base = Split-Path -Parent $MyInvocation.MyCommand.Path
Write-Host "安装目录：$base"

# ---- 1. 桌面：一键连接 ----
$ws = New-Object -ComObject WScript.Shell
$desktop = [Environment]::GetFolderPath('Desktop')
$lnk = Join-Path $desktop '校园网一键连接.lnk'
$s = $ws.CreateShortcut($lnk)
$s.TargetPath = Join-Path $base '一键连接.bat'
$s.WorkingDirectory = $base
$s.Description = '连接 zzuli-student 并自动完成校园网认证'
$s.IconLocation = "$env:SystemRoot\System32\shell32.dll,14"
$s.Save()
Write-Host "已创建：$lnk"

# ---- 2. 计划任务：每分钟自查一次 ----
$vbs = Join-Path $base 'tools\keepalive.vbs'
if (-not (Test-Path $vbs)) { throw "缺少 tools\keepalive.vbs" }
$tr = 'wscript.exe //nologo "' + $vbs + '"'
schtasks /Create /TN 'campus-net-keepalive' /TR $tr /SC MINUTE /MO 1 /F | Out-Null
if ($LASTEXITCODE -ne 0) { throw "创建计划任务失败（退出码 $LASTEXITCODE）" }
# schtasks 默认「电池供电时不启动/拔电就停」，笔记本必须显式改掉
if (Get-Command -Name New-ScheduledTaskSettingsSet -ErrorAction SilentlyContinue) {
    $tset = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
        -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
    Set-ScheduledTask -TaskName 'campus-net-keepalive' -Settings $tset | Out-Null
}
Write-Host "已注册计划任务：campus-net-keepalive（每分钟一次；只补认证、只清死代理；电池供电也运行）"

# ---- 3. 开机：登录后连跑 4 轮自查，约 80 秒后自动退出 ----
$guard = Join-Path $base 'tools\boot-guard.vbs'
if (Test-Path $guard) {
    $startup = [Environment]::GetFolderPath('Startup')
    $guardLnk = Join-Path $startup 'campus-net-fixproxy.lnk'
    $g = $ws.CreateShortcut($guardLnk)
    $g.TargetPath = 'wscript.exe'
    $g.Arguments = '//nologo "' + $guard + '"'
    $g.WorkingDirectory = $base
    $g.WindowStyle = 7
    $g.Description = '开机后清掉失效的系统代理（80 秒后退出）'
    $g.Save()
    Write-Host "已创建开机自查：$guardLnk"
}

# ---- 4. 清掉旧版的开机常驻快捷方式 ----
$old = Join-Path ([Environment]::GetFolderPath('Startup')) '校园网自动登录(常驻).lnk'
if (Test-Path $old) {
    Remove-Item $old -Force
    Write-Host "已移除旧版开机常驻快捷方式：$old"
}

Write-Host ""
Write-Host "装好了。" -ForegroundColor Green
Write-Host "  · 桌面「校园网一键连接」—— 想上网了点一下（有网时它什么都不做）"
Write-Host "  · 每分钟自查：有网就什么都不做；连着校园网但没认证才补认证；"
Write-Host "    发现系统代理指向一个没人监听的本地端口（浏览器全线报错）会自动关掉"
Write-Host "  · 绝不切换 WiFi，绝不连别的 SSID"
Write-Host "  · 日志 logs\keepalive.log；想彻底关掉：双击「停止常驻.bat」"
Write-Host ""
Write-Host "注意：第一次用之前，先把 config.json 里的账号密码填上。"
