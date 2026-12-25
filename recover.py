# -*- coding: utf-8 -*-
"""一键诊断+修复：连校园网 -> 看 AC 状态 -> 注销 -> 试登录 -> 自动切回你的热点。

设计要点：**无论中途出什么错，最后都会把你切回原来的 WiFi**，
所以不会出现"被困在校园网里没网、连话都说不了"的情况。
全过程写进 logs\\recover.log。
"""
import io
import os
import sys
import time
import traceback

import autologin as A

LOG = os.path.join(A.LOG_DIR, "recover.log")
_lines = []


def say(msg=""):
    print(msg)
    _lines.append(msg)
    try:
        with io.open(LOG, "a", encoding="utf-8") as fh:
            fh.write(msg + "\n")
    except OSError:
        pass


def flush():
    try:
        os.makedirs(A.LOG_DIR, exist_ok=True)
        with io.open(LOG, "a", encoding="utf-8") as fh:
            fh.write("\n")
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

    os.makedirs(A.LOG_DIR, exist_ok=True)
    say("=" * 78)
    say("诊断开始 %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    say("原 WiFi = %r   目标 = %r" % (orig, campus))
    say()

    ac = ""
    online = False
    try:
        # ---------------- 1. 切到校园网 ----------------
        say("[1] 连接 %s …" % campus)
        if not A.wifi_connect(campus, timeout=35):
            say("    连不上这个 WiFi。到这就说明是信号/驱动问题，不是认证问题。")
            return
        time.sleep(2)

        ips = A.all_local_ipv4()
        say("    本机 IPv4: %s" % ", ".join(ips))
        # AC 刚连上时可能还没就绪，重试 8 次（约 16 秒）
        ac = ""
        for attempt in range(8):
            for hint in (cfg.get("portal_hints") or []):
                if A.tcp_open(hint, 80, timeout=3):
                    ac = hint
                    break
            if ac:
                break
            say("    第 %d 次探测认证服务器还没通，等 2 秒再试…" % (attempt + 1))
            time.sleep(2)
        say("    认证服务器可达: %s" % (ac or "不可达 ✗"))
        if not ac:
            say("    校园网内也访问不到认证服务器 —— 这属于学校侧故障，建议打电话。")
            return

        ip = A.local_ip_for(ac) or ""

        # ---------------- 2. AC 认为你在不在线 ----------------
        say()
        say("[2] 问 AC：我现在算在线吗")
        url = ("http://%s/drcom/chkstatus?callback=dr1003"
               "&jsVersion=4.X&v=1234&lang=zh" % ac)
        r = A.http_probe(url, timeout=6)
        say("    HTTP %s | %s" % (r["status"], A.mask((r["body"] or r["error"] or ""))[:300]))
        found, val, msg = A.parse_jsonp_result(r["body"] or "")
        say("    解析: result=%r" % (val,))
        was_online = (found and str(val).strip() == "1")

        # ---------------- 3. 注销 ----------------
        say()
        say("[3] 发注销（昨晚实测成功的那条地址）")
        lo = "http://%s:801/eportal/?c=ACSetting&a=Logout&ver=1.0&url=drappall" % ac
        r2 = A.http_probe(lo, timeout=10, headers={"Referer": "http://%s/a79.htm" % ac})
        body2 = (r2["body"] or "")[:300].replace("\n", " ")
        say("    HTTP %s | %s" % (r2["status"], body2))
        if "succeed" in body2.lower():
            say("    ✓ 注销成功（Logout succeed.）")
        else:
            say("    ✗ 没看到 Logout succeed")
        time.sleep(3)

        r3 = A.http_probe(url, timeout=6)
        f3, v3, _ = A.parse_jsonp_result(r3["body"] or "")
        say("    注销后 AC 状态: result=%r" % (v3,))

        # ---------------- 4. 能不能上网 ----------------
        say()
        say("[4] 实际联网测试")
        online, detail, portal = A.net_status(timeout=6)
        say("    %s | %s" % ("已联网 ✓" if online else "没网 ✗", detail))

        # ---------------- 5. 没网就试登录 ----------------
        if not online:
            say()
            say("[5] 试自动登录（复用 autologin.py 的候选、漫游 AC 处理与防锁号退避）")
            portal, html, info = A.discover_portal(cfg, ip)
            if not portal:
                pu = "http://%s/a79.htm?wlanuserip=%s&wlanacname=&wlanacip=" % (ac, ip)
                rr = A.http_probe(pu, timeout=7)
                html = rr["body"] or ""
                portal = rr["final_url"] or pu
                info = A.parse_portal(portal, html)
            info["_html"] = html
            try:
                info["eportal_cfg"] = A.fetch_eportal_config(portal, cfg)
            except Exception as exc:
                say("    取方案配置失败：%s" % exc)
                info["eportal_cfg"] = {}
            say("    认证页：%s" % portal)
            say("    program_index=%r page_index=%r"
                % ((info["eportal_cfg"] or {}).get("program_index"),
                   (info["eportal_cfg"] or {}).get("page_index")))
            ok_login = A.do_login(cfg, portal, info, ip)
            say("    do_login 返回: %s（细节见 logs\\autologin.log）" % ok_login)
            time.sleep(3)
            online, detail, _ = A.net_status(timeout=6)
            say("    最终: %s | %s" % ("已联网 ✓" if online else "仍然没网 ✗", detail))

        say()
        say("=" * 78)
        if online:
            say("结论：网络通了 ✓（留在校园网，不切回热点）")
        else:
            say("结论：连上了 WiFi、但拿不到网。")
            say("      如果上面 [3] 显示注销成功却依然没网，或 [5] 里 AC 回的失败原因")
            say("      指向账号/套餐，那就是学校侧问题：")
            say("      科学校区 0371-86608612 / 东风校区 0371-86601583")

    except Exception:
        say()
        say("!! 脚本出错：")
        say(traceback.format_exc())
    finally:
        flush()
        # 关键：没网就切回原网络，别把人困在校园网里
        try:
            if not online and orig and orig != campus:
                say()
                say("正在切回 %r …" % orig)
                A.wifi_connect(orig, timeout=30)
                say("已切回。诊断日志：%s" % LOG)
            elif online:
                say("网络正常，保持在 %s。" % campus)
        except Exception:
            say("切回原网络失败，请手动点一下右上角 WiFi 图标。")


if __name__ == "__main__":
    main()
    try:
        input("\n按回车关闭…")
    except EOFError:
        pass
