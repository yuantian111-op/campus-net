# AGENTS.md — campus-net 维护说明

本目录是郑州轻工业大学 `zzuli-student` 校园网（Dr.COM EPortal）自动认证工具。

## 硬约束

- `tools/keepalive.ps1` 是后台每分钟检查入口：**绝不切换 WiFi**，只在当前 SSID 等于 `config.ssid` 且断网时补认证。
- 手动 `python autologin.py connect`（桌面一键连接）才会调用 `netsh wlan connect`。
- 不要在文档、备份、日志里写入真实账号密码；旧备份已清理。`config.json` 是本机唯一凭据文件。
- `mask()` 同时遮盖原始密码、URL 编码密码和 `password=` 参数；日志里只保留脱敏内容。
- 在线判定只用会被 AC 劫持的普通网址（NCSI / 百度）；**不使用 generate_204**，它在 AC 白名单里会假绿灯。

## 配置 schema（config.json）

| 键 | 说明 |
| --- | --- |
| `ssid` | 校园 WiFi 名，默认 `zzuli-student` |
| `username` / `password` | 学号与密码（明文，仅本机） |
| `carrier_suffix` | 套餐后缀；校园单宽实测为 `@other` |
| `portal_hints` | 门户地址候选，如 `10.168.6.10`、`172.25.251.2` |
| `ac_ip_hint` | 主力 AC IP，默认 `10.168.6.9`，只在非漫游时使用 |
| `only_when_offline` | `true` 时只在没网时动作 |
| `auto_fix_dead_proxy` | keepalive 是否自动关闭失效的本机系统代理 |
| `switch_wifi` | 手动一键连接时是否切 WiFi |
| `campus_ip_prefixes` | 校园网段前缀 |

## 登录协议要点

- 认证页：`http://10.168.6.10/a79.htm?wlanuserip=...</wlanacip=10.168.6.9>`。
- 真正可用的登录接口：`GET http://<ac>:801/eportal/portal/login?...`，参数由 `a41.js` 的 `getkey(ip)` / `enc_pwd()` 做 XOR 后转十六进制。
- 账号格式 `,0,<学号>@other`；`wlan_user_ip` 是客户端在校园网的 IP。
- 漫游到其他 AC（如 `10.30.1.19` 且跳转不带 `wlanacip`）时 `wlan_ac_ip` 必须发空值。
- 密码错误退避：`logs/.badpwd.last` 记录 host、时间与账号密码指纹；30 分钟内不重试，密码改动后指纹不匹配会自动清除。
- 候选登录全部标记 `no_cache` 的不写入 `learned.json`。

## 常用命令（在本目录下）

```powershell
$py = '%USERPROFILE%\AppData\Local\Programs\Python\Python312\python.exe'
& $py autologin.py status --json
& $py autologin.py selftest
& $py autologin.py check
& $py autologin.py capture
& $py autologin.py probe --force
```

后台检查单独手工触发（不动作，只看状态）：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tools\keepalive.ps1 -CheckOnly
```

## 日志与清理

- `logs/keepalive.log`：状态变化；`logs/autologin.log`：登录细节（>1MB 轮转）。
- 抓取类文件（`badpassword-*`、`resp-*`、`portal-*`、`unattributed-ok-*`、`portal-online-*`）由 keepalive 每天清理一次，保留 14 天。
- keepalive 仅在 `keepalive-run.log` 出现 `★ 登录成功` 时才记“认证成功”；“本来就在线”记为 `already`。

## 安装 / 卸载

- 安装：`powershell -ExecutionPolicy Bypass -File install.ps1`（注册 `campus-net-keepalive`，并设为电池供电也可运行）。
- 卸载：`powershell -ExecutionPolicy Bypass -File uninstall.ps1`（删除计划任务、桌面与启动快捷方式、残留进程）。

## 排障决策树

1. `status --json` 看 `online`、`ssid`、`config_filled`。
2. 不在线且连着校园网：看 `logs/autologin.log` 最后 50 行确认失败阶段（找不到认证页 / 候选失败 / 密码错误退避）。
3. 出现“账号或密码错误”：确认 `config.json` 密码；改完直接重跑，旧退避会因指纹变化自动清除。
4. 漫游 AC 被拒：检查日志里 `漫游到非主 AC` 与 `wlan_ac_ip` 是否为空。
5. 计划任务问题：`Get-ScheduledTask -TaskName campus-net-keepalive | fl`；电源设置看 `Export-ScheduledTask` 中 `DisallowStartIfOnBatteries` 应为 False。