# -*- coding: utf-8 -*-
"""一把梭：切到校园网 -> 各种注销方法都试 -> 再用修好的参数登录 -> 自动切回。

只跑一次，不做循环。无论成败都切回原网络。
"""
import io
import os
import re
import sys
import time

import autologin as A

LOG = os.path.join(A.LOG_DIR, "fix-once.log")


def say(m=""):
    print(m)
    try:
        os.makedirs(A.LOG_DIR, exist_ok=True)
        with io.open(LOG, "a", encoding="utf-8") as fh:
            fh.write(m + "\n")
    except OSError:
        pass


def title_of(html):
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S)
    return m.group(1).strip() if m else "?"


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    cfg = A.load_config()
    campus = cfg.get("ssid") or "zzuli-student"
    user = cfg.get("username") or ""
    pwd = cfg.get("password") or ""
    suffix = cfg.get("carrier_suffix") or ""
    orig = A.current_ssid()
    say("=" * 78)
    say("一把梭 %s   原网络=%r" % (time.strftime("%H:%M:%S"), orig))

    online_final = False
    try:
        say("[0] 切到 %s …" % campus)
        if not A.wifi_connect(campus, timeout=35):
            say("    ✗ 连不上"); return
        time.sleep(3)
        ip = ""
        for h in (cfg.get("portal_hints") or []):
            if A.tcp_open(h, 80, timeout=3):
                ip = h; break
        if not ip:
            say("    ✗ 校园网内也够不到认证服务器"); return
        ac = ip
        myip = A.local_ip_for(ac) or ""
        say("    ✓ 认证服务器 %s 可达，本机校园网 IP=%s" % (ac, myip))

        # ---------------- 1. 门户当前给什么页 ----------------
        pu = "http://%s/a79.htm?wlanuserip=%s&wlanacname=&wlanacip=%s" % (
            ac, myip, cfg.get("ac_ip_hint") or "")
        r = A.http_probe(pu, timeout=7)
        say()
        say("[1] 门户页标题 = %r   （注销页=AC认为你在线；上网登录页=可以登录）"
            % title_of(r["body"]))

        # ---------------- 2. 各种注销方法 ----------------
        say()
        say("[2] 依次试注销方法")
        mac = A.wlan_mac().replace("-", "")
        qu = A.urllib.parse.quote(user + suffix, safe="") if hasattr(A, "urllib") else user + suffix
        qp = pwd
        logout_tries = [
            ("POST /  (pc_1.js 里那个 PostForm)",
             {"url": "http://%s/" % ac, "method": "POST",
              "body": "RET=&INFO=&INFO1="}),
            ("POST / 带账号",
             {"url": "http://%s/" % ac, "method": "POST",
              "body": "DDDDD=%s&upass=%s&RET=&INFO=&INFO1=&0MKKey=%%E6%%B3%%A8%%E9%%94%%80"
                      % (A.urllib.parse.quote(user + suffix, safe=""),
                         A.urllib.parse.quote(pwd, safe=""))}),
            ("GET /?c=ACSetting&a=Logout (801)",
             {"url": "http://%s:801/eportal/?c=ACSetting&a=Logout&ver=1.0&url=drappall" % ac,
              "method": "GET", "body": None}),
            ("GET /drcom/logout (JSONP)",
             {"url": "http://%s/drcom/logout?callback=dr1003&DDDDD=%s&upass=%s"
                     "&wlanuserip=%s&mac=%s&v=1&lang=zh&jsVersion=4.X"
                     % (ac, A.urllib.parse.quote(user + suffix, safe=""),
                        A.urllib.parse.quote(pwd, safe=""), myip, mac),
              "method": "GET", "body": None}),
        ]
        for tag, spec in logout_tries:
            rr = A.http_probe(spec["url"], timeout=9,
                              headers={"Referer": pu}, data=spec["body"])
            b = re.sub(r"\s+", " ", (rr["body"] or ""))[:150]
            mark = "✓ succeed" if "succeed" in b.lower() else (
                "✗ failed" if "failed" in b.lower() else "? " + b[:70])
            say("    [%s] HTTP %s  %s" % (tag, rr["status"], mark))
            time.sleep(1.5)

        r2 = A.http_probe(pu, timeout=7)
        say("    注销尝试后门户标题 = %r" % title_of(r2["body"]))

        # ---------------- 3. 用修好的参数登录 ----------------
        say()
        say("[3] 用修好的参数登录（带 program_index/page_index）")
        html = r2["body"] or ""
        info = A.parse_portal(pu, html)
        info["_html"] = html
        try:
            info["eportal_cfg"] = A.fetch_eportal_config(pu, cfg)
        except Exception as exc:
            say("    取方案配置失败: %s" % exc)
            info["eportal_cfg"] = {}
        info["api_hints"] = []
        say("    program_index=%r page_index=%r"
            % ((info["eportal_cfg"] or {}).get("program_index"),
               (info["eportal_cfg"] or {}).get("page_index")))

        dcfg = A.parse_drcom_config(html)
        ctx = {
            "username": user, "password": pwd, "carrier_suffix": suffix,
            "wlanuserip": myip, "wlanacname": "", "wlanacip": cfg.get("ac_ip_hint") or "",
            "mac": mac, "mac_dash": A.wlan_mac(), "ssid": campus,
            "hidden": {}, "dcfg": dcfg,
        }
        cands = A.build_candidates(pu, info, ctx)[:5]
        for i, c in enumerate(cands, 1):
            rl = A.http_probe(c["url"], timeout=10, headers={"Referer": pu})
            b = re.sub(r"\s+", " ", (rl["body"] or ""))
            f, v, m = A.parse_jsonp_result(b)
            say("    [%d/%d] %s -> HTTP %s result=%r" % (i, len(cands), c["tag"], rl["status"], v))
            say("          %s" % A.mask(b)[:250])
            if f and str(v).strip() in ("1", "true", "ok", "success"):
                say("          ★ 服务端说登录成功！")
                break
            if A.bad_password_hint(b):
                say("          ✗ 账号/密码被否，停手")
                break
            time.sleep(1)

        # ---------------- 4. 最终判定（用修好的逻辑） ----------------
        say()
        time.sleep(3)
        for _ in range(3):
            on, detail, _ = A.net_status(timeout=6)
            say("[4] 联网判定: %s | %s" % ("已联网 ✓" if on else "没网 ✗", detail))
            if on:
                online_final = True
                break
            time.sleep(3)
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
