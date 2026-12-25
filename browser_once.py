# -*- coding: utf-8 -*-
"""一次跑完：切校园网 -> 无头 Edge 自动填表点登录并抓包 -> 判定 -> 切回原网络。"""
import io
import os
import subprocess
import sys
import time

import autologin as A

LOG = os.path.join(A.LOG_DIR, "browser-once.log")


def say(m=""):
    print(m)
    try:
        os.makedirs(A.LOG_DIR, exist_ok=True)
        with io.open(LOG, "a", encoding="utf-8") as fh:
            fh.write(m + "\n")
    except OSError:
        pass


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    cfg = A.load_config()
    campus = cfg.get("ssid") or "zzuli-student"
    orig = A.current_ssid()
    say("=" * 78)
    say("无头浏览器抓包 %s  原网络=%r" % (time.strftime("%H:%M:%S"), orig))

    online = False
    try:
        if not A.wifi_connect(campus, timeout=35):
            say("✗ 连不上 " + campus); return
        time.sleep(3)
        ac = ""
        for h in (cfg.get("portal_hints") or []):
            if A.tcp_open(h, 80, timeout=3):
                ac = h; break
        if not ac:
            say("✗ 够不到认证服务器"); return
        myip = A.local_ip_for(ac) or ""
        portal = "http://%s/a79.htm?wlanuserip=%s&wlanacname=&wlanacip=%s" % (
            ac, myip, cfg.get("ac_ip_hint") or "")
        say("本机校园网 IP=%s" % myip)
        say("门户: %s" % portal)
        say()
        say("---- 启动无头 Edge 自动登录并抓包（约 40 秒）----")

        here = os.path.dirname(os.path.abspath(__file__))
        proc = subprocess.run(
            ["node", os.path.join(here, "browser_login.mjs"), portal],
            cwd=here, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=240)
        if proc.stdout:
            for line in proc.stdout.splitlines():
                say(line)
        if proc.stderr:
            say("--- stderr ---")
            for line in proc.stderr.splitlines()[-25:]:
                say(line)

        say()
        say("---- 判定 ----")
        for _ in range(4):
            time.sleep(2)
            online, d, _ = A.net_status(timeout=6)
            say("联网: %s | %s" % ("✓ 通了" if online else "✗ 没通", d))
            if online:
                break
    except Exception:
        import traceback
        say("!! 出错:\n" + traceback.format_exc())
    finally:
        if orig and orig != campus:
            say()
            say("切回 %r …" % orig)
            A.wifi_connect(orig, timeout=35)
            say("当前 SSID=%r" % A.current_ssid())
        say("日志: %s" % LOG)


if __name__ == "__main__":
    main()
