# -*- coding: utf-8 -*-
"""一次性注销：切到校园网 -> 注销 -> 立刻切回原网络。

只做这一件事，不做登录、不做任何循环。无论成功失败都会切回。
"""
import io
import os
import time

import autologin as A

LOG = os.path.join(A.LOG_DIR, "logout-once.log")
_lines = []


def say(m=""):
    print(m)
    _lines.append(m)
    try:
        os.makedirs(A.LOG_DIR, exist_ok=True)
        with io.open(LOG, "a", encoding="utf-8") as fh:
            fh.write(m + "\n")
    except OSError:
        pass


def main():
    try:
        import sys
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    cfg = A.load_config()
    campus = cfg.get("ssid") or "zzuli-student"
    orig = A.current_ssid()
    say("=" * 70)
    say("一次性注销 %s    原网络=%r 目标=%r" % (time.strftime("%H:%M:%S"), orig, campus))

    restored = False
    try:
        # 1. 切到校园网
        say("[1] 切到 %s …" % campus)
        if not A.wifi_connect(campus, timeout=35):
            say("    ✗ 连不上这个 WiFi")
            return
        time.sleep(3)
        say("    本机 IPv4: %s" % ", ".join(A.all_local_ipv4()))

        ac = ""
        for hint in (cfg.get("portal_hints") or []):
            if A.tcp_open(hint, 80, timeout=3):
                ac = hint
                break
        if not ac:
            say("    ✗ 校园网内也访问不到认证服务器 %s" % (cfg.get("portal_hints") or []))
            return
        say("    认证服务器 %s 可达 ✓" % ac)

        # 2. 注销前状态
        base = "http://%s/drcom/chkstatus?callback=dr1003&v=1&lang=zh&jsVersion=4.X" % ac
        r = A.http_probe(base, timeout=6)
        f, v, m = A.parse_jsonp_result(r["body"] or "")
        say("[2] 注销前 AC 状态: result=%r  原话: %s"
            % (v, A.mask((r["body"] or "")[:200].replace("\n", " "))))

        # 3. 注销
        lo = "http://%s:801/eportal/?c=ACSetting&a=Logout&ver=1.0&url=drappall" % ac
        say("[3] 发注销: %s" % lo)
        r2 = A.http_probe(lo, timeout=10, headers={"Referer": "http://%s/a79.htm" % ac})
        b2 = (r2["body"] or "").replace("\n", " ")
        say("    HTTP %s | %s" % (r2["status"], b2[:250]))
        ok = "succeed" in b2.lower()
        say("    %s" % ("✓ 注销成功（Logout succeed.）" if ok else "✗ 没看到 Logout succeed"))

        time.sleep(3)
        r3 = A.http_probe(base, timeout=6)
        f3, v3, _ = A.parse_jsonp_result(r3["body"] or "")
        say("[4] 注销后 AC 状态: result=%r  %s"
            % (v3, "（已不在线 ✓）" if str(v3) != "1" else "（AC 仍认为在线 ✗）"))

        # 4. 顺便看看认证页现在给的是登录页还是注销页（用户必看）
        pu = "http://%s/a79.htm" % ac
        r4 = A.http_probe(pu, timeout=7)
        import re as _re
        ti = _re.search(r"<title[^>]*>(.*?)</title>", r4["body"] or "", _re.S)
        say("[5] 现在打开认证页会是: %r  （这是你等下登录时要看到的页）"
            % ((ti.group(1).strip() if ti else "?"),))
    finally:
        if orig and orig != campus:
            say()
            say("切回 %r …" % orig)
            A.wifi_connect(orig, timeout=35)
            restored = (A.current_ssid() == orig)
            say("切回%s（当前 SSID=%r）" % ("成功 ✓" if restored else "失败 ✗", A.current_ssid()))
        say("日志: %s" % LOG)


if __name__ == "__main__":
    main()
