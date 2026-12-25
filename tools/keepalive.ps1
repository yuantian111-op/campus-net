# campus-net keepalive —— 只补认证，绝不切换 WiFi
# 由计划任务 campus-net-keepalive 每分钟拉起一次，跑完就退出（不常驻、不留后台进程）。
#
# 硬规则（按用户要求）：
#   · 绝不主动切换 WiFi、绝不连接别的 SSID、绝不把你从热点上踢下来。
#   · 只有一种情况会动手认证：你现在就连着校园网（SSID = config.ssid）而且上不了网。
#   · 有网（热点 / 有线 / 已认证校园网任一路）→ 立刻退出。
#   · 附加自愈：系统代理指向本机某个端口、但那个端口没人监听时（浏览器会全线
#     ERR_PROXY_CONNECTION_FAILED），连续两次确认后自动把代理关掉。
#
# 不做别的事：不改 hosts / 网卡设置，不切 WiFi，不碰凭据。

param(
  [switch]$CheckOnly   # 只看现在算什么状态，不动作
)

$ErrorActionPreference = 'SilentlyContinue'
$Root = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path (Join-Path $Root 'autologin.py'))) { $Root = $PSScriptRoot }
$LogDir = Join-Path $Root 'logs'
$LogFile = Join-Path $LogDir 'keepalive.log'
$StateFile = Join-Path $LogDir '.keepalive.state'
$CooldownFile = Join-Path $LogDir '.keepalive.last-try'
$DeadProxyFile = Join-Path $LogDir '.deadproxy.count'
$Lock = Join-Path $Root 'watch.lock'
$CfgPath = Join-Path $Root 'config.json'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null

function Write-Log([string]$Msg) {
  $line = ('[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Msg)
  Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

# Keep this script single-instance across scheduled, boot-guard, and manual checks.
$RunLockPath = Join-Path $LogDir '.keepalive.run.lock'
try {
  $RunLockStream = [IO.File]::Open($RunLockPath, [IO.FileMode]::OpenOrCreate,
    [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch {
  exit 0
}

# The exclusive handle is released automatically when the process exits.

if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt 524288)) {
  Move-Item $LogFile ($LogFile + '.1') -Force
}

# 同一个状态只记一次，避免每分钟刷屏
function Note-State([string]$State, [string]$Msg) {
  $old = ''
  if (Test-Path $StateFile) { $old = (Get-Content $StateFile -Raw).Trim() }
  if ($old -ne $State) {
    Set-Content -Path $StateFile -Value $State -Encoding UTF8
    if ($Msg) { Write-Log $Msg }
  }
}

# ---------- 读配置 ----------
$ssid = 'zzuli-student'
$autoFixProxy = $true
if (Test-Path $CfgPath) {
  try {
    $cfg = Get-Content $CfgPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.ssid) { $ssid = [string]$cfg.ssid }
    if ($null -ne $cfg.auto_fix_dead_proxy) { $autoFixProxy = [bool]$cfg.auto_fix_dead_proxy }
  } catch { Write-Log ('config.json 读不动：' + $_.Exception.Message) }
}

# ---------- 工具 ----------
function Find-Python {
  $dirs = @(
    (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313'),
    (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312'),
    (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python311'),
    'C:\Python312'
  )
  foreach ($d in $dirs) {
    $p = Join-Path $d 'python.exe'
    if (Test-Path $p) { return $p }
  }
  $c = Get-Command python.exe -ErrorAction SilentlyContinue
  if ($c) { return $c.Source }
  return $null
}

function Get-Ssid {
  $out = netsh wlan show interfaces 2>$null
  foreach ($line in $out) {
    if ($line -match '^\s*SSID\s*:\s*(\S.*?)\s*$') { return $Matches[1] }
  }
  return ''
}

function Test-PortalBody([string]$Body) {
  if (-not $Body) { return $false }
  return ($Body -match 'wlanuserip|eportal|acsetting|a79\.htm|dr\.com|上网登录页')
}

# 轻量 HTTP 请求（不走 Invoke-WebRequest，那个每次要 2~5 秒）
function Get-Http {
  param([string]$Url, [int]$TimeoutMs = 2500)
  try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 -bor [Net.SecurityProtocolType]::Tls11
  } catch { }
  try {
    $req = [Net.HttpWebRequest]::Create($Url)
    $req.Timeout = $TimeoutMs
    $req.ReadWriteTimeout = $TimeoutMs
    $req.AllowAutoRedirect = $false
    $req.UserAgent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
    $resp = $req.GetResponse()
    $code = [int]$resp.StatusCode
    $loc = [string]$resp.Headers['Location']
    $sr = New-Object IO.StreamReader($resp.GetResponseStream())
    $txt = $sr.ReadToEnd()
    $sr.Close(); $resp.Close()
    return @{ Status = $code; Body = $txt; Location = $loc }
  } catch [Net.WebException] {
    $resp = $_.Exception.Response
    if ($resp) { return @{ Status = [int]$resp.StatusCode; Body = ''; Location = [string]$resp.Headers['Location'] } }
    return $null
  } catch { return $null }
}

# 有网 = True。只用 HTTP 判据：TCP 能连不代表能上网（热点常替你把 DNS 连上）。
function Test-Internet {
  $r = Get-Http 'http://www.msftconnecttest.com/connecttest.txt' 2500
  if ($r -and $r.Status -eq 200 -and $r.Body -match 'Microsoft Connect Test') { return $true }
  foreach ($u in @('https://www.baidu.com/', 'https://www.qq.com/')) {
    $r2 = Get-Http $u 3000
    if ($r2 -and $r2.Status -eq 200 -and -not (Test-PortalBody $r2.Body)) { return $true }
  }
  return $false
}

# 死代理：ProxyEnable=1、指向本机 127.0.0.1:port，但那个端口没人监听
function Get-DeadProxy {
  $k = Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -ErrorAction SilentlyContinue
  if (-not $k -or $k.ProxyEnable -ne 1) { return '' }
  if ($k.AutoConfigURL) { return '' }
  $server = [string]$k.ProxyServer
  if (-not $server) { return '' }
  # 支持 127.0.0.1:7890 以及 http=127.0.0.1:7890;https=127.0.0.1:7891 两种写法
  $ms = [regex]::Matches($server, '(?i)(?:^|[=;,\s])(?:https?=)?(127\.0\.0\.1|localhost):([0-9]+)')
  if ($ms.Count -eq 0) { return '' }
  foreach ($m in $ms) {
    $port = [int]$m.Groups[2].Value
    $live = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    if (-not $live) { return $server }
  }
  return ''
}

function Disable-SystemProxy {
  Add-Type -Namespace Win32 -Name WinInet -MemberDefinition '[DllImport("wininet.dll", SetLastError=true)] public static extern bool InternetSetOption(IntPtr h, int o, IntPtr b, int l);' -ErrorAction SilentlyContinue
  Set-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Internet Settings' -Name ProxyEnable -Value 0 -Type DWord
  [void][Win32.WinInet]::InternetSetOption([IntPtr]::Zero, 39, [IntPtr]::Zero, 0)
  [void][Win32.WinInet]::InternetSetOption([IntPtr]::Zero, 37, [IntPtr]::Zero, 0)
}

# ---------- 0a. 日志清理（每天一次，抓取类文件保留 14 天）----------
$PruneStamp = Join-Path $LogDir '.prune.last'
$needPrune = $true
if (Test-Path $PruneStamp) {
  try { $needPrune = ((Get-Date) - (Get-Item $PruneStamp).LastWriteTime).TotalHours -ge 24 } catch { $needPrune = $true }
}
if ($needPrune) {
  $cutoff = (Get-Date).AddDays(-14)
  Get-ChildItem $LogDir -File -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -match '^(badpassword-|resp-|portal-failed-|unattributed-ok-|portal-online-)' -and $_.LastWriteTime -lt $cutoff } |
    Remove-Item -Force -ErrorAction SilentlyContinue
  Set-Content -Path $PruneStamp -Value (Get-Date).ToString('o') -Encoding UTF8
}

$curSs = Get-Ssid

# ---------- 0. 死代理自愈（只碰「本机端口没人监听」的代理）----------
$dead = Get-DeadProxy
if ($dead) {
  $since = $null
  if (Test-Path $DeadProxyFile) {
    try { $since = [datetime]::Parse((Get-Content $DeadProxyFile -Raw).Trim()) } catch { $since = $null }
  }
  if (-not $since) {
    $since = Get-Date
    Set-Content -Path $DeadProxyFile -Value $since.ToString('o') -Encoding UTF8
    # 记一笔「谁可能是元凶」：最近 10 分钟启动的进程
    $recent = ''
    try {
      $recent = ((Get-Process | Where-Object { $_.StartTime -gt (Get-Date).AddMinutes(-10) } |
                 Sort-Object StartTime -Descending | Select-Object -First 8 |
                 ForEach-Object { $_.ProcessName + '@' + $_.StartTime.ToString('HH:mm:ss') }) -join ', ')
    } catch { }
    Write-Log ("发现失效代理 " + $dead + "（端口没人监听）。最近启动的进程：" + $recent)
  }
  $age = ((Get-Date) - $since).TotalSeconds
  if ($CheckOnly) {
    Write-Output ('dead-proxy=' + $dead + ' age=' + [int]$age + 's')
  } elseif ($age -ge 20 -and $autoFixProxy) {
    Disable-SystemProxy
    Write-Log ("系统代理 " + $dead + " 已失效（端口没人监听），自动关掉 —— 网页可以正常打开了。")
    Note-State 'proxy-fixed' '已经关掉失效的系统代理（浏览器 ERR_PROXY_CONNECTION_FAILED 的根因）。'
    Remove-Item $DeadProxyFile -Force -ErrorAction SilentlyContinue
    $dead = ''
  }
} else {
  Remove-Item $DeadProxyFile -Force -ErrorAction SilentlyContinue
}

# ---------- 1. 有网 -> 立刻走人 ----------
if (Test-Internet) {
  Note-State 'online' ("有网（WiFi=" + $curSs + "），不动作。")
  if (Test-Path $Lock) {
    $n = 0
    if ([int]::TryParse((Get-Content $Lock -Raw).Trim(), [ref]$n) -and $n -gt 0) {
      $p = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $n) -ErrorAction SilentlyContinue
      if ($p -and $p.Name -like 'python*' -and $p.CommandLine -match 'autologin\.py' -and -not $CheckOnly) {
        & taskkill /PID $n /T /F | Out-Null
        Write-Log ("有网了，顺手停掉遗留的常驻进程 PID " + $n + "。")
      }
    }
    if (-not $CheckOnly) { Remove-Item $Lock -Force -ErrorAction SilentlyContinue }
  }
  if ($CheckOnly) { Write-Output 'online' }
  exit 0
}

# ---------- 2. 没网：只做诊断，不动网络 ----------
if ($CheckOnly) {
  Write-Output ('offline ssid=' + $curSs)
  exit 0
}

if ($curSs -ne $ssid) {
  if ($curSs) {
    Note-State ('noncampus:' + $curSs) ("没有网，但连着 '" + $curSs + "'，不是校园网 —— 按设定不切换、不动手。")
  } else {
    Note-State 'wifi-off' '没有网，WiFi 也没连 —— 按设定不自动连，等你手动选网络。'
  }
  exit 0
}

# ---------- 3. 已经连着校园网但没有网 -> 只补认证，不碰 WiFi ----------
if (Test-Path $CooldownFile) {
  $last = 0
  if ([int]::TryParse((Get-Content $CooldownFile -Raw).Trim(), [ref]$last)) {
    $age = ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds() - $last)
    if ($age -ge 0 -and $age -lt 45) { exit 0 }
  }
}
Set-Content -Path $CooldownFile -Value ([DateTimeOffset]::UtcNow.ToUnixTimeSeconds()) -Encoding UTF8

$py = Find-Python
if (-not $py) {
  Write-Log 'ERROR 找不到 python.exe，无法认证。'
  exit 1
}

# --no-wifi：双保险，认证流程里也绝不切换 WiFi
$pyArgs = @((Join-Path $Root 'autologin.py'), 'connect', '--offline-only', '--no-wifi')
$runOut = Join-Path $LogDir 'keepalive-run.log'
Write-Log ("连着 " + $ssid + " 但没网，补一次认证（不切换 WiFi）。")
try {
  $p = Start-Process -FilePath $py -ArgumentList $pyArgs -WorkingDirectory $Root -WindowStyle Hidden -PassThru -Wait -RedirectStandardOutput $runOut -RedirectStandardError ($runOut + '.err')
  $code = $p.ExitCode
  $runTxt = ''
  try { if (Test-Path $runOut) { $runTxt = [string](Get-Content $runOut -Raw -Encoding UTF8) } } catch { }
  switch ($code) {
    0 {
      if ($runTxt -match '★ 登录成功') {
        Note-State 'ok' '认证成功，恢复上网。'
      } elseif ($runTxt -match '已经能上网|现在本来就能上网|网络已通（.*无需登录') {
        Note-State 'already' '这次没有真正登录：检查时网络已通（可能瞬时恢复），不算认证成功。'
      } else {
        Note-State 'ok-unconfirmed' '认证进程退出 0，但没看到登录成功标志，看 logs\autologin.log。'
      }
    }
    1 { Note-State 'failed' '认证失败（账号/门户问题），看 logs\autologin.log。' }
    2 { Note-State 'config' 'config.json 缺账号密码，认证没做。' }
    3 { Note-State 'offcampus' '不在校园网，跳过。' }
    default { Note-State ('exit' + $code) ("认证进程退出码 " + $code + "，看 logs\autologin.log。") }
  }
} catch {
  Write-Log ('拉起认证进程失败：' + $_.Exception.Message)
  exit 1
}
exit 0
