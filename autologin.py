#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""校园网自动认证（郑州轻工业大学 zzuli-student / 城市热点 Dr.COM EPortal）。

单文件、只用 Python 标准库、不改系统设置（不动 hosts / 代理 / 网卡配置）。

给智能体：读同目录的 AGENTS.md，那里有完整的配置 schema、协议细节和排障决策树。
给人：读 README.md。

常用命令
    python autologin.py                 一键：连 WiFi -> 认证 -> 验证能上网
    python autologin.py setup           第一次用：填账号密码，生成 config.json
    python autologin.py check           预检：环境 / 配置 / 门户可达性
    python autologin.py status [--json] 看状态（--json 给程序读）
    python autologin.py watch           常驻：只在断网时动作，有网时完全不碰
    python autologin.py stop            停掉常驻
    python autologin.py doctor [--json] 诊断：注销 -> 重登 -> 恢复原 WiFi
    python autologin.py logout          主动下线（测自动登录时用）
    python autologin.py capture         只抓认证页存盘，不登录
    python autologin.py probe           只抓门户/EPortal 前端资源（零认证风险）
    python autologin.py selftest        离线自检（不联网）

断网闸门
    connect / watch 默认「只在完全没有网络时动手」：
    热点、有线、已认证的校园网 —— 只要有一路能上网，就绝不切 WiFi、绝不重登。
    想强制跑一遍：python autologin.py connect --always

退出码
    0 成功（已在线 / 登录成功 / 命令执行完毕）
    1 失败（该连没连上、登录失败、常驻启动失败）
    2 配置或环境问题（没填账号密码、找不到 Python、config.json 坏了）
    3 不在校园网，按设计跳过（不是错误）
"""

from __future__ import annotations

import argparse
import base64
import getpass
import gzip
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime

VERSION = "2.0.0"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_CONFIG = 2
EXIT_OFFCAMPUS = 3

# ---------------------------------------------------------------- 路径与常量

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
CONFIG_EXAMPLE_PATH = os.path.join(BASE, "config.example.json")
LEARNED_PATH = os.path.join(BASE, "learned.json")
LOG_DIR = os.path.join(BASE, "logs")
LOG_PATH = os.path.join(LOG_DIR, "autologin.log")
JS_DIR = os.path.join(LOG_DIR, "js")
LOCK_PATH = os.path.join(BASE, "watch.lock")
BADPWD_PATH = os.path.join(LOG_DIR, ".badpwd.last")
BADPWD_BACKOFF_SEC = 1800      # 同一门户明确拒账号/密码后，30 分钟内不再重试（防锁号）
ROAMED_MAX_BADPWD = 4          # 漫游到非主 AC 时，最多容忍 4 次「账号/密码错误」去试修正候选

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

# ⚠ 判定「能不能上网」绝不能只用 generate_204：
#   本 AC 的 visit_blacklist 里有 generate_204 / msftncsi / captive.apple.com 等，
#   黑名单地址 AC 不劫持 —— 没认证也照样放行，会把「未认证」误判成「已联网」。
#   正确做法：先测一个**会被劫持**的普通网址，看它有没有被跳到认证页。
URL_PORTAL_PROBE = "http://www.msftconnecttest.com/connecttest.txt"   # 不在黑名单，会被劫持
URL_PORTAL_PROBE2 = "http://www.baidu.com/"                            # 普通网站，会被劫持
URL_204 = "http://connect.rom.miui.com/generate_204"                   # 仅作兜底弱判据
URL_NCSI_REDIRECT = "http://www.msftconnecttest.com/redirect"

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

DEFAULT_CONFIG = {
    # —— 必须由使用者填写 ——
    "username": "",
    "password": "",
    # —— 学校相关（默认值就是郑州轻工业大学的，别的学校要改）——
    "ssid": "zzuli-student",
    "portal_hints": ["10.168.6.10", "172.25.251.2"],
    "ac_ip_hint": "10.168.6.9",
    "campus_ip_prefixes": ["10.64.", "10.65.", "10.66.", "10.67."],
    "carrier_suffix": "@other",
    "portal_path": "a79.htm",
    "eportal_port": 801,
    "js_version": "4.2.2",
    "account_prefix": ",0,",
    # —— 行为 ——
    # 只在「完全没有网络」时才动手；有网（热点/有线/已认证）就什么都不做
    "only_when_offline": True,
    "switch_wifi": True,
    "watch_interval_sec": 8,
    "watch_min_relogin_sec": 20,
    "request_timeout_sec": 5,
}

# 登录页「请选择运营商」下拉框 -> 账号后缀（实测：校园单宽发出去是 @other）
CARRIER_CHOICES = [
    ("@other", "校园单宽（默认，实测可用）"),
    ("", "校园网（不带后缀）"),
    ("@dx", "中国电信"),
    ("@lt", "中国联通"),
    ("@yd", "中国移动"),
]

JSON_MODE = False          # True 时 log() 不往 stdout 打，只写文件
MASK_PWD = ""              # 当前密码，用于日志脱敏


# ---------------------------------------------------------------- 日志

_stdout_ok = sys.stdout is not None


def _reconfig_stdout():
    global _stdout_ok
    if not _stdout_ok:
        return
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def log(msg, level="INFO"):
    """打一行日志：控制台 + logs/autologin.log（超过 1MB 自动轮转）。"""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "[%s] [%s] %s" % (stamp, level, msg)
    if _stdout_ok and not JSON_MODE:
        try:
            print(line, flush=True)
        except Exception:
            pass
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 1_000_000:
            bak = LOG_PATH + ".1"
            try:
                if os.path.exists(bak):
                    os.remove(bak)
                os.replace(LOG_PATH, bak)
            except OSError:
                pass
        with open(LOG_PATH, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def mask(text):
    """日志 / 控制台里绝不出现明文密码（含 URL 编码后的形态）。"""
    text = str(text if text is not None else "")
    pwd = MASK_PWD
    if pwd:
        variants = {pwd, urllib.parse.quote(pwd, safe=""), urllib.parse.quote_plus(pwd)}
        for v in sorted(variants, key=len, reverse=True):
            if v and v in text:
                text = text.replace(v, "******")
    return re.sub(r"(?i)(password=)[^&\s]*", r"\1******", text)


# ---------------------------------------------------------------- 配置

def load_config(silent=False):
    """读 config.json，缺的键用 DEFAULT_CONFIG 补。返回 dict。"""
    global MASK_PWD
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                cfg.update(data)
            else:
                raise ValueError("顶层不是 JSON 对象")
        except Exception as exc:
            if not silent:
                log("读取 config.json 失败：%s（先用默认配置继续）" % exc, "WARN")
    MASK_PWD = cfg.get("password") or ""
    return cfg


def save_json(path, data):
    try:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        return True
    except OSError as exc:
        log("写 %s 失败：%s" % (os.path.basename(path), exc), "WARN")
        return False


def config_filled(cfg):
    return bool((cfg.get("username") or "").strip()) and bool(cfg.get("password"))


def write_example_config():
    """把带注释感的全量模板写成 config.example.json（不含任何凭据）。"""
    if os.path.exists(CONFIG_EXAMPLE_PATH):
        return
    example = dict(DEFAULT_CONFIG)
    save_json(CONFIG_EXAMPLE_PATH, example)


# ---------------------------------------------------------------- 系统命令

def run_text(cmd, timeout=25):
    """跑一个系统命令，返回 (stdout 文本, 错误说明)。解码顺序 utf-8 -> gbk -> mbcs。"""
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout,
                              creationflags=CREATE_NO_WINDOW)
    except Exception as exc:
        return "", str(exc)
    raw = proc.stdout or b""
    for enc in ("utf-8", "gbk", "mbcs"):
        try:
            return raw.decode(enc), None
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace"), None


def _netsh_interfaces():
    return run_text(["netsh", "wlan", "show", "interfaces"], timeout=15)


def current_ssid():
    """当前连着的 WiFi 名。netsh 读不到（无权限 / 服务异常）时退回 PowerShell。"""
    out, err = _netsh_interfaces()
    if out:
        # 只认 "SSID : xxx"，别把 BSSID 也匹配进来
        m = re.search(r"^\s*SSID\s*:\s*(\S.*?)\s*$", out, re.M)
        if m:
            return m.group(1).strip()
    out2, _ = run_text(
        ["powershell", "-NoProfile", "-Command",
         "(Get-NetConnectionProfile -ErrorAction SilentlyContinue | "
         "Where-Object { $_.InterfaceAlias -match 'WLAN|Wi-?Fi|无线' } | "
         "Select-Object -First 1).Name"], timeout=15)
    for line in reversed((out2 or "").splitlines()):
        line = line.strip()
        if line and not line.startswith("Get-NetConnectionProfile"):
            return line
    return ""


def campus_state(cfg):
    """现在是不是在校园网里。返回 ("yes"/"no"/"unknown", 说明)。

    优先按 SSID；读不到 SSID 时退回按 IP 网段判断；两边都判不出来就 unknown —
    常驻模式遇到 unknown 仍然会尝试登录，免得「读不到 SSID 就永远不干活」。
    """
    ssid = current_ssid()
    campus = cfg.get("ssid", "")
    if ssid:
        if ssid == campus:
            return "yes", "SSID=%s" % ssid
        return "no", "SSID=%s（不是 %s）" % (ssid, campus)
    prefixes = cfg.get("campus_ip_prefixes") or []
    ips = all_local_ipv4()
    for ip in ips:
        for pfx in prefixes:
            if ip.startswith(pfx):
                return "yes", "按网段判定 %s" % ip
    if ips:
        return "no", "读不到 SSID，且本机 IP %s 不在校园网段" % ", ".join(ips)
    return "unknown", "读不到 SSID，也没有可用 IP"


def wifi_connect(ssid, timeout=25, cfg=None):
    """让 Windows 连到指定 SSID，返回是否在超时内连上。

    读不到无线状态（netsh 需要权限）时不再硬失败：只要本机 IP 已经落在
    campus_ip_prefixes 里，就认为已经在校园网，跳过切换。
    """
    cur = current_ssid()
    if cur == ssid:
        log("已经连着 %s，跳过。" % ssid)
        return True
    if not cur and cfg is not None:
        ip = _ip_in_campus(cfg)
        if ip:
            log("读不到 WiFi 名（权限受限），但本机 IP %s 已在校园网段，跳过切换。" % ip)
            return True
    log("正在连接 WiFi「%s」…" % ssid)
    out, err = run_text(["netsh", "wlan", "connect", "name=%s" % ssid], timeout=20)
    if err:
        log("netsh wlan connect 出错：%s" % err, "WARN")
    elif out and ("失败" in out or "failed" in out.lower()):
        log("netsh 返回：%s" % out.strip(), "WARN")
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(1.5)
        if current_ssid() == ssid:
            log("已连上 WiFi：%s" % ssid)
            return True
    log("等了 %d 秒还没连上 %s（可能不在信号范围内）。" % (timeout, ssid), "WARN")
    return False


def local_ip_for(target):
    """取「本机访问 target 时使用的源 IP」—— 也就是校园网网卡的 IP。"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(1.0)
        sock.connect((target, 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def all_local_ipv4():
    ips = []
    out, _ = run_text(["ipconfig"], timeout=15)
    for m in re.finditer(r"IPv4[^:：]*[:：]\s*([0-9.]+)", out):
        if m.group(1) not in ips:
            ips.append(m.group(1))
    return ips


def _ip_in_campus(cfg):
    """本机有没有落在校园网段里的 IP；有就返回它，没有返回空串。"""
    prefixes = cfg.get("campus_ip_prefixes") or []
    for ip in all_local_ipv4():
        for pfx in prefixes:
            if ip.startswith(pfx):
                return ip
    return ""


def wlan_mac():
    """从 ipconfig /all 里挑出校园网网卡的物理地址（和本机 IP 同在一个块里）。"""
    out, _ = run_text(["ipconfig", "/all"], timeout=20)
    if not out:
        return ""
    blocks = re.split(r"\r?\n\s*\r?\n", out)
    ips = all_local_ipv4()
    for ip in ips:
        if not ip.startswith("10."):
            continue
        for blk in blocks:
            if ip in blk:
                m = re.search(r"(?:Physical Address|物理地址)[^:：]*[:：]\s*"
                              r"([0-9A-Fa-f]{2}(?:-[0-9A-Fa-f]{2}){5})", blk)
                if m:
                    return m.group(1).upper()
    for blk in blocks:
        m = re.search(r"(?:Physical Address|物理地址)[^:：]*[:：]\s*"
                      r"([0-9A-Fa-f]{2}(?:-[0-9A-Fa-f]{2}){5})", blk)
        if m:
            return m.group(1).upper()
    return ""


def tcp_open(host, port, timeout=1.5):
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


def _pid_alive(pid):
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    out, _err = run_text(["tasklist", "/FI", "PID eq %d" % pid, "/NH"], timeout=15)
    if out and str(pid) in out:
        return True
    # 有些机器上 tasklist 会被安全软件/策略挡住，退回 PowerShell 查一次
    out2, _err2 = run_text(
        ["powershell", "-NoProfile", "-Command",
         "if (Get-Process -Id %d -ErrorAction SilentlyContinue) { 'alive' }" % pid],
        timeout=15)
    return "alive" in (out2 or "")


# ---------------------------------------------------------------- HTTP

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_probe(url, timeout=5, max_hops=0, headers=None, data=None):
    """发一个请求；max_hops=0 表示不自动跟跳转，而是把 Location 记下来。

    data 不为空时用 POST。返回 dict: status / body / final_url / location / hops / error。
    """
    opener = urllib.request.build_opener(_NoRedirect())
    hdrs = {"User-Agent": UA, "Accept": "*/*", "Accept-Language": "zh-CN,zh;q=0.9"}
    if data is not None:
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    if headers:
        hdrs.update(headers)
    if isinstance(data, str):
        # 门户多是 gb2312；纯 ASCII 时几种编码等价
        for enc in ("ascii", "gb2312", "utf-8"):
            try:
                payload = data.encode(enc)
                break
            except UnicodeEncodeError:
                continue
        else:
            payload = data.encode("utf-8", "replace")
    else:
        payload = data
    hops, cur = [], url
    for _ in range(max_hops + 1):
        req = urllib.request.Request(cur, headers=hdrs, data=payload)
        try:
            resp = opener.open(req, timeout=timeout)
            body = _maybe_decompress(resp.read(4_000_000), resp.headers)[:2_000_000]
            return {"status": resp.status, "body": _decode(body),
                    "final_url": resp.geturl(), "location": None,
                    "hops": hops, "error": None}
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = _maybe_decompress(exc.read(4_000_000), exc.headers)[:2_000_000]
            except Exception:
                pass
            if exc.code in (301, 302, 303, 307, 308):
                loc = exc.headers.get("Location")
                hops.append((cur, loc))
                if loc and max_hops:
                    cur = urllib.parse.urljoin(cur, loc)
                    continue
                return {"status": exc.code, "body": _decode(body),
                        "final_url": cur, "location": loc, "hops": hops, "error": None}
            return {"status": exc.code, "body": _decode(body),
                    "final_url": cur, "location": None, "hops": hops, "error": None}
        except Exception as exc:
            hops.append((cur, None))
            return {"status": None, "body": "", "final_url": cur,
                    "location": None, "hops": hops, "error": str(exc)}
    return {"status": None, "body": "", "final_url": cur, "location": None,
            "hops": hops, "error": "too many hops"}


def _maybe_decompress(raw, headers=None):
    """服务器常常 gzip 一把（门户的 a41.js 就是），不解压存下来就是乱码。"""
    enc = ""
    try:
        enc = (headers.get("Content-Encoding") or "").lower() if headers else ""
    except Exception:
        enc = ""
    if raw[:2] == b"\x1f\x8b" or "gzip" in enc:
        try:
            return gzip.decompress(raw)
        except OSError:
            try:
                return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw)
            except zlib.error:
                return raw
    if "deflate" in enc or raw[:1] == b"\x78":
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                return zlib.decompress(raw, wbits)
            except zlib.error:
                continue
    return raw


def _decode(raw):
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------- 在线判定

RE_BAD_PASSWORD = re.compile(
    r"(密码错误|密码有误|密码不正确|密码不对|用户名或密码错误|账号或密码错误|"
    r"用户名不存在|用户不存在|账号不存在|"
    r"invalid\s+password|wrong\s+password|incorrect\s+password|"
    r"password\s+error|user\s+not\s+exist|authentication\s+failed)", re.I)


def bad_password_hint(body):
    """服务端是不是在说「账号或密码不对」。

    这条判断很重要：门户一般有连续失败锁定，一旦确认是密码问题就不能再把
    剩下的候选全刷一遍，否则等于替使用者把账号刷到锁定。
    """
    text = re.sub(r"<[^>]+>", " ", body or "")
    if RE_BAD_PASSWORD.search(text):
        return True
    low = text.lower()
    if ("认证失败" in text or "authentication failed" in low) and \
       ("密码" in text or "password" in low):
        return True
    return False


def _is_portal_redirect(loc, body=""):
    """判断这个响应是不是被 AC 劫持到认证页了。"""
    blob = (loc or "") + " " + (body or "")
    low = blob.lower()
    for kw in ("a79.htm", "wlanuserip", "dr.com", "注销页", "上网登录页",
               "eportal", "acsetting"):
        if kw in low:
            return True
    for hint in (DEFAULT_CONFIG.get("portal_hints") or []):
        if hint and hint in blob:
            return True
    return False


def net_status(timeout=5):
    """返回 (online, detail, portal_url)。

    ⚠ 判定顺序很重要：**先测会被 AC 劫持的普通网址**，绝不能先看 generate_204。
    """
    # ① NCSI 原文：在线时必须 200 + 原文；被劫持就会 3xx 或换成认证页
    r = http_probe(URL_PORTAL_PROBE, timeout=timeout)
    if r["status"] == 200 and "Microsoft Connect Test" in (r["body"] or ""):
        return True, "NCSI OK", None
    if r["status"] in (301, 302, 303, 307, 308) and r["location"]:
        loc = urllib.parse.urljoin(URL_PORTAL_PROBE, r["location"])
        return False, "被劫持到 %s" % loc, loc
    if r["status"] == 200 and _is_portal_redirect(None, r["body"]):
        return False, "被换成认证页(%d 字节)" % len(r["body"] or ""), None

    # ② 普通网站：在线时正常返回（百度会 302 到 https，不算劫持）
    r2 = http_probe(URL_PORTAL_PROBE2, timeout=timeout, max_hops=3)
    if r2["status"] == 200:
        fin = (r2["final_url"] or "")
        if not _is_portal_redirect(fin, r2["body"]):
            return True, "普通网站 OK", None
        return False, "被换成认证页", None
    if r2["status"] in (301, 302, 303, 307, 308) and r2["location"]:
        loc = urllib.parse.urljoin(URL_PORTAL_PROBE2, r2["location"])
        if _is_portal_redirect(loc):
            return False, "被劫持到 %s" % loc, loc
    if r2["status"] is None and r["status"] is None:
        return False, "无法连接（%s）" % (r["error"] or r2["error"] or "超时"), None

    # ③ 不再用 generate_204 兜底：它在 AC 的 visit_blacklist 里，未认证也可能返回 204，
    #    拿来当在线判据会造成「假绿灯」而跳过登录（已在 selftest/实机踩过）。
    return False, "HTTP %s / %s（认证页或网关异常）" % (r["status"], r2["status"]), None


def internet_available(timeout=4):
    """这台机器现在有没有「真正能上网」的网络 —— 热点 / 有线 / 已认证校园网，任何一路都算。

    只用来当闸门：返回 True 就绝不碰 WiFi、绝不提交登录。
    没连网（只有回环或 169.254）直接 False，省掉几秒超时。
    """
    ips = [ip for ip in all_local_ipv4()
           if not ip.startswith("127.") and not ip.startswith("169.254.")]
    if not ips:
        return False
    online, _detail, _portal = net_status(timeout=timeout)
    if online:
        return True
    # net_status 的判据都不过时，再单独确认一次 HTTPS —— 少一次误判就少一次乱切
    for url in ("https://www.baidu.com/", "https://www.qq.com/"):
        try:
            r = http_probe(url, timeout=timeout, max_hops=3)
        except Exception:
            continue
        if r.get("status") == 200 and not _is_portal_redirect(r.get("final_url"), r.get("body")):
            return True
    return False


# ---------------------------------------------------------------- 认证页解析

RE_LOGIN_LITERAL = re.compile(
    r"""["']([^"'\s]*(?:/login|login\?|a=Login|c=ACSetting|InterFace\.do|DDDDD|upass)[^"'\s]*)["']""",
    re.I)


def _concat_js_strings(src, start, limit=40):
    """把页面里 "a"+var+"b"+mac 这种拼接的字符串字面量按顺序接起来。"""
    i, n, parts = start, len(src), []
    while i < n and len(parts) < limit:
        ch = src[i]
        if ch in "\"'":
            quote, j, buf = ch, i + 1, []
            while j < n:
                c = src[j]
                if c == "\\":
                    buf.append(src[j + 1:j + 2])
                    j += 2
                    continue
                if c == quote or c == "\n":
                    break
                buf.append(c)
                j += 1
            parts.append("".join(buf))
            i = j + 1
            continue
        if ch in ";}":
            break
        i += 1
    return "".join(parts)


def parse_portal(url, html):
    """从认证页挖出 wlanuserip/wlanacname/wlanacip、隐藏字段、JS 里的登录 URL 模板。"""
    info = {"url": url, "wlanuserip": "", "wlanacname": "", "wlanacip": "",
            "form_action": "", "inputs": {}, "js_templates": [], "title": ""}

    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
    if m:
        info["title"] = re.sub(r"\s+", " ", m.group(1)).strip()

    # 1) URL 上的查询参数（最可靠）
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    for key in ("wlanuserip", "wlanacname", "wlanacip", "nasip", "nasid"):
        if q.get(key):
            info[key] = q[key][0]

    # 2) 页面里的 JS 变量 / 隐藏字段
    for key in ("wlanuserip", "wlanacname", "wlanacip"):
        if info[key]:
            continue
        pat = re.compile(r"""["']?%s["']?\s*[:=]\s*["']([^"']*)["']""" % key, re.I)
        m = pat.search(html)
        if m:
            info[key] = m.group(1).strip()

    # 3) 表单
    m = re.search(r"<form[^>]*action\s*=\s*[\"']?([^\"'\s>]+)", html, re.I)
    if m:
        info["form_action"] = m.group(1)
    for m in re.finditer(r"<input[^>]*>", html, re.I):
        tag = m.group(0)
        nm = re.search(r"""name\s*=\s*["']([^"']+)["']""", tag, re.I)
        if not nm:
            continue
        vm = re.search(r"""value\s*=\s*["']([^"']*)["']""", tag, re.I)
        info["inputs"][nm.group(1)] = vm.group(1) if vm else ""

    # 4) JS 里拼出来的登录 URL 模板
    info["js_templates"] = extract_login_templates(html)
    return info


def extract_login_templates(text):
    """从 HTML 或 JS 里把「拼出来的认证请求」还原成模板。"""
    out, seen = [], set()
    for m in RE_LOGIN_LITERAL.finditer(text or ""):
        full = _concat_js_strings(text, m.start())
        if not full or full in seen:
            continue
        seen.add(full)
        qs = full.split("?", 1)[1] if "?" in full else ""
        params = []
        for piece in qs.split("&"):
            if not piece:
                continue
            name = piece.split("=", 1)[0]
            name = re.sub(r"""["'\s+\\]""", "", name)
            if name and re.fullmatch(r"[A-Za-z0-9_\-\.]+", name) and name not in params:
                params.append(name)
        if not params:
            continue
        out.append({"path": full.split("?")[0], "params": params, "raw": full[:400]})
    return out


# ---------------------------------------------------------------- Dr.COM 协议

RE_JS_ASSIGN = re.compile(
    r"""([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(?:'([^']*)'|"([^"]*)"|([^;,\r\n]+))""")

RE_SCRIPT_SRC = re.compile(r"""<script[^>]+src\s*=\s*["']([^"']+)["']""", re.I)

DRCOM_SUCCESS_MARK = ("Dr.COMWebLoginID_3.htm",
                      "You have successfully logged into our system",
                      '"result":1', "'result':1", '"result": 1',
                      '"result":"success"', '"result": "success"', "result=success")


def parse_jsonp_result(body):
    """从 JSONP/JSON 回应里读出 result 字段，返回 (found, value, message)。"""
    text = body or ""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return (False, None, "")
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return (False, None, "")
    if not isinstance(obj, dict):
        return (False, None, "")
    for k in ("result", "ret", "code", "login_result"):
        if k in obj:
            return (True, obj.get(k),
                    str(obj.get("msg") or obj.get("message") or obj.get("ret_msg") or ""))
    return (False, None, str(obj.get("msg") or ""))


def parse_drcom_config(html):
    """抠出哆点门户自报的登录配置变量（authloginpath / DDDDD / upass / v4serip …）。"""
    cfg = {}
    for m in RE_JS_ASSIGN.finditer(html or ""):
        key, val = m.group(1), m.group(2)
        if val is None:
            val = m.group(3)
        if val is None:
            val = m.group(4) or ""
        val = val.strip()
        if key not in cfg:
            cfg[key] = val
    return cfg


RE_URLISH = re.compile(
    r"""["']([^"'\s]{2,220}(?:\.htm|\.do|\.jsp|\.php|\.asp|/login|a=Login|c=ACSetting"""
    r"""|InterFace|action=|method=)[^"'\s]{0,180})["']""", re.I)

JS_EXCERPT_KEYS = ("DDDDD", "upass", "0MKKey", "a=Login", "ACSetting",
                   "InterFace.do", "passwordEncrypt", "queryString", "service=")


def js_excerpts(js, per_key=2, width=260, max_total=10):
    """把 JS 里跟登录有关的代码片段截出来 —— 排障时最值钱的东西。"""
    out, seen = [], set()
    for key in JS_EXCERPT_KEYS:
        n = 0
        for m in re.finditer(re.escape(key), js or "", re.I):
            s = max(0, m.start() - width // 2)
            e = min(len(js), m.start() + width // 2)
            frag = re.sub(r"\s+", " ", js[s:e]).strip()
            if frag and frag not in seen:
                seen.add(frag)
                out.append("[%s] %s" % (key, frag))
            n += 1
            if n >= per_key or len(out) >= max_total:
                break
        if len(out) >= max_total:
            break
    return out


def _save_asset(name, text):
    try:
        os.makedirs(JS_DIR, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:70]
        path = os.path.join(JS_DIR, safe)
        with open(path, "w", encoding="utf-8", errors="replace") as fh:
            fh.write(text)
        return path
    except OSError:
        return ""


def harvest_js(portal, html, limit=6):
    """抓门户引用的 JS（自动解 gzip），还原认证请求模板 + 收集 URL 线索。"""
    hits, templates, excerpts = [], [], []
    for m in RE_SCRIPT_SRC.finditer(html or ""):
        if len(hits) > 40 or len(excerpts) >= 10:
            break
        src = m.group(1)
        url = urllib.parse.urljoin(portal, src) if "://" not in src else src
        if "://" not in url:
            continue
        r = http_probe(url, timeout=12)
        if not r["body"]:
            continue
        js = r["body"]
        _save_asset("js-%s" % os.path.basename(url.split("?")[0]), js)
        for t in extract_login_templates(js):
            t["from"] = url
            templates.append(t)
        for e in js_excerpts(js):
            excerpts.append("%s @ %s" % (e, os.path.basename(url.split("?")[0])))
        found = 0
        for mm in RE_URLISH.finditer(js):
            if found >= 15:
                break
            hits.append({"js": url, "literal": mm.group(1)})
            found += 1
    return hits, templates, excerpts


def _drcom_message(body):
    """从 eportal 的回应里抠一句人话出来，方便判断为什么失败。"""
    for pat in (r'"(?:msg|message|ret_msg|errmsg)"\s*:\s*"([^"]{1,200})"',
                r"<p[^>]*>([^<]{2,120})</p>"):
        m = re.search(pat, body or "", re.I)
        if m:
            txt = re.sub(r"\s+", " ", m.group(1)).strip()
            if txt:
                return txt
    txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body or ""))[:200]
    return txt.strip()


def drcom_getkey(ip):
    """a41.js 里的 getkey()：把 IP 每个字符的 charCode 异或起来。"""
    ret = 0
    for ch in (ip or ""):
        ret ^= ord(ch)
    return ret


def drcom_enc(value, key):
    """a41.js 里的 enc_pwd()：每个字符与 key 异或，转两位十六进制。"""
    return "".join("%02x" % (ord(c) ^ key) for c in str(value if value is not None else ""))


def _read_badpwd():
    """读「上次账号/密码被拒」的退避标记（host + 时间戳）。"""
    try:
        if os.path.exists(BADPWD_PATH):
            with open(BADPWD_PATH, "r", encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return None


def _badpwd_fingerprint(cfg):
    """账号密码指纹：密码改过之后旧的门户退避自动失效。"""
    raw = "%s\x00%s" % (cfg.get("username") or "", cfg.get("password") or "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _write_badpwd(host, msg, cfg=None):
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        rec = {"ts": time.time(), "host": (host or "").strip(),
               "msg": mask(str(msg or ""))[:160]}
        if cfg is not None:
            rec["fp"] = _badpwd_fingerprint(cfg)
        save_json(BADPWD_PATH, rec)
    except Exception:
        pass


def _clear_badpwd():
    try:
        if os.path.exists(BADPWD_PATH):
            os.remove(BADPWD_PATH)
    except Exception:
        pass


def build_eportal_portal_login_candidates(portal, info, dcfg, ctx):
    """★ 本校真正可用的登录接口（2026-10-14 无头 Edge 抓包实证，并当场登录成功）：

        GET http://<ac>:801/eportal/portal/login?…（参数全部 XOR 加密）

    加密 key = getkey(客户端IP)；账号形如 ",0,<学号>@other"。
    """
    host = urllib.parse.urlparse(portal).hostname or ""
    serip = (dcfg.get("v4serip") or host or "").strip()
    if not serip:
        return []
    port = int(ctx.get("eportal_port") or 801)
    myip = ctx.get("wlanuserip") or local_ip_for(serip) or ""
    if not myip:
        return []
    key = drcom_getkey(myip)
    suffix = ctx.get("carrier_suffix") or ""
    account = (ctx.get("account_prefix") or "") + (ctx.get("username") or "") + suffix
    acip = ctx.get("wlanacip") or ""

    base_params = [
        ("callback", "dr1003"),
        ("login_method", "1"),
        ("user_account", account),
        ("user_password", ctx.get("password") or ""),
        ("wlan_user_ip", myip),
        ("wlan_user_ipv6", ""),
        ("wlan_user_mac", "000000000000"),
        ("wlan_vlan_id", "0"),
        ("wlan_ac_ip", acip),
        ("wlan_ac_name", ""),
        ("authex_enable", ""),
        ("jsVersion", ctx.get("js_version") or "4.2.2"),
        ("captcha", ""),
        ("terminal_type", "1"),
    ]
    rnd = str(int(time.time() * 1000) % 9000 + 1000)
    out = []
    variants = [
        ("eportal-portal-login", base_params),
        # 变体：账号不带运营商后缀
        ("eportal-portal-login-nosuffix",
         [(k, (ctx.get("username") or "") if k == "user_account" else v)
          for k, v in base_params]),
        # 变体：账号不带 ",0," 前缀
        ("eportal-portal-login-noprefix",
         [(k, (ctx.get("username") or "") + suffix if k == "user_account" else v)
          for k, v in base_params]),
    ]
    # 漫游到非主 AC：wlan_ac_ip 已发空值，账号前缀/后缀变体上面已覆盖；
    # 再补一个「带主 AC IP」的兜底候选，万一该门户要求显式 AC IP 时还有一次机会。
    if ctx.get("roamed"):
        home_ac = (ctx.get("home_ac") or "").strip()
        if home_ac and home_ac != acip:
            variants.append(
                ("eportal-portal-login-homeac",
                 [(k, home_ac if k == "wlan_ac_ip" else v) for k, v in base_params]))
    for tag, params in variants:
        qs = "&".join("%s=%s" % (k, drcom_enc(v, key)) for k, v in params)
        qs += "&v=%s&lang=zh" % rnd
        # no_cache：这套参数是 XOR 密文，可被反解（等于存了明文密码），
        # 而且 key 由当时的客户端 IP 求出 —— 所以绝不写进 learned.json，每次现算。
        out.append({"tag": tag, "method": "GET", "body": None, "no_cache": True,
                    "url": "http://%s:%d/eportal/portal/login?%s" % (serip, port, qs)})
    return out


def build_drcom_jsonp_candidates(portal, info, dcfg, ctx):
    """Dr.COM 的另一族接口：http://<ac>/drcom/login（JSONP，GET + callback，明文参数）。

    ⚠ 必须带 program_index / page_index（浏览器每个 JSONP 请求都带），否则 AC 一律回 result:0。
    """
    host = urllib.parse.urlparse(portal).hostname or ""
    serip = (dcfg.get("v4serip") or host or "").strip()
    if not serip:
        return []
    raw_user = ctx.get("username") or ""
    suffix = ctx.get("carrier_suffix") or ""
    users = [raw_user + suffix] if suffix else [raw_user]
    if suffix:
        users.append(raw_user)
    ip = ctx.get("wlanuserip") or ""
    mac = ctx.get("mac") or ""
    rnd = str(int(time.time() * 1000) % 9000 + 1000)

    ecfg = info.get("eportal_cfg") or {}
    pi = (ecfg.get("program_index") or "").strip()
    pg = (ecfg.get("page_index") or "").strip()
    page_extra = ""
    if pi:
        page_extra += "&program_index=" + urllib.parse.quote(pi, safe="")
    if pg:
        page_extra += "&page_index=" + urllib.parse.quote(pg, safe="")

    tail = ("R1=0&R2=0&R3=0&R6=0&para=00&v6ip=&v=%s&lang=zh&jsVersion=4.X%s"
            % (rnd, page_extra))
    form_fields = ("R1=0&R2=0&R3=0&R6=0&para=00&0MKKey=123456&buttonClicked=0"
                   "&redirect_url=&err_flag=0&username=&password=&user=&cmd=&Login=&v6ip=")

    cands = []
    for uidx, user in enumerate(users):
        tag_sfx = "" if uidx == 0 else "-nosuffix"
        qu = urllib.parse.quote(user, safe="")
        qp = urllib.parse.quote(ctx.get("password") or "", safe="")
        common = "DDDDD=%s&upass=%s" % (qu, qp)

        cands.append({
            "tag": "drcom-form" + tag_sfx, "method": "GET", "body": None,
            "url": "http://%s/drcom/login?callback=dr1003&%s&%s&v=%s&lang=zh"
                   "&jsVersion=4.X%s" % (serip, common, form_fields, rnd, page_extra)})
        cands.append({
            "tag": "drcom-jsonp" + tag_sfx, "method": "GET", "body": None,
            "url": "http://%s/drcom/login?callback=dr1003&%s&0MKKey=123456&%s"
                   % (serip, common, tail)})
        cands.append({
            "tag": "drcom-jsonp-pluswlan" + tag_sfx, "method": "GET", "body": None,
            "url": "http://%s/drcom/login?callback=dr1003&%s&0MKKey=123456"
                   "&wlanuserip=%s&wlanacname=%s&wlanacip=%s&mac=%s&%s"
                   % (serip, common, ip, info.get("wlanacname") or "",
                      ctx.get("wlanacip") or "", mac, tail)})
        cands.append({
            "tag": "drcom-nojsonp" + tag_sfx, "method": "GET", "body": None,
            "url": "http://%s/drcom/login?%s&0MKKey=123456&%s" % (serip, common, tail)})
    cands.append({
        "tag": "drcom-jsonp-nokey", "method": "GET", "body": None,
        "url": "http://%s/drcom/login?callback=dr1003&DDDDD=%s&upass=%s&0MKKey=&%s"
               % (serip, urllib.parse.quote(users[0], safe=""),
                  urllib.parse.quote(ctx.get("password") or "", safe=""), tail)})
    return cands


def fetch_eportal_config(portal, cfg):
    """走 EPortal 自己的 loadConfig 拿 program_index / page_index / 账号后缀。

    ⚠ 两个坑（实测）：wlan_user_ip 必须 base64；program_index 传空值让服务端按来源 IP 解析。
    """
    host = urllib.parse.urlparse(portal).hostname or ""
    if not host:
        return {}
    port = int(cfg.get("eportal_port") or 801)
    ip = local_ip_for(host) or ""
    b64ip = base64.b64encode(ip.encode()).decode() if ip else ""
    mac = wlan_mac().replace("-", "")
    qs = ("callback=dr1003&program_index=&page_index=&wlan_vlan_id=0"
          "&wlan_user_ip=%s&wlan_user_ipv6=&wlan_user_ssid=%s&wlan_user_mac=%s"
          "&wlan_ac_ip=&wlan_ac_name=&gw_id=&v=1234&lang=zh&jsVersion=4.X"
          % (urllib.parse.quote(b64ip, safe=""), cfg.get("ssid", ""), mac))
    url = "http://%s:%d/eportal/portal/page/loadConfig?%s" % (host, port, qs)
    r = http_probe(url, timeout=8, headers={"Referer": "http://%s/" % host})
    body = r["body"] or ""
    m = re.search(r"\{.*\}", body, re.S)
    if not m:
        log("loadConfig 没拿到 JSON：HTTP %s %s" % (r["status"], body[:120]), "WARN")
        return {}
    try:
        obj = json.loads(m.group(0))
    except ValueError:
        return {}
    d = obj.get("data")
    if not isinstance(d, dict):
        log("loadConfig 回了：%s" % re.sub(r"\s+", " ", body)[:200], "WARN")
        return {}
    out = {
        "program_index": str(d.get("program_index") or ""),
        "page_index": str(d.get("page_index") or ""),
        "account_suffix": str(d.get("account_suffix") or ""),
        "login_method": str(d.get("login_method") or ""),
        "page_name": str(d.get("page_name") or ""),
    }
    log("EPortal 方案配置：program_index=%s page_index=%s 方案名=%s "
        "账号后缀=%r 认证方式=%s"
        % (out["program_index"], out["page_index"], out["page_name"],
           out["account_suffix"], out["login_method"]))
    return out


def probe_drcom_endpoint(portal, info, dcfg, ctx):
    """问一下 /drcom/chkstatus（不带任何凭据），确认这一族端点存在并看回应格式。"""
    host = urllib.parse.urlparse(portal).hostname or ""
    serip = (dcfg.get("v4serip") or host or "").strip()
    if not serip:
        return ""
    url = "http://%s/drcom/chkstatus?callback=dr1003&v=1234&lang=zh&jsVersion=4.X" % serip
    r = http_probe(url, timeout=6)
    body = r["body"] or ""
    if body:
        log("探 /drcom/chkstatus（不带凭据）：HTTP %s | %s"
            % (r["status"], mask(re.sub(r"\s+", " ", body))[:260]))
    else:
        log("探 /drcom/chkstatus 没回应：HTTP %s %s"
            % (r["status"], (r["error"] or "")[:80]), "WARN")
    return body


def build_selfpost_candidates(portal, info, dcfg, ctx):
    """Dr.COMWebLoginID 那类门户的常见做法：表单**提交给页面自己那个 URL**。"""
    host = urllib.parse.urlparse(portal).hostname or ""
    serip = (dcfg.get("v4serip") or host or "").strip()
    if not serip:
        return []
    ufield = (dcfg.get("authuserfield") or "DDDDD").strip() or "DDDDD"
    pfield = (dcfg.get("authpassfield") or "upass").strip() or "upass"
    user = (ctx.get("username") or "") + (ctx.get("carrier_suffix") or "")
    qu = urllib.parse.quote(user, safe="")
    qp = urllib.parse.quote(ctx.get("password") or "", safe="")

    body_min = "%s=%s&%s=%s&0MKKey=" % (ufield, qu, pfield, qp)
    body_full = ("%s=%s&%s=%s&0MKKey=123456&R1=0&R2=0&R3=0&R6=0&para=00"
                 % (ufield, qu, pfield, qp))
    if ufield != "DDDDD":
        body_min = "DDDDD=%s&upass=%s&0MKKey=" % (qu, qp)
        body_full = ("DDDDD=%s&upass=%s&0MKKey=123456&R1=0&R2=0&R3=0&R6=0&para=00"
                     % (qu, qp))

    page = portal.split("#")[0]
    plain = "http://%s/a79.htm" % serip
    return [
        {"tag": "selfpost-page-min", "url": page, "method": "POST", "body": body_min},
        {"tag": "selfpost-page-full", "url": page, "method": "POST", "body": body_full},
        {"tag": "selfpost-a79-min", "url": plain, "method": "POST", "body": body_min},
        {"tag": "selfpost-a79-full", "url": plain, "method": "POST", "body": body_full},
        {"tag": "selfpost-page-get", "method": "GET", "body": None,
         "url": page + ("&" if "?" in page else "?") + body_min},
    ]


def build_interface_candidates(portal, info, dcfg, ctx):
    """现代 Dr.COM EPortal 的登录 API：/eportal/InterFace.do?method=login。

    ⚠ 本校这套系统上它不存在（回 404「系统发生错误」），只作兜底留着。
    """
    host = urllib.parse.urlparse(portal).hostname or ""
    serip = (dcfg.get("v4serip") or host or "").strip()
    if not serip:
        return []
    try:
        port = int(dcfg.get("authloginport") or 801)
    except ValueError:
        port = 801

    user = (ctx.get("username") or "") + (ctx.get("carrier_suffix") or "")
    pwd = ctx.get("password") or ""

    q = urllib.parse.urlparse(portal).query
    if not q:
        q = "wlanuserip=%s&wlanacname=%s&wlanacip=%s&mac=%s&t=wireless-v2" % (
            ctx.get("wlanuserip") or "", info.get("wlanacname") or "",
            info.get("wlanacip") or ctx.get("wlanacip") or "", ctx.get("mac") or "")
    qs_enc = urllib.parse.quote(q, safe="")

    ssid = (dcfg.get("ssid") or ctx.get("ssid") or "").strip()

    out = []
    paths = ["http://%s:%d/eportal/InterFace.do?method=login" % (serip, port),
             "http://%s/eportal/InterFace.do?method=login" % serip]

    services = [""]
    for h in (info.get("api_hints") or []):
        m = re.search(r"""service["']?\s*[:=]\s*["']([A-Za-z0-9_\-]{1,24})["']""", h)
        if m and m.group(1) not in services:
            services.append(m.group(1))
        m2 = re.search(r"([A-Za-z0-9_\-/.]*InterFace\.do\?method=[A-Za-z_]+)", h)
        if m2:
            rel = m2.group(1)
            if rel.startswith("/"):
                u = "http://%s:%d%s" % (serip, port, rel)
            elif rel.startswith("http"):
                u = rel
            else:
                u = "http://%s:%d/eportal/%s" % (serip, port, rel)
            if u not in paths:
                paths.append(u)
    services = services[:4]          # 最多试 4 个，别拿账号去刷

    for base in paths:
        for svc in services:
            body = ("userId=%s&password=%s&service=%s&queryString=%s"
                    "&operatorPwd=&operatorUserId=&validcode=&passwordEncrypt=false"
                    % (urllib.parse.quote(user, safe=""),
                       urllib.parse.quote(pwd, safe=""),
                       urllib.parse.quote(svc, safe=""), qs_enc))
            out.append({"tag": "interface-login%s" % (("-%s" % svc) if svc else ""),
                        "url": base, "method": "POST", "body": body})
    if ssid:
        q2 = urllib.parse.quote(q + "&ssid=" + ssid, safe="")
        out.append({"tag": "interface-login-ssid", "url": out[0]["url"], "method": "POST",
                    "body": ("userId=%s&password=%s&service=&queryString=%s"
                             "&operatorPwd=&operatorUserId=&validcode=&passwordEncrypt=false"
                             % (urllib.parse.quote(user, safe=""),
                                urllib.parse.quote(pwd, safe=""), q2))})
    seen, uniq = set(), []
    for c in out:
        k = (c["method"], c["url"], c["body"])
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    return uniq


def build_eportal_candidates(portal, info, dcfg, ctx):
    """按哆点门户自己那份配置，拼出老式认证请求（POST DDDDD/upass）。"""
    host = urllib.parse.urlparse(portal).hostname or ""
    serip = (dcfg.get("v4serip") or host or "").strip()
    if not serip:
        return []
    try:
        port = int(dcfg.get("authloginport") or 801)
    except ValueError:
        port = 801
    path = (dcfg.get("authloginpath") or "/eportal/?c=ACSetting&a=Login").strip()
    if not path.startswith("/"):
        path = "/" + path
    ufield = (dcfg.get("authuserfield") or "DDDDD").strip() or "DDDDD"
    pfield = (dcfg.get("authpassfield") or "upass").strip() or "upass"
    acparam = (dcfg.get("authloginparam") or "").strip()

    ip = ctx.get("wlanuserip") or ""
    acname = info.get("wlanacname") or ""
    acip = info.get("wlanacip") or ctx.get("wlanacip") or ""
    mac = ctx.get("mac") or ""
    user = (ctx.get("username") or "") + (ctx.get("carrier_suffix") or "")
    pwd = ctx.get("password") or ""

    base = "http://%s:%d%s" % (serip, port, path)
    base = base + "&" if "?" in base and not base.endswith(("?", "&")) else base

    std = ("protocol=http:&hostname=%s&iTermType=1&wlanuserip=%s&wlanacip=%s"
           "&wlanacname=%s&mac=%s&ip=%s&enAdvert=0&queryACIP=0&loginMethod=1"
           % (serip, ip, acip, acname, mac, ip))

    qu, qp = urllib.parse.quote(user, safe=""), urllib.parse.quote(pwd, safe="")
    body_min = "%s=%s&%s=%s&0MKKey=" % (ufield, qu, pfield, qp)
    body_full = ("%s=%s&%s=%s&R1=0&R2=0&R3=0&R6=0&para=00&0MKKey=123456"
                 "&buttonClicked=undefined&err_flag=undefined"
                 "&username=&password=&user=&cmd=&Login=" % (ufield, qu, pfield, qp))

    out = []

    def add(tag, qs, body):
        url = (base + qs) if qs else base.rstrip("?&")
        out.append({"tag": tag, "url": url,
                    "method": "POST" if body is not None else "GET", "body": body})

    if acparam:
        add("eportal-src-min", acparam, body_min)
        add("eportal-src-full", acparam, body_full)
        add("eportal-src+std", acparam + "&" + std, body_full)
    add("eportal-std-full", std, body_full)
    add("eportal-std-min", std, body_min)
    add("eportal-query-creds", std + "&" + ufield + "=" + qu + "&" + pfield + "=" + qp, None)
    add("eportal-bare-min", "", body_min)
    out.append({"tag": "drcom-root-post-min", "url": "http://%s/" % serip,
                "method": "POST", "body": body_min})
    out.append({"tag": "drcom-root-post-full", "url": "http://%s/" % serip,
                "method": "POST", "body": body_full})
    for hit in (info.get("js_hits") or []):
        lit = hit.get("literal") or ""
        if "c=ACSetting" not in lit and "a=Login" not in lit:
            continue
        q = lit.split("?", 1)[1] if "?" in lit else (lit if lit.startswith("c=") else "")
        q = q.strip().lstrip("?")
        if not q:
            continue
        jurl = "http://%s:%d/eportal/?%s" % (serip, port, q)
        out.append({"tag": "eportal-js-post", "url": jurl, "method": "POST", "body": body_min})
        out.append({"tag": "eportal-js-get", "method": "GET", "body": None,
                    "url": jurl + "&" + ufield + "=" + qu + "&" + pfield + "=" + qp})
    if port != 80:
        alt = base.replace(":%d" % port, "", 1).rstrip("&")
        out.append({"tag": "eportal-port80-min", "url": alt.rstrip("?&"),
                    "method": "POST", "body": body_min})
    return out


# ---------------------------------------------------------------- 前端资源探测

RE_API_HINT = re.compile(
    r"(InterFace\.do[^\"'<>\s\\]{0,140}"
    r"|method=[A-Za-z_][A-Za-z0-9_]{1,40}"
    r"|passwordEncrypt[^,;&\"'\s]{0,24}"
    r"|/eportal/[A-Za-z0-9_.\-/]{0,60}\?[A-Za-z0-9_=&.\-]{0,100}"
    r"|service[\"']?\s*[:=]\s*[\"'][A-Za-z0-9_\-]{0,24}[\"'])")


def probe_assets(portal, html, cfg, force=False):
    """把门户与 EPortal 的前端资源抓下来存盘，并扫出真实 API 线索。

    全部是 GET、不带账号密码 —— 既拿到排障素材，又不会产生哪怕一次失败认证。
    """
    os.makedirs(JS_DIR, exist_ok=True)
    stamp = os.path.join(JS_DIR, ".probed")
    if not force and os.path.exists(stamp):
        log("前端资源已经抓过（logs\\js\\），跳过探测。想重抓用 probe --force。")
        return []

    host = urllib.parse.urlparse(portal).hostname or ""
    port = int(cfg.get("eportal_port") or 801)
    apis, saved = [], []

    pages = [(portal, html)]
    for base in ("http://%s:%d" % (host, port), "http://%s" % host):
        for path in ("/eportal/", "/eportal/index.jsp"):
            u = base + path
            r = http_probe(u, timeout=7)
            if r["body"] and "<script" in r["body"].lower():
                pages.append((r["final_url"] or u, r["body"]))
                p = _save_asset("page-eportal-%s.html"
                                % base.split("//")[1].replace(":", "_"), r["body"])
                if p:
                    saved.append(p)
                break
        if len(pages) > 1:
            break

    for meth in ("loadConfig", "getConfig", "queryUserInfo", "getServices"):
        u = "http://%s:%d/eportal/InterFace.do?method=%s" % (host, port, meth)
        r = http_probe(u, timeout=6)
        if r["body"]:
            p = _save_asset("interface-%s.txt" % meth, r["body"][:200000])
            if p:
                saved.append(p)
            for mm in RE_API_HINT.finditer(r["body"]):
                apis.append(mm.group(0)[:150])

    count = 0
    for base_url, body in pages:
        for mm in RE_API_HINT.finditer(body):
            apis.append(mm.group(0)[:150])
        for m in RE_SCRIPT_SRC.finditer(body):
            if count >= 12:
                break
            url = urllib.parse.urljoin(base_url, m.group(1))
            if not url.lower().startswith("http"):
                continue
            r = http_probe(url, timeout=12)
            if not r["body"]:
                continue
            count += 1
            p = _save_asset("js-%s" % os.path.basename(url.split("?")[0]),
                            r["body"][:2_000_000])
            if p:
                saved.append(p)
            for e in js_excerpts(r["body"], per_key=2, max_total=6):
                apis.append("EXCERPT " + e)
            for mm in RE_API_HINT.finditer(r["body"]):
                apis.append(mm.group(0)[:150])

    uniq = []
    for a in apis:
        if a not in uniq:
            uniq.append(a)
    if uniq:
        log("探到 %d 条接口线索（完整清单见 logs\\js\\）：" % len(uniq))
        for a in uniq[:25]:
            log("    %s" % a[:150])
    else:
        log("没扫到明显的接口线索，但资源已存盘（logs\\js\\）。", "WARN")
    log("前端资源已保存 %d 个文件到 %s" % (len(saved), JS_DIR))
    try:
        with open(stamp, "w", encoding="utf-8") as fh:
            fh.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    except OSError:
        pass
    return uniq


# ---------------------------------------------------------------- 候选编排 / 学习

def _fill(template, ctx):
    out = template
    for key in ("username", "password", "carrier_suffix", "wlanuserip", "wlanacname",
                "wlanacip", "mac", "mac_dash", "ssid"):
        ph = "{%s}" % key
        if ph in out:
            out = out.replace(ph, urllib.parse.quote(str(ctx.get(key) or ""), safe=""))
    return out


def _parametrize(text, ctx):
    """把请求里的账号/密码/IP 换成占位符，存进 learned.json（不落明文）。"""
    if not text:
        return text
    for key in ("username", "password", "wlanuserip", "wlanacip", "wlanacname",
                "mac_dash", "mac"):
        val = ctx.get(key)
        if not val:
            continue
        text = text.replace(urllib.parse.quote(str(val), safe=""), "{%s}" % key)
        text = text.replace(str(val), "{%s}" % key)
    return text


def load_learned():
    if os.path.exists(LEARNED_PATH):
        try:
            with open(LEARNED_PATH, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except Exception:
            pass
    return {"templates": []}


def remember(cand, ctx):
    """把试通的那一整套请求（含 method/body）去掉账号密码后存下来，下次优先用。"""
    item = {
        "tag": cand.get("tag") or "",
        "url": _parametrize(cand.get("url") or "", ctx),
        "method": cand.get("method") or "GET",
        "body": _parametrize(cand.get("body") or "", ctx),
    }
    data = load_learned()
    tpls = [t for t in data.get("templates", [])
            if not (isinstance(t, dict) and t.get("url") == item["url"]
                    and (t.get("body") or "") == item["body"])]
    tpls.insert(0, item)
    data["templates"] = tpls[:5]
    data["last_ok"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    data["last_tag"] = item["tag"]
    save_json(LEARNED_PATH, data)
    log("已记住可用的登录方式（%s），下次优先用它。" % item["tag"])


def _param_value(name, ctx, acname, acip):
    table = {
        "username": ctx["username"], "user": ctx["username"], "account": ctx["username"],
        "ddddd": ctx["username"], "userid": ctx["username"], "user_id": ctx["username"],
        "password": ctx["password"], "pwd": ctx["password"], "passwd": ctx["password"],
        "upass": ctx["password"],
        "wlanuserip": ctx["wlanuserip"], "userip": ctx["wlanuserip"], "ip": ctx["wlanuserip"],
        "wlanacname": acname, "wlanacip": acip, "nasip": acip, "nasname": acname,
        "mac": ctx["mac"], "usermac": ctx["mac"], "clientmac": ctx["mac"],
        "t": "wireless-v2", "js": "1", "submit": "Login", "vlan": "0", "vlanid": "0",
        "0mkkey": "", "para": "00", "r1": "0", "r2": "0", "r3": "0", "r6": "0",
        "ssid": ctx["ssid"], "url": "", "nasid": "", "queryString": "",
    }
    for key, val in table.items():
        if name.lower() == key:
            return val
    hidden = ctx.get("hidden") or {}
    if name in hidden:
        return hidden[name]
    return ""


def build_candidates(portal, info, ctx):
    """拼出一串候选登录请求，按「最可能成功」排序。"""
    parsed = urllib.parse.urlparse(portal)
    host = parsed.netloc
    scheme = parsed.scheme or "http"
    base = "%s://%s" % (scheme, host)
    ip = ctx["wlanuserip"]
    acname = info.get("wlanacname") or ""
    acip = info.get("wlanacip") or ctx.get("wlanacip") or ""
    u = urllib.parse.quote(ctx["username"], safe="")
    p = urllib.parse.quote(ctx["password"], safe="")
    mac = ctx["mac"]
    macd = ctx["mac_dash"]

    cands = []

    # 0) 上次学到的（最优先，含 method/body）
    for tpl in load_learned().get("templates", []):
        if isinstance(tpl, str):                      # 兼容旧格式
            tpl = {"url": tpl, "method": "GET", "body": ""}
        url = _fill(tpl.get("url") or "", ctx)
        body = _fill(tpl.get("body") or "", ctx)
        if url:
            cands.append({"tag": "learned", "url": url,
                          "method": tpl.get("method") or "GET",
                          "body": body or None})

    # 0) ★ 真接口：/eportal/portal/login（XOR 加密参数）
    cands += build_eportal_portal_login_candidates(portal, info, ctx.get("dcfg") or {}, ctx)

    # 1) Dr.COM /drcom/login（JSONP）—— 兜底
    cands += build_drcom_jsonp_candidates(portal, info, ctx.get("dcfg") or {}, ctx)

    # 2) 从门户 JS（a41.js 之类）里还原出来的真实请求
    cred_fields = {"username", "user", "account", "ddddd", "upass", "password",
                   "pwd", "userid", "user_account", "user_password"}
    for tpl in info.get("js_templates", []):
        params = tpl.get("params") or []
        if not any(str(x).lower() in cred_fields for x in params):
            continue
        path = tpl["path"]
        if path.startswith("http"):
            url = path
        elif path.startswith("/"):
            url = base + path
        else:
            url = base + "/" + path
        qs = "&".join("%s=%s" % (n, urllib.parse.quote(
            str(_param_value(n, ctx, acname, acip)), safe="")) for n in tpl["params"])
        if not qs:
            continue
        target = url if "?" not in url else url.split("?")[0]
        cands.append({"tag": "page-js", "method": "GET", "body": None,
                      "url": target + "?" + qs})

    # 2) Dr.COMWebLoginID 经典写法：表单提交给页面自己那个 URL
    cands += build_selfpost_candidates(portal, info, ctx.get("dcfg") or {}, ctx)

    # 3) 现代 Dr.COM EPortal 接口（本校实测不存在，兜底）
    cands += build_interface_candidates(portal, info, ctx.get("dcfg") or {}, ctx)

    # 4) 老式 Dr.COM 哆点 eportal（门户自报接口）
    cands += build_eportal_candidates(portal, info, ctx.get("dcfg") or {}, ctx)

    # 5) 老式城市热点 /login 形态（兜底）
    common_tail = "username=%s&password=%s" % (u, p)
    legacy = [
        ("std-a", "%s/login?wlanuserip=%s&wlanacname=%s&wlanacip=%s&%s"
         % (base, ip, acname, acip, common_tail)),
        ("std-b", "%s/login?wlanuserip=%s&wlanacname=%s&wlanacip=%s&mac=%s&t=wireless-v2&%s"
         % (base, ip, acname, acip, mac, common_tail)),
        ("std-c", "%s/login?wlanuserip=%s&wlanacname=%s&wlanacip=%s&mac=%s&t=wireless-v2&%s&submit=Login"
         % (base, ip, acname, acip, mac, common_tail)),
        ("std-d", "%s/login?%s&wlanuserip=%s&wlanacip=%s&wlanacname=%s&mac=%s&t=wireless-v2&js=1&submit=Login"
         % (base, common_tail, ip, acip, acname, mac)),
        ("std-e", "%s/login?wlanuserip=%s&wlanacname=%s&wlanacip=%s&mac=%s&%s&t=wireless-v2"
         % (base, ip, acname, acip, macd, common_tail)),
    ]
    if host and ":" not in host:
        legacy.append(("std-8080",
                       "%s:8080/login?wlanuserip=%s&wlanacname=%s&wlanacip=%s&mac=%s&t=wireless-v2&%s"
                       % (base, ip, acname, acip, mac, common_tail)))
    for tag, url in legacy:
        cands.append({"tag": tag, "url": url, "method": "GET", "body": None})

    out, seen = [], set()
    for c in cands:
        key = (c["method"], c["url"], c.get("body") or "")
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


# ---------------------------------------------------------------- 抓认证页

def _looks_like_portal(info, html):
    if info.get("wlanuserip") or info.get("js_templates"):
        return True
    for kw in ("wlanuserip", "authloginpath", "Dr.COMWebLoginID", "上网登录",
               "认证", "login", "Dr.COM", "城市热点", "eportal"):
        if kw.lower() in (html or "").lower():
            return True
    return False


def dump_capture(portal, html, info, tag="portal"):
    os.makedirs(LOG_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(LOG_DIR, "%s-%s.html" % (tag, stamp))
    with open(path, "w", encoding="utf-8", errors="replace") as fh:
        fh.write("<!-- portal_url: %s -->\n" % mask(portal))
        fh.write(html)
    log("认证页原文已保存：%s" % path)
    return path


def discover_portal(cfg, my_ip, want_dump=False):
    """找出认证页 URL + 页面内容。返回 (portal_url, html, info)。"""
    tried = []

    # A. 靠系统的劫持跳转（最真实）
    for seed in (URL_NCSI_REDIRECT, URL_PORTAL_PROBE, "http://1.1.1.1/"):
        r = http_probe(seed, timeout=5, max_hops=3)
        chain = [a for a, _ in r["hops"]]
        if r["hops"]:
            log("探测 %s -> 跳转链：%s"
                % (seed, mask(" -> ".join(chain + [r["final_url"]]))))
        if r["final_url"] and r["final_url"] != seed and r["body"]:
            portal = r["final_url"]
            rr = http_probe(portal, timeout=6)
            html = rr["body"] or r["body"]
            info = parse_portal(portal, html)
            if _looks_like_portal(info, html):
                return portal, html, info
        tried.append((seed, r.get("error") or r.get("status")))

    # B. 直接敲已知门户地址，并带上自己的 IP
    path = (cfg.get("portal_path") or "a79.htm").lstrip("/")
    for hint in (cfg.get("portal_hints") or []):
        if not tcp_open(hint, 80, timeout=2):
            tried.append((hint, "80 端口不通"))
            continue
        hop_ip = local_ip_for(hint) or my_ip or ""
        for p in ("/%s" % path, "/",
                  "/%s?wlanuserip=%s&wlanacname=&wlanacip=%s"
                  % (path, hop_ip, cfg.get("ac_ip_hint") or "")):
            url = "http://%s%s" % (hint, p)
            r = http_probe(url, timeout=6)
            if r["body"]:
                info = parse_portal(r["final_url"] or url, r["body"])
                if _looks_like_portal(info, r["body"]):
                    return r["final_url"] or url, r["body"], info
            tried.append((url, r.get("error") or r.get("status")))

    log("没能找到认证页。试过的入口：%s" % mask(json.dumps(tried, ensure_ascii=False)), "WARN")
    return "", "", {}


# ---------------------------------------------------------------- 主流程

def do_login(cfg, portal, info, my_ip, attempt_dump=True):
    """按候选依次尝试，成功返回 True。"""
    if not my_ip and portal:
        my_ip = local_ip_for(urllib.parse.urlparse(portal).hostname or "223.5.5.5")
    mac = wlan_mac()
    dcfg = parse_drcom_config(info.get("_html") or "")
    # 当前 AC：门户自报的服务器 IP（页面/chkstatus 里的 v4serip），没有就用认证页 host
    serip = (dcfg.get("v4serip") or urllib.parse.urlparse(portal).hostname or "").strip()
    home_portal = ((cfg.get("portal_hints") or [""])[0] or "").strip()
    home_ac = (cfg.get("ac_ip_hint") or "").strip()
    redirect_acip = (info.get("wlanacip") or "").strip()
    # 漫游判定：当前 AC 不是配置里的主 AC，且跳转 URL 没带 wlanacip。
    # 这时绝不能把主 AC 的 IP（10.168.6.9）硬塞给别的 AC —— 那会被回「账号或密码错误」。
    roamed = bool(serip and home_portal and serip != home_portal and not redirect_acip)
    if redirect_acip:
        wlanacip = redirect_acip
    elif roamed:
        wlanacip = ""          # 发空值，让门户按自己所属 AC 推断
    else:
        wlanacip = home_ac
    ctx = {
        "username": cfg.get("username", ""),
        "password": cfg.get("password", ""),
        "carrier_suffix": cfg.get("carrier_suffix") or "",
        "wlanuserip": info.get("wlanuserip") or my_ip or "",
        "wlanacname": info.get("wlanacname") or "",
        "wlanacip": wlanacip,
        "mac": mac.replace("-", ""),
        "mac_dash": mac,
        "ssid": cfg.get("ssid", ""),
        "hidden": info.get("inputs") or {},
        "dcfg": dcfg,
        "eportal_port": cfg.get("eportal_port") or 801,
        "js_version": cfg.get("js_version") or "4.2.2",
        "account_prefix": cfg.get("account_prefix") if cfg.get("account_prefix") is not None
                          else ",0,",
        "roamed": roamed,
        "home_ac": home_ac,
        "home_portal": home_portal,
        "redirect_acip": redirect_acip,
        "serip": serip,
    }
    if dcfg.get("v46ip") and not info.get("wlanuserip"):
        ctx["wlanuserip"] = dcfg["v46ip"].strip()
    # ⚠ ss5 是「客户端 IP」不是 AC IP —— 旧版拿它兜底 wlanacip 是错的，已删除。
    if roamed:
        log("漫游到非主 AC：当前门户=%s（主 AC=%s / %s）。wlan_ac_ip 改发空值由门户推断，"
            "不再硬塞 %s（那正是之前『账号或密码错误』死循环的根因）。"
            % (serip, home_portal, home_ac, home_ac), "WARN")

    log("本机校园网 IP=%s  MAC=%s  认证页=%s" % (ctx["wlanuserip"], mac or "?", mask(portal)))
    if dcfg.get("authloginpath"):
        log("门户自报接口：%s:%s%s  账号字段=%s 密码字段=%s 附加=%s"
            % (dcfg.get("v4serip", "?"), dcfg.get("authloginport", "?"),
               dcfg.get("authloginpath"), dcfg.get("authuserfield"),
               dcfg.get("authpassfield"), dcfg.get("authloginparam") or "(无)"))
    log("服务类型后缀 carrier_suffix=%r" % ctx["carrier_suffix"])

    for hit in (info.get("js_hits") or [])[:8]:
        log("门户 JS 线索（%s）：%s"
            % (os.path.basename(hit["js"]), mask(hit["literal"])[:220]))

    # 防锁号退避：同一门户上次明确拒了账号/密码，短时间内不再重试（避免每分钟刷到锁号）
    bp = _read_badpwd()
    if bp and bp.get("fp") and bp.get("fp") != _badpwd_fingerprint(cfg):
        log("检测到 username/password 已变动，清除旧的门户退避标记。")
        _clear_badpwd()
        bp = None
    if serip and bp and bp.get("host") == serip:
        age = time.time() - float(bp.get("ts") or 0)
        if 0 <= age < BADPWD_BACKOFF_SEC:
            log("上次在门户 %s 被明确拒绝（账号/密码或 AC 参数），%d 分钟内不再重试以免锁号。"
                "请核对 config.json 的 username/password，或先手动登录一次。"
                % (serip, max(1, int((BADPWD_BACKOFF_SEC - age) / 60))), "ERROR")
            return False

    cands = build_candidates(portal, info, ctx)
    log("准备了 %d 个候选登录方式，开始尝试…" % len(cands))

    badpwd_n = 0
    for idx, cand in enumerate(cands, 1):
        tag, url = cand["tag"], cand["url"]
        method = cand.get("method") or "GET"
        body_in = cand.get("body")
        r = http_probe(url, timeout=8, headers={"Referer": portal}, data=body_in)
        time.sleep(1.5)
        online, detail, _ = net_status(timeout=4)
        body = r["body"] or ""

        found_res, res_val, res_msg = parse_jsonp_result(body)
        ok_mark = (found_res and str(res_val).strip().lower() in ("1", "true", "ok", "success")) \
            or (bool(body) and any(k.lower() in body.lower() for k in DRCOM_SUCCESS_MARK))
        fail_mark = found_res and str(res_val).strip().lower() in ("0", "false", "fail")

        if not online and ok_mark:
            log("  服务端回了成功标志，再等 2 秒确认…")
            time.sleep(2)
            online, detail, _ = net_status(timeout=4)

        if fail_mark:
            log("  服务端明确回了失败：result=%s msg=%s"
                % (res_val, mask(res_msg)[:120]), "WARN")

        if online:
            _clear_badpwd()
            looks_like_error = any(k in body for k in
                                   ("Bad request", "系统发生错误", "页面错误",
                                    "Error code", "404 Not Found", "500 Internal"))
            if ok_mark and not looks_like_error:
                log("★ 登录成功（第 %d/%d 个候选，方式 %s，%s）：%s"
                    % (idx, len(cands), tag, method, mask(url)))
                if cand.get("no_cache"):
                    log("  （这套参数是 XOR 密文、且绑定当前 IP，不写进 learned.json，每次现算）")
                else:
                    remember(cand, ctx)
            else:
                # 网络通了不等于「是这次请求促成的」：人可能刚好手动登了。
                why = "响应本身就是报错页" if looks_like_error else "服务端没回成功标志"
                log("网络现在通了，但%s —— 无法确认是这次请求促成的。" % why, "WARN")
                log("→ 如果你刚手动登录过，那不算脚本的功劳；这条也不会写进 learned.json。", "WARN")
                log("→ 本次响应：%s" % mask(_drcom_message(body))[:160], "WARN")
                if attempt_dump:
                    dump_capture(url, body, info, tag="unattributed-ok")
            return True

        log("候选 %d/%d（%s，%s）没通：HTTP %s %s | %s"
            % (idx, len(cands), tag, method, r["status"], (r["error"] or "")[:60], detail))

        if r["status"] and bad_password_hint(body):
            badpwd_n += 1
            if ctx.get("roamed") and badpwd_n <= ROAMED_MAX_BADPWD:
                log("  漫游 AC（%s）回账号/密码错误，多半是 AC 参数不匹配而非密码错；"
                    "试下一个修正候选（第 %d 次拒绝，上限 %d）…"
                    % (serip, badpwd_n, ROAMED_MAX_BADPWD), "WARN")
                if attempt_dump and body:
                    dump_capture(url, body, info, tag="resp-%s" % tag)
            else:
                log("服务端明确说账号或密码不对：%s" % mask(_drcom_message(body)), "ERROR")
                log("已立刻停手（不再试后面的组合），免得把账号刷到锁定。", "ERROR")
                log("→ 请核对 config.json 里的 username / password 后重跑。", "ERROR")
                _write_badpwd(serip, _drcom_message(body), cfg)
                if attempt_dump:
                    dump_capture(url, body, info, tag="badpassword")
                return False

        if body:
            msg = _drcom_message(body)
            if msg:
                log("  服务端回应：%s" % mask(msg), "WARN")
        if idx <= 5 and body:
            dump_capture(url, body, info, tag="resp-%s" % tag)

    if attempt_dump and portal:
        dump_capture(portal, info.get("_html", ""), info, tag="portal-failed")
    return False


def probe_while_online(cfg):
    """已经在线时也把门户前端资源收一份（零认证风险）。"""
    if os.path.exists(os.path.join(JS_DIR, ".probed")):
        return False
    path = (cfg.get("portal_path") or "a79.htm").lstrip("/")
    for hint in (cfg.get("portal_hints") or []):
        if not tcp_open(hint, 80, timeout=2):
            continue
        ip = local_ip_for(hint) or ""
        url = ("http://%s/%s?wlanuserip=%s&wlanacname=&wlanacip=%s"
               % (hint, path, ip, cfg.get("ac_ip_hint") or ""))
        r = http_probe(url, timeout=7)
        if not r["body"]:
            continue
        html, real = r["body"], (r["final_url"] or url)
        log("（已经在线，顺手把门户资源和登录 JS 收一份）")
        hits, tpls, exc = harvest_js(real, html)
        for e in exc[:8]:
            log("    JS：%s" % mask(e)[:300])
        for t in tpls[:8]:
            log("    模板：%s ? %s" % (t.get("path"), "&".join(t.get("params") or [])))
        for h in hits[:10]:
            log("    线索：%s" % mask(h["literal"])[:200])
        dump_capture(real, html, {}, tag="portal-online")
        probe_assets(real, html, cfg)
        return True
    log("（已经在线，但门户地址当前不可达，没收到资源）", "WARN")
    return False


def ensure_online(cfg, capture_only=False, force_dump=False, switch=True,
                  only_when_offline=None):
    """一次完整的「连 WiFi -> 认证」流程。

    返回：
      "ok"       —— 现在能上网了（本来就在线，或刚登录成功）
      "already"  —— 本来就有网，按「只在断网时动手」直接放行、零动作
      "skipped"  —— 不在校园网，按设计不动手（不算失败）
      "failed"   —— 动手了但没成功
      "captured" —— 只抓了页面（--capture / capture 子命令）

    only_when_offline：默认读 config.json 的 only_when_offline（缺省 True）。
    为 True 时先测「这台机器有没有网」—— 热点、有线、已认证校园网任一路通，
    就直接返回 "already"，连接逻辑一步都不走，更不会切 WiFi。
    """
    if only_when_offline is None:
        only_when_offline = bool(cfg.get("only_when_offline", True))
    if only_when_offline and not capture_only and not force_dump:
        if internet_available(timeout=int(cfg.get("request_timeout_sec") or 5)):
            log("现在本来就能上网（热点 / 有线 / 已认证校园网都算），"
                "按「只在断网时启动」的设定，这次一步都不动。")
            return "already"

    campus = cfg.get("ssid", "")
    if not config_filled(cfg):
        log("提示：config.json 里还没有账号密码 —— 现在只能检查网络，没法完成登录。", "WARN")
    state, why = campus_state(cfg)
    if switch and cfg.get("switch_wifi", True):
        if state == "no":
            log("当前不在校园网（%s），先切到 %s。" % (why, campus))
            if not wifi_connect(campus, cfg=cfg):
                log("WiFi 没连上，先不登录。", "WARN")
                return "failed"
            time.sleep(2)
    elif not switch and state == "no":
        log("现在不在校园网（%s），常驻模式不自动切换，跳过。" % why)
        return "skipped"

    online, detail, portal_url = net_status()
    if online:
        log("网络已通（%s），无需登录。" % detail)
        if state != "no":
            probe_while_online(cfg)
        return "ok"

    log("当前未认证：%s" % detail)

    if not config_filled(cfg):
        log("config.json 里的 username / password 还没填，没法登录。", "ERROR")
        log("先跑：python autologin.py setup", "ERROR")
        return "failed"

    my_ip = local_ip_for("223.5.5.5") or ""
    log("本机 IP：%s；本机全部 IPv4：%s" % (my_ip, ", ".join(all_local_ipv4())))

    portal, html, info = ("", "", {})
    if portal_url:
        r = http_probe(portal_url, timeout=6)
        portal, html = (r["final_url"] or portal_url), r["body"]
        info = parse_portal(portal, html)
    if not _looks_like_portal(info, html):
        portal, html, info = discover_portal(cfg, my_ip, want_dump=force_dump)

    if not portal:
        log("找不到认证页。可能不在校园网信号里，或者认证系统换了地址。", "ERROR")
        log("把 logs\\ 整个文件夹发给帮你配的人就能修。", "ERROR")
        return "failed"

    js_hits, js_tpls, js_exc = harvest_js(portal, html)
    info["js_hits"] = js_hits
    info["js_excerpts"] = js_exc

    # ★ 关键：拿 EPortal 的方案配置。没有 program_index/page_index，
    #   /drcom/login 一定会被 AC 拒（实测 result:0）。
    try:
        info["eportal_cfg"] = fetch_eportal_config(portal, cfg)
    except Exception as exc:
        log("取 EPortal 方案配置失败：%s" % exc, "WARN")
        info["eportal_cfg"] = {}
    if js_exc:
        log("门户 JS 里的登录相关代码（%d 段）：" % len(js_exc))
        for e in js_exc:
            log("    %s" % mask(e)[:300])
    if js_tpls:
        info["js_templates"] = (info.get("js_templates") or []) + js_tpls
        seen_paths, uniq = set(), []
        for t in info["js_templates"]:
            k = t.get("path")
            if k not in seen_paths:
                seen_paths.add(k)
                uniq.append(t)
        info["js_templates"] = uniq
        log("从门户/JS 里还原出 %d 个认证请求模板。" % len(uniq))
    for hit in js_hits[:10]:
        log("JS 线索（%s）：%s"
            % (os.path.basename(hit["js"]), mask(hit["literal"])[:220]))

    info["_html"] = html
    if force_dump or capture_only:
        dump_capture(portal, html, info)
        log("解析结果：%s" % json.dumps(
            {k: v for k, v in info.items() if k != "_html"}, ensure_ascii=False)[:800])

    if capture_only:
        log("（只抓页面，不做登录）")
        return "captured"

    info["api_hints"] = probe_assets(portal, html, cfg, force=bool(force_dump))
    probe_drcom_endpoint(portal, info, parse_drcom_config(html), {})

    if do_login(cfg, portal, info, my_ip):
        return "ok"

    log("所有候选方式都失败了。", "ERROR")
    log("把 logs\\ 整个文件夹发给帮你配的人（里面有认证页原文和每次尝试的回应）。", "ERROR")
    return "failed"


# ---------------------------------------------------------------- 命令实现

def _read_password(prompt="密码（输入时不显示）："):
    """交互终端里不回显；stdin 被重定向（管道/脚本）时退回明文 input()，避免卡死。

    ⚠ Windows 上 getpass() 是直接读控制台的：stdin 被重定向时它会一直等键盘，
    所以必须先判断 isatty，否则脚本调用会永久挂起。
    """
    try:
        if sys.stdin is not None and sys.stdin.isatty() and sys.stdout is not None:
            return getpass.getpass(prompt)
    except Exception:
        pass
    print("（当前输入不是交互终端，密码会明文显示；更安全的做法是直接编辑 config.json）")
    return input("密码：")


def cmd_setup(cfg, force=False):
    """第一次用：交互式填账号密码，生成 config.json。"""
    if config_filled(cfg) and not force:
        log("config.json 已经有账号密码了（%s）。" % _mask_user(cfg.get("username")))
        log("想重新填：python autologin.py setup --force")
        return EXIT_OK

    print("=" * 60)
    print(" 校园网自动认证 · 首次配置")
    print(" 填写你**自己**的校园网账号（学号）和密码")
    print("=" * 60)
    try:
        user = input("学号/账号：").strip()
        pwd = _read_password().strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消，什么都没改。")
        return EXIT_FAIL

    if not user or not pwd:
        print("账号或密码为空，未保存。")
        return EXIT_FAIL

    print("\n你的上网套餐（登录页那个「请选择运营商」）：")
    for i, (suffix, name) in enumerate(CARRIER_CHOICES, 1):
        print("  %d) %s%s" % (i, name, ("  -> %s" % suffix) if suffix else ""))
    raw = input("选一个 [1]：").strip() or "1"
    try:
        suffix = CARRIER_CHOICES[int(raw) - 1][0]
    except (ValueError, IndexError):
        suffix = CARRIER_CHOICES[0][0]
        print("没看懂，用默认：%s" % (suffix or "(无后缀)"))

    try:
        ssid = input("校园 WiFi 名 [%s]：" % cfg.get("ssid")).strip() or cfg.get("ssid")
        hint = input("认证页 IP [%s]：" % (cfg.get("portal_hints") or [""])[0]).strip()
    except (EOFError, KeyboardInterrupt):
        ssid, hint = cfg.get("ssid"), ""

    new = dict(cfg)
    new.update({"username": user, "password": pwd, "carrier_suffix": suffix,
                "ssid": ssid})
    if hint:
        new["portal_hints"] = [hint] + [h for h in (cfg.get("portal_hints") or [])
                                        if h != hint]
    if save_json(CONFIG_PATH, new):
        print("\n已保存到 %s" % CONFIG_PATH)
        print("  账号：%s" % _mask_user(user))
        print("  密码：******（只存在本机这个文件里，不会写进日志）")
        print("  套餐：%s（后缀 %r）" % (_carrier_name(suffix), suffix))
        print("\n下一步：python autologin.py check   先做环境预检")
        print("       再双击 一键连接.bat          试一次真登录")
        return EXIT_OK
    return EXIT_CONFIG


def _mask_user(user):
    user = str(user or "")
    if len(user) <= 4:
        return user[:1] + "***"
    return user[:3] + "***" + user[-2:]


def _carrier_name(suffix):
    for s, n in CARRIER_CHOICES:
        if s == suffix:
            return n
    return "自定义"


def _status_data(cfg):
    online, detail, portal = net_status()
    ips = all_local_ipv4()
    state, why = campus_state(cfg)
    ssid = current_ssid()
    learned = load_learned()
    return {
        "version": VERSION,
        "online": bool(online),
        "detail": detail,
        "portal": portal or "",
        "ssid": ssid,
        "campus_ssid_configured": cfg.get("ssid"),
        "on_campus": {"yes": True, "no": False, "unknown": None}[state],
        "on_campus_reason": why,
        "ipv4": ips,
        "campus_ip": [ip for ip in ips
                      if any(ip.startswith(p) for p in (cfg.get("campus_ip_prefixes") or []))],
        "config_filled": config_filled(cfg),
        "username_masked": _mask_user(cfg.get("username")),
        "carrier_suffix": cfg.get("carrier_suffix") or "",
        "learned_templates": len(learned.get("templates") or []),
        "last_ok": learned.get("last_ok") or "",
        "watcher_pid": _watcher_pid(),
        "log": LOG_PATH,
    }


def cmd_status(cfg, as_json=False):
    data = _status_data(cfg)
    if as_json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return EXIT_OK if data["online"] else EXIT_FAIL
    log("WiFi：%s" % (data["ssid"] or "(读不到，可能权限受限)"))
    log("是否校园网：%s（%s）"
        % ({True: "是", False: "否", None: "判不出来"}[data["on_campus"]],
           data["on_campus_reason"]))
    log("IPv4：%s" % (", ".join(data["ipv4"]) or "(无)"))
    log("网络：%s（%s）" % ("已认证 ✓" if data["online"] else "未认证 ✗", data["detail"]))
    if data["portal"]:
        log("认证页：%s" % data["portal"])
    if not data["config_filled"]:
        log("配置：账号密码还没填（python autologin.py setup）", "WARN")
    else:
        log("配置：%s  套餐后缀=%r" % (data["username_masked"], data["carrier_suffix"]))
    if data["learned_templates"]:
        log("已学会 %d 个登录方式（最近成功：%s）"
            % (data["learned_templates"], data["last_ok"] or "?"))
    if data["watcher_pid"]:
        log("常驻进程：PID %s 在跑" % data["watcher_pid"])
    return EXIT_OK if data["online"] else EXIT_FAIL


def _watcher_pid():
    if not os.path.exists(LOCK_PATH):
        return None
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as fh:
            pid = int((fh.read() or "0").strip() or 0)
    except Exception:
        return None
    return pid if pid and _pid_alive(pid) else None


def cmd_watch(cfg, only_when_offline=True):
    if not config_filled(cfg):
        log("config.json 里的 username / password 还没填，常驻没法工作。", "ERROR")
        log("先跑一次：python autologin.py setup", "ERROR")
        return EXIT_CONFIG
    if os.path.exists(LOCK_PATH):
        try:
            with open(LOCK_PATH, "r", encoding="utf-8") as fh:
                old = int((fh.read() or "0").strip() or 0)
            if old and _pid_alive(old):
                log("已经有一个常驻进程在跑（PID %d），本次退出。" % old, "WARN")
                return EXIT_OK
        except Exception:
            pass
    with open(LOCK_PATH, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))

    interval = max(3, int(cfg.get("watch_interval_sec") or 8))
    min_relogin = max(5, int(cfg.get("watch_min_relogin_sec") or 20))
    log("=" * 60)
    log("常驻监控启动：每 %d 秒看一眼；只有断网才动手（最短重登间隔 %ds）"
        % (interval, min_relogin))
    if only_when_offline:
        log("闸门：只要还有任何一路网络能用（热点/有线/已认证），就完全不碰 WiFi、不重登。")
    log("日志：%s" % LOG_PATH)
    fails, last_try, off_campus_noted, online_noted = 0, 0.0, False, False
    try:
        while True:
            try:
                # 0) 断网闸门：只要还有任何一路网能用，就绝不碰 WiFi、绝不重登
                if only_when_offline and internet_available(timeout=4):
                    if not online_noted:
                        log("现在有网（热点 / 有线 / 已认证校园网都算），待机中：不切换、不登录。")
                        online_noted = True
                    fails = 0
                    time.sleep(max(interval, 15))
                    continue
                if online_noted:
                    log("检测到已经断网，开始接管。")
                    online_noted = False

                # 1) 先看是不是在校园网：不在就安静等着，不折腾也不刷日志
                state, why = campus_state(cfg)
                if state == "no":
                    if not off_campus_noted:
                        log("现在不在校园网（%s），先待机，等你连上 %s 我自动接管。"
                            % (why, cfg.get("ssid", "校园网")))
                        off_campus_noted = True
                    fails = 0
                    time.sleep(max(interval, 30))
                    continue
                if off_campus_noted:
                    log("检测到已回到校园网，开始接管。")
                    off_campus_noted = False

                online, detail, _ = net_status(timeout=4)
                if online:
                    if fails:
                        log("网络恢复 ✓")
                    fails = 0
                else:
                    if time.time() - last_try < min_relogin:
                        time.sleep(interval)
                        continue
                    last_try = time.time()
                    log("检测到掉线（%s），尝试自动重登…" % detail)
                    status = ensure_online(cfg, switch=False, only_when_offline=False)
                    if status in ("ok", "skipped"):
                        fails = 0
                    else:
                        fails += 1
                        log("重登失败第 %d 次。" % fails, "WARN")
                        if fails >= 5:
                            log("连续失败 5 次，退避 5 分钟再试（大概率是账号密码不对）。",
                                "ERROR")
                            time.sleep(300)
                            fails = 0
                            continue
                time.sleep(interval)
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                # 后台服务不能因为一次异常就悄悄死掉
                log("常驻循环出错（%s: %s），10 秒后继续。"
                    % (type(exc).__name__, exc), "ERROR")
                time.sleep(10)
    except KeyboardInterrupt:
        log("收到中断，常驻退出。")
    finally:
        try:
            os.remove(LOCK_PATH)
        except OSError:
            pass
    return EXIT_OK


def cmd_stop():
    """把常驻进程停掉（按 watch.lock 里的 PID）。"""
    if not os.path.exists(LOCK_PATH):
        log("没有找到常驻进程记录（watch.lock 不存在），它大概没在跑。")
        return EXIT_OK
    try:
        with open(LOCK_PATH, "r", encoding="utf-8") as fh:
            pid = int((fh.read() or "0").strip() or 0)
    except Exception:
        pid = 0
    if not pid:
        log("watch.lock 里没有有效 PID。", "WARN")
        return EXIT_FAIL
    if not _pid_alive(pid):
        log("常驻进程（PID %d）已经不在了，清理记录。" % pid)
        try:
            os.remove(LOCK_PATH)
        except OSError:
            pass
        return EXIT_OK
    run_text(["taskkill", "/PID", str(pid), "/T", "/F"], timeout=15)
    time.sleep(1)
    if _pid_alive(pid):
        log("杀掉 PID %d 失败，请手动在任务管理器里结束 pythonw.exe。" % pid, "ERROR")
        return EXIT_FAIL
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass
    log("已停止常驻进程（PID %d）。" % pid)
    return EXIT_OK


def cmd_logout(cfg):
    """主动下线，好让「未认证」这个状态出现（测自动登录必须处于未认证）。"""
    online, detail, portal = net_status()
    if not online and "劫持" not in detail:
        log("本来就还没认证（%s），不用下线。" % detail)
        return EXIT_OK
    ac, ip = "", ""
    for hint in (cfg.get("portal_hints") or []):
        if tcp_open(hint, 80, timeout=2):
            ac = hint
            ip = local_ip_for(hint) or ""
            break
    if not ac:
        log("找不到认证服务器，无法下线（可能不在校园网里）。", "ERROR")
        return EXIT_FAIL
    mac = wlan_mac().replace("-", "")
    rnd = str(int(time.time() * 1000) % 9000 + 1000)
    port = int(cfg.get("eportal_port") or 801)
    cands = [
        ("注销页配置(%d+url=drappall)" % port,
         "http://%s:%d/eportal/?c=ACSetting&a=Logout&ver=1.0&url=drappall" % (ac, port)),
        ("drcom-logout",
         "http://%s/drcom/logout?callback=dr1003&DDDDD=%s&upass=%s&wlanuserip=%s"
         "&wlanacip=%s&mac=%s&v=%s&lang=zh&jsVersion=4.X"
         % (ac, urllib.parse.quote(cfg.get("username") or "", safe=""),
            urllib.parse.quote(cfg.get("password") or "", safe=""), ip,
            cfg.get("ac_ip_hint") or "", mac, rnd)),
        ("eportal-acsetting-logout-80",
         "http://%s/eportal/?c=ACSetting&a=Logout&ver=1.0&url=drappall" % ac),
    ]
    for tag, url in cands:
        r = http_probe(url, timeout=7)
        log("下线请求（%s）：HTTP %s | %s"
            % (tag, r["status"], mask(re.sub(r"\s+", " ", r["body"] or ""))[:160]))
        time.sleep(2)
        still, d2, _ = net_status()
        if not still:
            log("已下线（%s）✓ 现在可以跑一键连接测自动登录了。" % d2)
            return EXIT_OK
    log("试了几个下线接口都还在线。可以手动打开认证页点「我要下线」。", "WARN")
    return EXIT_FAIL


def cmd_check(cfg, as_json=False):
    """预检：环境 / 配置 / 门户可达性。不提交任何凭据。"""
    rows = []

    def add(name, ok, detail, hard=True):
        rows.append({"check": name, "ok": bool(ok), "detail": str(detail)[:300],
                     "hard": hard})

    ver = "%d.%d.%d" % sys.version_info[:3]
    add("python>=3.8", sys.version_info >= (3, 8), "Python %s (%s)" % (ver, sys.executable))
    add("os=windows", os.name == "nt", "os.name=%s" % os.name)
    add("config.json 存在", os.path.exists(CONFIG_PATH),
        CONFIG_PATH if os.path.exists(CONFIG_PATH) else "没有这个文件，先跑 setup")
    add("账号密码已填", config_filled(cfg),
        _mask_user(cfg.get("username")) if config_filled(cfg) else "username/password 为空")
    ssid = current_ssid()
    add("能读 WiFi 名", bool(ssid), ssid or "netsh 读不到（无权限时正常，会退回按 IP 网段判断）",
        hard=False)
    state, why = campus_state(cfg)
    add("在校园网内", state != "no",
        why, hard=False)
    reach = [(h, tcp_open(h, 80, timeout=2)) for h in (cfg.get("portal_hints") or [])]
    add("认证页可达", any(ok for _, ok in reach),
        ", ".join("%s:%s" % (h, "通" if ok else "不通") for h, ok in reach), hard=False)
    online, detail, _ = net_status()
    add("已能上网", online, detail, hard=False)

    hard_fail = [r for r in rows if r["hard"] and not r["ok"]]
    if as_json:
        print(json.dumps({"ok": not hard_fail, "checks": rows}, ensure_ascii=False, indent=2))
    else:
        for r in rows:
            mark = "OK  " if r["ok"] else ("FAIL" if r["hard"] else "warn")
            log("[%s] %-14s %s" % (mark, r["check"], r["detail"]))
        if hard_fail:
            log("预检没过：%s" % ", ".join(r["check"] for r in hard_fail), "ERROR")
            log("按上面的 FAIL 项处理；账号密码没填就先 python autologin.py setup", "ERROR")
        else:
            log("预检通过。下一步：双击 一键连接.bat，或 python autologin.py")
    return EXIT_CONFIG if hard_fail else EXIT_OK


def cmd_doctor(cfg, as_json=False):
    """诊断 + 恢复：连校园网 -> 问 AC -> 注销 -> 试登录 -> 恢复原 WiFi。

    设计要点：**无论中途出什么错，最后都会把 WiFi 切回原来的那个**，
    所以不会出现「被困在校园网里没网、连话都说不了」的情况。
    """
    rec = {"version": VERSION, "started": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "steps": [], "online": False, "verdict": "", "restored_ssid": ""}

    def say(msg=""):
        msg = mask(msg)
        log(msg)
        if msg:
            rec.setdefault("trace", []).append(msg)

    def step(name, ok, detail=""):
        rec["steps"].append({"step": name, "ok": bool(ok), "detail": str(detail)[:500]})
        log("[%s] %s —— %s" % ("OK" if ok else "!!", name, detail))

    campus = cfg.get("ssid") or "zzuli-student"
    orig = current_ssid()
    rec["orig_ssid"] = orig
    online = False
    try:
        step("配置检查", config_filled(cfg),
             _mask_user(cfg.get("username")) if config_filled(cfg) else "账号密码没填")

        say("[1] 连接 %s …" % campus)
        state0, why0 = campus_state(cfg)
        if state0 == "yes":
            step("连接 WiFi", True, "已经在校园网（%s）" % why0)
        elif not wifi_connect(campus, timeout=35, cfg=cfg):
            step("连接 WiFi", False, "连不上 %s（信号/驱动问题，不是认证问题）" % campus)
            return _doctor_finish(rec, as_json)
        time.sleep(2)
        ips = all_local_ipv4()
        step("连上 WiFi", True, "%s，本机 IPv4: %s" % (campus, ", ".join(ips)))

        ac = ""
        for attempt in range(8):
            for hint in (cfg.get("portal_hints") or []):
                if tcp_open(hint, 80, timeout=3):
                    ac = hint
                    break
            if ac:
                break
            say("    第 %d 次探测认证服务器还没通，等 2 秒再试…" % (attempt + 1))
            time.sleep(2)
        step("认证服务器可达", bool(ac), ac or "校园网内也访问不到认证服务器（学校侧故障）")
        if not ac:
            return _doctor_finish(rec, as_json)

        ip = local_ip_for(ac) or ""
        portal = "http://%s/%s?wlanuserip=%s&wlanacname=&wlanacip=%s" % (
            ac, (cfg.get("portal_path") or "a79.htm").lstrip("/"), ip,
            cfg.get("ac_ip_hint") or "")

        # AC 认为你在不在线
        ecfg = {}
        try:
            ecfg = fetch_eportal_config(portal, cfg)
        except Exception as exc:
            say("    取方案配置失败：%s" % exc)
        chk = ("http://%s/drcom/chkstatus?callback=dr1003&program_index=%s&page_index=%s"
               "&jsVersion=4.X&v=1234&lang=zh"
               % (ac, ecfg.get("program_index") or "", ecfg.get("page_index") or ""))
        r = http_probe(chk, timeout=6)
        found, val, _msg = parse_jsonp_result(r["body"] or "")
        step("AC 在线状态", True, "result=%r（1=AC 认为你在线）" % (val,))

        # 注销
        port = int(cfg.get("eportal_port") or 801)
        lo = "http://%s:%d/eportal/?c=ACSetting&a=Logout&ver=1.0&url=drappall" % (ac, port)
        r2 = http_probe(lo, timeout=10, headers={"Referer": "http://%s/" % ac})
        b2 = (r2["body"] or "")[:300].replace("\n", " ")
        step("注销", "succeed" in b2.lower(), b2 or "HTTP %s" % r2["status"])
        time.sleep(3)

        # 实际能不能上网
        online, detail, _p = net_status(timeout=6)
        rec["online"] = online
        step("联网测试（注销后）", online, detail)

        # 没网就试登录
        if not online:
            rr = http_probe(portal, timeout=7)
            html = rr["body"] or ""
            info = parse_portal(portal, html)
            info["_html"] = html
            info["eportal_cfg"] = ecfg
            info["api_hints"] = []
            ctx = {
                "username": cfg.get("username", ""), "password": cfg.get("password", ""),
                "carrier_suffix": cfg.get("carrier_suffix") or "",
                "wlanuserip": ip, "wlanacname": "", "wlanacip": cfg.get("ac_ip_hint") or "",
                "mac": wlan_mac().replace("-", ""), "mac_dash": wlan_mac(),
                "ssid": campus, "hidden": {}, "dcfg": parse_drcom_config(html),
                "eportal_port": cfg.get("eportal_port") or 801,
                "js_version": cfg.get("js_version") or "4.2.2",
                "account_prefix": cfg.get("account_prefix") if cfg.get("account_prefix") is not None
                                  else ",0,",
            }
            cands = build_candidates(portal, info, ctx)[:5]
            ok_any = False
            for i, c in enumerate(cands, 1):
                rl = http_probe(c["url"], timeout=9, headers={"Referer": portal})
                b = rl["body"] or ""
                f, v, _m = parse_jsonp_result(b)
                say("    [%d/%d] %s -> HTTP %s result=%r"
                    % (i, len(cands), c["tag"], rl["status"], v))
                say("          %s" % mask(b.replace("\n", " "))[:280])
                if f and str(v).strip() in ("1", "true", "ok", "success"):
                    say("          ★ 服务端说登录成功")
                    ok_any = True
                    break
                if bad_password_hint(b):
                    say("          ✗ 账号/密码被否，停手")
                    break
                time.sleep(1)
            step("试登录", ok_any, "前 %d 个候选" % len(cands))
            time.sleep(3)
            online, detail, _p = net_status(timeout=6)
            rec["online"] = online
            step("联网测试（登录后）", online, detail)

    except Exception:
        import traceback
        say("!! 脚本出错：\n" + traceback.format_exc())
        step("异常", False, "见 logs\\autologin.log")
    finally:
        try:
            if not online and orig and orig != campus:
                say("没网，正在把 WiFi 切回 %r …" % orig)
                wifi_connect(orig, timeout=30)
                rec["restored_ssid"] = current_ssid()
            elif online:
                say("网络正常，保持在 %s。" % campus)
        except Exception:
            say("切回原网络失败，请手动点一下右下角 WiFi 图标。")
    return _doctor_finish(rec, as_json)


def _doctor_finish(rec, as_json):
    hard_fail = [s for s in rec["steps"] if not s["ok"]]
    rec["online"] = bool(rec.get("online"))
    if rec.get("online"):
        rec["verdict"] = "网络已通，可以正常上网。"
    elif hard_fail:
        rec["verdict"] = "没通。第一个失败项：%s（%s）" % (
            hard_fail[0]["step"], hard_fail[0]["detail"][:120])
    else:
        rec["verdict"] = "诊断跑完了但没得出明确结论，把 logs\\ 打包发出去。"
    if as_json:
        print(json.dumps(rec, ensure_ascii=False, indent=2))
    else:
        log("=" * 60)
        log("结论：%s" % rec["verdict"])
        if not rec.get("online"):
            log("把 logs\\ 整个文件夹打包发出去，别人才能照着真实参数改。", "WARN")
    os.makedirs(LOG_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(LOG_DIR, "diagnose-%s.json" % stamp)
    save_json(path, rec)
    if not as_json:
        log("诊断记录：%s" % path)
    return EXIT_OK if rec.get("online") else EXIT_FAIL


def cmd_capture(cfg, force=False):
    status = ensure_online(cfg, capture_only=True, force_dump=force)
    if status in ("ok", "captured"):
        return EXIT_OK
    if status == "skipped":
        log("现在不在校园网，没法抓认证页。")
        return EXIT_OFFCAMPUS
    return EXIT_FAIL


def cmd_probe(cfg, force=False):
    """只抓门户/EPortal 前端资源并扫接口线索 —— 全程 GET、不带凭据。"""
    ac = ""
    for hint in (cfg.get("portal_hints") or []):
        if tcp_open(hint, 80, timeout=2):
            ac = hint
            break
    if not ac:
        log("门户地址都不可达：%s（不在校园网里？）"
            % ", ".join(cfg.get("portal_hints") or []), "ERROR")
        return EXIT_FAIL
    ip = local_ip_for(ac) or ""
    url = "http://%s/%s?wlanuserip=%s&wlanacname=&wlanacip=%s" % (
        ac, (cfg.get("portal_path") or "a79.htm").lstrip("/"), ip,
        cfg.get("ac_ip_hint") or "")
    r = http_probe(url, timeout=7)
    html = r["body"] or ""
    if not html:
        log("门户页拿不到内容：HTTP %s %s" % (r["status"], r["error"] or ""), "ERROR")
        return EXIT_FAIL
    dump_capture(r["final_url"] or url, html, {}, tag="portal-probe")
    hits, tpls, exc = harvest_js(r["final_url"] or url, html)
    for e in exc[:10]:
        log("JS：%s" % mask(e)[:300])
    for t in tpls[:10]:
        log("模板：%s ? %s" % (t.get("path"), "&".join(t.get("params") or [])))
    for h in hits[:15]:
        log("线索：%s" % mask(h["literal"])[:200])
    probe_assets(r["final_url"] or url, html, cfg, force=True)
    return EXIT_OK


# ---------------------------------------------------------------- 离线自检

SAMPLE_PORTAL = """<html><head><title>上网登录页</title></head><body>
<script type="text/javascript">
var wlanuserip = "10.64.97.85";
var wlanacname = "H3C-AC-01";
var wlanacip = "10.168.6.9";
function login(){
  var username = document.getElementById("username").value;
  var password = document.getElementById("password").value;
  var mac = "DC567BCF8A67";
  var url = "http://10.168.6.10/login?wlanuserip="+wlanuserip+"&wlanacname="+wlanacname+"&wlanacip="+wlanacip+"&mac="+mac+"&t=wireless-v2&username="+username+"&password="+password;
  window.location.href = url;
}
</script>
<form name="f" method="post" action="/login">
<input type="hidden" name="wlanuserip" value="10.64.97.85">
<input type="text" name="username" value="">
<input type="password" name="password" value="">
</form></body></html>"""

# 2026-10-13 在 zzuli-student 上抓到的真·门户（Dr.COM 哆点 v4.0），只留关键行
SAMPLE_DRCOM = """<!DOCTYPE html><html><head><title>上网登录页</title>
<script type="text/javascript">
sv=1;sv1=0;v6='http://[2001:250:4802:ffee::6]:9002/v6                  ';v4serip='10.168.6.10'    ;m46=0;v46ip='10.64.97.85'                            ;
vid=0   ;mip=010064097085;Gno=0000;vlanid="0"   ;AC="";                          ipm="0aa8060a";ss1="dc3643eb21ed";ss5="10.64.97.85"    ;ss6="10.168.6.10"    ;
</script>
<script type="text/javascript">
portalid='';portalver='4.0';
authtype=1;authloginIP='';authloginport=801;authloginpath='/eportal/?c=ACSetting&a=Login';authloginparam='url=drappall';
authuserfield='DDDDD';authpassfield='upass';terminalidentity=1;
authlogoutpath='/eportal/?c=ACSetting&a=Logout&ver=1.0';
authsuccess='Dr.COMWebLoginID_3.htm';authfail='Dr.COMWebLoginID_2.htm';
charset='gb2312';
carrier='{"yys":{"title": "服务类型","mode":"radiobutton","type":"0","data":[{"id":"1","name":"校园用户","suffix":""},{"id":"2","name":"校园电信","suffix":"@dx"},{"id":"3","name":"校园联通","suffix":"@lt"},{"id":"4","name":"校园其他","suffix":""}],"defaultID":"1"}}';
</script>
<link rel="stylesheet" type="text/css" href="b80.css" />
<script src="a41.js?version=1779436030056"></script>
</head><body></body></html>"""

# 自检用的假账号（真实账号密码绝不写进代码）
TEST_USER = "20240010001"
TEST_PWD = "TestPwd123."


def cmd_selftest(cfg):
    ok = fail = 0

    def check(name, cond, extra=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print("  [OK] %s" % name)
        else:
            fail += 1
            print("  [FAIL] %s %s" % (name, extra))

    # 自检不能受本机 learned.json 影响（那里面可能有历史模板）
    global MASK_PWD
    real_learned = globals()["load_learned"]
    globals()["load_learned"] = lambda: {"templates": []}
    real_mask_pwd, MASK_PWD = MASK_PWD, TEST_PWD
    try:
        print("== 1. 认证页解析 ==")
        info = parse_portal(
            "http://10.168.6.10/a79.htm?wlanuserip=10.64.97.85&wlanacname=&wlanacip=10.168.6.9",
            SAMPLE_PORTAL)
        check("title", info["title"] == "上网登录页", info["title"])
        check("wlanuserip", info["wlanuserip"] == "10.64.97.85", info["wlanuserip"])
        check("wlanacip", info["wlanacip"] == "10.168.6.9", info["wlanacip"])
        check("form action", info["form_action"] == "/login", info["form_action"])
        check("hidden input", info["inputs"].get("wlanuserip") == "10.64.97.85",
              info["inputs"])
        check("js 模板非空", len(info["js_templates"]) >= 1, info["js_templates"])
        if info["js_templates"]:
            params = info["js_templates"][0]["params"]
            for want in ("wlanuserip", "wlanacname", "wlanacip", "mac", "t",
                         "username", "password"):
                check("js 参数含 %s" % want, want in params, params)

        print("== 2. 候选请求生成（老式 a79.htm 页面） ==")
        ctx = {"username": TEST_USER, "password": TEST_PWD, "carrier_suffix": "",
               "wlanuserip": "10.64.97.85",
               "wlanacname": "", "wlanacip": "10.168.6.9", "mac": "DC567BCF8A67",
               "mac_dash": "DC-56-7B-CF-8A-67", "ssid": "zzuli-student", "hidden": {},
               "dcfg": parse_drcom_config(SAMPLE_PORTAL),
               "eportal_port": 801, "js_version": "4.2.2", "account_prefix": ",0,"}
        cands = build_candidates(
            "http://10.168.6.10/a79.htm?wlanuserip=10.64.97.85", info, ctx)
        check("候选有多个", len(cands) >= 5, len(cands))
        check("有 page-js 候选", any(c["tag"] == "page-js" for c in cands))
        check("有 std-a 兜底候选", any(c["tag"] == "std-a" for c in cands))
        urls = [c["url"] for c in cands]
        _k = drcom_getkey("10.64.97.85")
        _enc_pw = drcom_enc(TEST_PWD, _k)
        _enc_u1 = drcom_enc(",0," + TEST_USER, _k)
        _enc_u2 = drcom_enc(TEST_USER, _k)

        def carries_creds(c):
            blob = (c["url"] or "") + "&" + (c.get("body") or "")
            if TEST_USER in blob and "TestPwd123." in blob:
                return True
            return (_enc_pw in blob) and (_enc_u1 in blob or _enc_u2 in blob)

        check("每个候选都带上了账号密码（明文或密文）",
              all(carries_creds(c) for c in cands),
              [c["tag"] for c in cands if not carries_creds(c)])
        check("候选无重复",
              len(cands) == len({(c["method"], c["url"], c.get("body") or "") for c in cands}))
        check("mac 两种格式都试了",
              any("DC567BCF8A67" in u for u in urls)
              and any("DC-56-7B-CF-8A-67" in u for u in urls))

        print("== 3. 密码脱敏 ==")
        check("mask 生效", TEST_PWD not in mask("x password=%s&y=1" % TEST_PWD),
              mask("x password=%s&y=1" % TEST_PWD))
        check("URL 里的密码也脱敏",
              TEST_PWD not in mask("http://a/b?password=%s&x=1" % TEST_PWD))

        print("== 4. 学习模板（含 POST body 往返） ==")
        url = ("http://10.168.6.10/login?wlanuserip=10.64.97.85&wlanacip=10.168.6.9"
               "&username=%s&password=%s" % (TEST_USER, urllib.parse.quote(TEST_PWD, safe="")))
        tpl = _parametrize(url, ctx)
        check("URL 已参数化", "{username}" in tpl and "{password}" in tpl, tpl)
        check("URL 能还原", _fill(tpl, ctx) == url, _fill(tpl, ctx))
        body = "DDDDD=%s&upass=%s&0MKKey=" % (
            TEST_USER, urllib.parse.quote(TEST_PWD, safe=""))
        btpl = _parametrize(body, ctx)
        check("body 已参数化", "{username}" in btpl and "{password}" in btpl, btpl)
        check("body 能还原", _fill(btpl, ctx) == body, _fill(btpl, ctx))
        check("learned 里不含明文密码",
              TEST_PWD not in btpl and urllib.parse.quote(TEST_PWD, safe="") not in btpl, btpl)

        print("== 5. 密码错误识别（防止把账号刷到锁定） ==")
        for s in ("<html><body>密码错误，请重新输入</body></html>",
                  "<html>认证失败：用户名或密码错误</html>",
                  "Invalid password, please try again",
                  "<div>认证失败</div><div>请检查用户名和密码</div>",
                  "<p>user not exist</p>"):
            check("识别为密码错：%s" % s[:24], bad_password_hint(s))
        for s in ("<html><title>上网登录页</title><form>请输入用户名和密码</form></html>",
                  "<html><body>Login OK</body></html>",
                  "<html><body>欢迎使用校园网认证系统</body></html>",
                  ""):
            check("不误判：%s" % (s[:24] or "(空响应)"), not bad_password_hint(s))

        print("== 6. Dr.COM 哆点门户配置解析（用真身页面） ==")
        d = parse_drcom_config(SAMPLE_DRCOM)
        check("authloginport=801", d.get("authloginport") == "801", d.get("authloginport"))
        check("authloginpath", d.get("authloginpath") == "/eportal/?c=ACSetting&a=Login",
              d.get("authloginpath"))
        check("authuserfield=DDDDD", d.get("authuserfield") == "DDDDD",
              d.get("authuserfield"))
        check("authpassfield=upass", d.get("authpassfield") == "upass",
              d.get("authpassfield"))
        check("authloginparam=url=drappall", d.get("authloginparam") == "url=drappall",
              d.get("authloginparam"))
        check("v4serip", d.get("v4serip") == "10.168.6.10", d.get("v4serip"))
        check("v46ip（客户端 IP）", d.get("v46ip") == "10.64.97.85", d.get("v46ip"))
        check("成功标志", d.get("authsuccess") == "Dr.COMWebLoginID_3.htm",
              d.get("authsuccess"))
        check("失败标志", d.get("authfail") == "Dr.COMWebLoginID_2.htm", d.get("authfail"))
        check("门户识别为认证页", _looks_like_portal({}, SAMPLE_DRCOM))

        print("== 7. eportal 候选（老式那套） ==")
        dctx = dict(ctx)
        dctx["dcfg"] = d
        dcands = build_eportal_candidates(
            "http://10.168.6.10/a79.htm?wlanuserip=10.64.97.85", info, d, dctx)
        check("生成了 eportal 候选", len(dcands) >= 5, len(dcands))
        check("首选是门户自报的接口",
              dcands[0]["url"].startswith("http://10.168.6.10:801/eportal/?c=ACSetting&a=Login"),
              dcands[0]["url"] if dcands else "")
        check("首选带 url=drappall",
              "url=drappall" in dcands[0]["url"] or "url=drappall" in (dcands[0]["body"] or ""),
              dcands[0]["url"] if dcands else "")
        check("是 POST 且 body 用 DDDDD/upass",
              dcands[0]["method"] == "POST" and ("DDDDD=%s" % TEST_USER) in dcands[0]["body"]
              and ("upass=%s" % TEST_PWD) in dcands[0]["body"], dcands[0].get("body"))
        check("有老式根路径兜底", any(c["tag"].startswith("drcom-root") for c in dcands))
        check("有 80 端口兜底", any(c["tag"] == "eportal-port80-min" for c in dcands))
        check("密码原样进 body（结尾的标点没被吃掉）",
              ("upass=%s&" % TEST_PWD) in dcands[0]["body"], dcands[0].get("body"))
        suffixed = build_eportal_candidates("http://10.168.6.10/a79.htm", info, d,
                                            dict(dctx, carrier_suffix="@dx"))
        check("carrier_suffix=@dx 时账号带后缀",
              "DDDDD=%s%%40dx" % TEST_USER in suffixed[0]["body"], suffixed[0].get("body"))
        check("默认（校园单宽）不带后缀",
              ("DDDDD=%s&" % TEST_USER) in dcands[0]["body"], dcands[0].get("body"))

        print("== 8. 成功标志识别 ==")
        check("认得成功页", any(k.lower() in "<html>Dr.COMWebLoginID_3.htm</html>".lower()
                              for k in DRCOM_SUCCESS_MARK))
        check("认得客户端那句英文",
              any(k.lower() in "You have successfully logged into our system.".lower()
                  for k in DRCOM_SUCCESS_MARK))

        print("== 9. 现代 EPortal 接口（InterFace.do，兜底） ==")
        icands = build_interface_candidates(
            "http://10.168.6.10/a79.htm?wlanuserip=10.64.97.85&wlanacname=&wlanacip=10.168.6.9",
            info, d, dctx)
        check("生成了 InterFace.do 候选", len(icands) >= 2, len(icands))
        check("路径是 /eportal/InterFace.do?method=login",
              "/eportal/InterFace.do?method=login" in icands[0]["url"], icands[0]["url"])
        check("首选端口 801", ":801/" in icands[0]["url"], icands[0]["url"])
        b0 = icands[0]["body"]
        for want in ("userId=%s" % TEST_USER, "service=", "queryString=",
                     "passwordEncrypt=false", "operatorPwd=", "validcode="):
            check("body 含 %s" % want, want in b0, b0[:200])
        check("body 里没有老式 DDDDD/upass", "DDDDD=" not in b0 and "upass=" not in b0, b0[:200])
        check("queryString 被二次编码", "wlanuserip%3D10.64.97.85" in b0, b0[:260])
        check("首选 service 为空（校园单宽不带运营商）",
              icands[0]["body"].startswith("userId=%s&password=%s&service=&"
                                           % (TEST_USER, TEST_PWD)),
              icands[0]["body"][:80])

        hinted = dict(info)
        hinted["api_hints"] = ['service="CTCC"', "method=getOnlineUserInfo",
                               "/eportal/InterFace.do?method=login"]
        hcands = build_interface_candidates("http://10.168.6.10/a79.htm", hinted, d, dctx)
        svc = [c["body"].split("service=")[1].split("&")[0] for c in hcands]
        check("探测到 CTCC 后自动补上该服务类型", "CTCC" in svc, svc)
        check("仍然是空 service 打头（校园单宽优先）", svc and svc[0] == "", svc)

        print("== 10. 接口线索扫描 ==")
        sample_js = ('var u="/eportal/InterFace.do?method=login";x.passwordEncrypt=false;'
                     'method=getOnlineUserInfo;')
        hits = [m.group(0) for m in RE_API_HINT.finditer(sample_js)]
        check("扫得到 InterFace.do", any("InterFace.do" in h for h in hits), hits)
        check("扫得到 method=", any(h.startswith("method=") for h in hits), hits)
        check("扫得到 passwordEncrypt", any("passwordEncrypt" in h for h in hits), hits)

        print("== 11. gzip 解压（a41.js 就是被压过的） ==")
        plain_js = 'var url="/eportal/?c=ACSetting&a=Login&DDDDD="+u+"&upass="+p;'
        gz = gzip.compress(plain_js.encode("utf-8"))
        check("认得 gzip 魔数并解开", _maybe_decompress(gz) == plain_js.encode("utf-8"))
        check("带 Content-Encoding: gzip 也能解",
              _maybe_decompress(gz, {"Content-Encoding": "gzip"}) == plain_js.encode("utf-8"))
        check("没压过的原样返回", _maybe_decompress(b"hello") == b"hello")
        zl = zlib.compress(plain_js.encode("utf-8"))
        check("deflate 也能解",
              _maybe_decompress(zl, {"Content-Encoding": "deflate"}) == plain_js.encode("utf-8"))

        print("== 12. 表单自提交候选 ==")
        sp = build_selfpost_candidates(
            "http://10.168.6.10/a79.htm?wlanuserip=10.64.97.85&wlanacname=&wlanacip=10.168.6.9",
            info, d, dctx)
        check("生成了自提交候选", len(sp) >= 4, len(sp))
        check("第一个是 POST 回门户页自己",
              sp[0]["method"] == "POST" and sp[0]["url"].startswith("http://10.168.6.10/a79.htm?"),
              sp[0]["url"][:80])
        check("带上了门户那串参数", "wlanuserip=10.64.97.85" in sp[0]["url"], sp[0]["url"][:120])
        check("body 是 DDDDD/upass",
              ("DDDDD=%s" % TEST_USER) in sp[0]["body"] and TEST_PWD in sp[0]["body"],
              sp[0]["body"])
        check("另有 POST 到 /a79.htm 的变体",
              any(c["url"].endswith("/a79.htm") and c["method"] == "POST" for c in sp))
        check("另有 GET 变体", any(c["method"] == "GET" for c in sp))

        print("== 13. JS 登录代码片段提取 ==")
        sample = ('function login(){var u=document.getElementById("DDDDD").value;' + "x" * 400 +
                  'var url="http://10.168.6.10/login?wlanuserip="+ip+"&DDDDD="+u+"&upass="+p;'
                  'location.href=url;}')
        exc = js_excerpts(sample)
        check("截到了多段片段", len(exc) >= 2, len(exc))
        check("片段含 DDDDD", any("DDDDD" in e for e in exc), exc[:1])
        tpls = extract_login_templates(sample)
        check("还原出模板", len(tpls) >= 1, tpls)
        if tpls:
            check("模板参数含 DDDDD/upass",
                  "DDDDD" in tpls[0]["params"] and "upass" in tpls[0]["params"],
                  tpls[0]["params"])
            jinfo = dict(info)
            jinfo["js_templates"] = tpls
            jc2 = build_candidates("http://10.168.6.10/a79.htm?wlanuserip=10.64.97.85",
                                   jinfo, dctx)
            js_c = [c for c in jc2 if c["tag"] == "page-js"]
            check("page-js 候选带上了账号密码",
                  bool(js_c) and TEST_USER in js_c[0]["url"] and TEST_PWD in js_c[0]["url"],
                  js_c[0]["url"] if js_c else "（没生成）")
            check("page-js 排在老式兜底写法之前",
                  jc2 and (next((i for i, c in enumerate(jc2) if c["tag"] == "page-js"), 999)
                           < next((i for i, c in enumerate(jc2) if c["tag"] == "std-a"), 999)),
                  [c["tag"] for c in jc2[:6]])

        print("== 14. Dr.COM /drcom/login JSONP ==")
        jc = build_drcom_jsonp_candidates(
            "http://10.168.6.10/a79.htm?wlanuserip=10.64.97.85", info, d, dctx)
        check("生成了 JSONP 候选", len(jc) >= 3, len(jc))
        check("路径是 /drcom/login", "/drcom/login" in jc[0]["url"], jc[0]["url"])
        check("走 80 端口（a41.js 里 path 用 window.location.host）",
              ":801" not in jc[0]["url"], jc[0]["url"])
        check("是 GET（JSONP 只能 GET）", jc[0]["method"] == "GET")
        check("带 callback", "callback=" in jc[0]["url"], jc[0]["url"][:90])
        for want in ("DDDDD=%s" % TEST_USER, "upass=%s" % TEST_PWD, "0MKKey=", "R1=0",
                     "R2=0", "R3=0", "R6=0", "para=00", "lang=zh", "jsVersion=4.X"):
            check("参数含 %s" % want, want in jc[0]["url"], jc[0]["url"][:220])
        check("参数是明文（a41.js 明确把 drcom/login 排除在加密外）",
              "encrypt=1" not in jc[0]["url"], jc[0]["url"][:220])

        print("== 15. JSONP 回应判定 ==")
        f, v, _m = parse_jsonp_result('dr1003({"result":1,"msg":"","ret_code":2})')
        check("认出成功", f and str(v) == "1", (f, v, _m))
        f2, v2, m2 = parse_jsonp_result('dr1003({"result":0,"msg":"密码错误"})')
        check("认出失败", f2 and str(v2) == "0", (f2, v2, m2))
        check("带出失败原因", m2 == "密码错误", m2)
        f3, v3, _m3 = parse_jsonp_result("<html>not json</html>")
        check("非 JSON 不误判", not f3, (f3, v3))
        f4, v4, _m4 = parse_jsonp_result('dr1003({"result":"success"})')
        check("认得字符串 success", f4 and str(v4) == "success", (f4, v4))
        check("回调名本身不算成功标志", not any("dr1003" == k for k in DRCOM_SUCCESS_MARK))

        print("== 16. program_index/page_index（曾经踩过的坑） ==")
        pinfo = dict(info)
        pinfo["eportal_cfg"] = {"program_index": "UOgdI51730702267",
                                "page_index": "oVPhCz1730702347"}
        pc = build_drcom_jsonp_candidates("http://10.168.6.10/a79.htm", pinfo, d, dctx)
        check("首选候选带上了 program_index",
              any("program_index=UOgdI51730702267" in c["url"] for c in pc),
              pc[0]["url"][:200] if pc else "")
        check("首选候选带上了 page_index",
              any("page_index=oVPhCz1730702347" in c["url"] for c in pc),
              pc[0]["url"][:200] if pc else "")
        check("首选候选是表单全字段版",
              "0MKKey=123456" in pc[0]["url"] and "buttonClicked=" in pc[0]["url"],
              pc[0]["url"][:200] if pc else "")
        noc = build_drcom_jsonp_candidates("http://10.168.6.10/a79.htm", info, d, dctx)
        check("拿不到配置时也不会崩（只是少了那两项）",
              bool(noc) and "program_index" not in noc[0]["url"], noc[0]["url"][:150])
        check("签名里仍然没把密码写进 learned 模板",
              TEST_PWD not in "".join(_parametrize(c["url"], dctx) for c in pc))

        print("== 17. 在线判定（假绿灯 bug） ==")
        check("generate_204 不再作为首要判据",
              URL_PORTAL_PROBE != URL_204 and "generate_204" not in URL_PORTAL_PROBE,
              URL_PORTAL_PROBE)
        check("首要判据用会被劫持的普通网址", "connecttest" in URL_PORTAL_PROBE,
              URL_PORTAL_PROBE)
        check("认得 AC 认证页特征（wlanuserip）",
              _is_portal_redirect("http://10.168.6.10/a79.htm?wlanuserip=10.64.97.85"))
        check("认得 AC 认证页特征（注销页）", _is_portal_redirect("", "<title>注销页</title>"))
        check("认得 AC 认证页特征（eportal）", _is_portal_redirect("http://x/eportal/"))
        check("不会把正常的 https 跳转误判成劫持",
              not _is_portal_redirect("https://www.baidu.com/", "<html>百度一下</html>"))
        check("不会把普通网页误判成劫持",
              not _is_portal_redirect("http://example.com/", "<html>hello world</html>"))

        print("== 18. ★ 真登录接口 /eportal/portal/login（XOR 加密） ==")
        key = drcom_getkey("10.64.97.85")
        check("getkey('10.64.97.85') == 0x2E", key == 0x2E, hex(key))
        # 非机密的固定向量（IP / 回调名 / 版本号），用来锁死算法不变
        for plain, cipher, label in (
                ("10.64.97.85", "1f1e00181a00171900161b", "wlan_user_ip"),
                ("10.168.6.9", "1f1e001f181600180017", "wlan_ac_ip"),
                ("dr1003", "4a5c1f1e1e1d", "callback"),
                ("1", "1f", "login_method"),
                ("000000000000", "1e1e1e1e1e1e1e1e1e1e1e1e", "wlan_user_mac"),
                ("4.2.2", "1a001c001c", "jsVersion"),
                ("20240010001", "1c1e1c1a1e1e1f1e1e1e1f", "假学号"),
                ("TestPwd123.", "7a4b5d5a7e594a1f1c1d00", "假密码")):
            check("密文逐字节还原 %s" % label, drcom_enc(plain, key) == cipher,
                  drcom_enc(plain, key))

        pctx = dict(dctx)
        pctx["username"] = TEST_USER
        pctx["password"] = TEST_PWD
        pctx["carrier_suffix"] = "@other"
        pctx["wlanuserip"] = "10.64.97.85"
        pctx["wlanacip"] = "10.168.6.9"
        pine = build_eportal_portal_login_candidates(
            "http://10.168.6.10/a79.htm", info, d, pctx)
        check("生成了 portal/login 候选", len(pine) >= 1, len(pine))
        check("路径是 :801/eportal/portal/login",
              "10.168.6.10:801/eportal/portal/login" in pine[0]["url"], pine[0]["url"][:80])
        check("账号带 ,0, 前缀且带 @other",
              "021e021c1e1c1a1e1e1f1e1e1e1f6e415a464b5c" in pine[0]["url"],
              pine[0]["url"][:400])
        check("密码密文正确", "7a4b5d5a7e594a1f1c1d00" in pine[0]["url"], pine[0]["url"][:400])
        check("参数是密文（看不到明文密码）",
              TEST_PWD not in pine[0]["url"] and "10.64.97.85" not in pine[0]["url"],
              pine[0]["url"][:200])
        check("这套候选标了 no_cache（绝不写进 learned.json）",
              all(c.get("no_cache") for c in pine), [c.get("no_cache") for c in pine])

        print("== 18b. 漫游到非主 AC（10.30.1.19）不再硬塞主 AC 的 IP ==")
        rctx = dict(pctx)
        rctx["wlanacip"] = ""            # 漫游：跳转 URL 没带 wlanacip
        rctx["roamed"] = True
        rctx["home_ac"] = "10.168.6.9"
        rctx["home_portal"] = "10.168.6.10"
        rd = dict(d); rd["v4serip"] = "10.30.1.19"
        rc = build_eportal_portal_login_candidates("http://10.30.1.19", info, rd, rctx)
        check("漫游候选指向当前门户 10.30.1.19:801",
              bool(rc) and "10.30.1.19:801/eportal/portal/login" in rc[0]["url"],
              rc[0]["url"][:80] if rc else "")
        check("漫游首选 wlan_ac_ip 发空值（不再硬塞 10.168.6.9）",
              bool(rc) and "wlan_ac_ip=&" in rc[0]["url"], rc[0]["url"][:300] if rc else "")
        check("漫游首选不含主 AC 密文 1f1e001f181600180017",
              bool(rc) and "1f1e001f181600180017" not in rc[0]["url"], rc[0]["url"][:200] if rc else "")
        check("漫游补了 home-ac 兜底候选",
              any(c["tag"] == "eportal-portal-login-homeac" for c in rc), [c["tag"] for c in rc])
        check("漫游候选都标 no_cache", bool(rc) and all(c.get("no_cache") for c in rc))
        check("漫游仍生成账号前缀/后缀变体",
              any(c["tag"] == "eportal-portal-login-noprefix" for c in rc)
              and any(c["tag"] == "eportal-portal-login-nosuffix" for c in rc), [c["tag"] for c in rc])
        hc = build_eportal_portal_login_candidates("http://10.168.6.10/a79.htm", info, d, pctx)
        check("主 AC 首选仍带 10.168.6.9 密文（行为不变）",
              bool(hc) and "1f1e001f181600180017" in hc[0]["url"], hc[0]["url"][:200] if hc else "")
        check("主 AC 仍只生成 3 个候选（行为不变）", len(hc) == 3, len(hc))
        check("退避常量存在且为正", BADPWD_BACKOFF_SEC > 0 and ROAMED_MAX_BADPWD > 0,
              "%s/%s" % (BADPWD_BACKOFF_SEC, ROAMED_MAX_BADPWD))

        print("== 19. 配置与幂等 ==")
        check("DEFAULT_CONFIG 不含任何真实账号", DEFAULT_CONFIG.get("username") == ""
              and DEFAULT_CONFIG.get("password") == "")
        check("carrier_suffix 默认 @other（实测）", DEFAULT_CONFIG.get("carrier_suffix") == "@other")
        check("少了 config.json 也能跑", isinstance(load_config(silent=True), dict))
        check("版本号存在", bool(VERSION))
    finally:
        globals()["load_learned"] = real_learned
        MASK_PWD = real_mask_pwd

    print("\n自检结果：%d 项通过，%d 项失败" % (ok, fail))
    return EXIT_OK if fail == 0 else EXIT_FAIL


# ---------------------------------------------------------------- 入口

COMMANDS = ("connect", "watch", "status", "stop", "doctor", "check", "setup",
            "logout", "capture", "probe", "selftest", "help")


def usage():
    print(__doc__)


def main(argv=None):
    global JSON_MODE
    _reconfig_stdout()
    argv = list(sys.argv[1:] if argv is None else argv)

    if argv and argv[0] in ("-h", "--help", "help"):
        usage()
        return EXIT_OK
    if argv and argv[0] in ("-V", "--version", "version"):
        print("campus-net autologin %s" % VERSION)
        return EXIT_OK

    # 子命令（新写法）+ 老式 --flag 都认
    cmd = "connect"
    if argv and not argv[0].startswith("-"):
        if argv[0] in COMMANDS:
            cmd = argv.pop(0)
        else:
            print("未知命令：%s\n" % argv[0])
            usage()
            return EXIT_CONFIG

    legacy = {"--watch": "watch", "--status": "status", "--stop": "stop",
              "--logout": "logout", "--capture": "capture", "--probe": "probe",
              "--selftest": "selftest", "--doctor": "doctor", "--check": "check",
              "--setup": "setup"}
    for flag, name in legacy.items():
        if flag in argv:
            cmd = name
            argv = [a for a in argv if a != flag]

    if "--json" in argv:
        JSON_MODE = True
        argv = [a for a in argv if a != "--json"]
    force = "--force" in argv
    no_wifi = "--no-wifi" in argv
    offline_only_flag = "--offline-only" in argv
    always_flag = "--always" in argv
    want_dump = "--dump" in argv or force
    argv = [a for a in argv
            if a not in ("--force", "--no-wifi", "--dump", "--offline-only", "--always")]

    ap = argparse.ArgumentParser(add_help=False)
    args, unknown = ap.parse_known_args(argv)
    if unknown:
        print("多余的参数：%s\n" % " ".join(unknown))
        usage()
        return EXIT_CONFIG

    cfg = load_config()
    if no_wifi:
        cfg["switch_wifi"] = False
    # 断网闸门：默认按 config.json 的 only_when_offline（缺省 True）
    only_when_offline = bool(cfg.get("only_when_offline", True))
    if offline_only_flag:
        only_when_offline = True
    if always_flag:
        only_when_offline = False

    if cmd != "setup" and not os.path.exists(CONFIG_PATH):
        # 第一次跑：先落一份默认配置，方便用户直接编辑
        save_json(CONFIG_PATH, cfg)
        write_example_config()
        log("已生成 config.json（账号密码还是空的）。", "WARN")

    try:
        if cmd == "setup":
            return cmd_setup(cfg, force=force)
        if cmd == "check":
            return cmd_check(cfg, as_json=JSON_MODE)
        if cmd == "selftest":
            return cmd_selftest(cfg)
        if cmd == "stop":
            return cmd_stop()
        if cmd == "status":
            return cmd_status(cfg, as_json=JSON_MODE)
        if cmd == "watch":
            return cmd_watch(cfg, only_when_offline=only_when_offline)
        if cmd == "logout":
            return cmd_logout(cfg)
        if cmd == "doctor":
            return cmd_doctor(cfg, as_json=JSON_MODE)
        if cmd == "capture":
            return cmd_capture(cfg, force=force)
        if cmd == "probe":
            return cmd_probe(cfg, force=True)

        # connect（默认）
        status = ensure_online(cfg, capture_only=False, force_dump=want_dump,
                               only_when_offline=only_when_offline)
        if status == "already":
            log("已经能上网，什么都没做 ✓（想强制连一遍：加 --always）")
            return EXIT_OK
        if status == "ok":
            log("搞定：现在可以正常上网了 ✓")
            if not config_filled(cfg):
                log("不过 config.json 里还没有你的账号密码 —— 一掉线就登不回来。", "WARN")
                log("现在填：python autologin.py setup", "WARN")
            return EXIT_OK
        if status == "skipped":
            log("现在不在校园网，啥也没干。想让我连，确认 %s 在信号范围内。"
                % cfg.get("ssid"))
            return EXIT_OFFCAMPUS
        if not config_filled(cfg):
            return EXIT_CONFIG
        return EXIT_FAIL
    except KeyboardInterrupt:
        log("已中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
