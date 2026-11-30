"""登录失败告警口径回归（rc60）。

背景（生产复盘证据）：2026-11-27 通知中心出现 4 条「登录失败激增」，全部按 IP 报；
生产 svn_access 中 3306 条 401 里 3209 条（97%）是 **OPTIONS**（SVN 客户端未带凭据的
探测挑战，用户名空），真正带用户名的 401 全库只有 31 条。旧口径把 OPTIONS 挑战按 IP
计入失败数，正常浏览 SVN 就能攒够 30 条/15 分钟 → 每个 IP 报一次。

本测试锁定新口径：
1) OPTIONS 401（无用户名）不产生任何告警；
2) 带用户名的 401 达到阈值才按账号报（同一账号跨 IP 合并）；
3) 单 IP 对 >=5 个账号持续 401 才报撞库；
4) 无用户名非 OPTIONS 401 只在 >=200 次/15 分钟时报「未认证探测」；
5) 控制台 audit login-failed 仍按账号统计；
6) 阈值以下不报。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import login_guard  # noqa: E402

PASSED = 0
FAILED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"PASS {name}")
    else:
        FAILED += 1
        print(f"FAIL {name} :: {detail}")


def svn(username="", ip="192.0.2.149", method="OPTIONS", failures=30,
        last="2026-11-27T08:11:05+08:00"):
    return {"username": username, "ip": ip, "method": method,
            "failures": failures, "last_ts": last}


def console(actor="admin", ip="192.0.2.9", ts="2026-11-27T08:11:05+08:00"):
    return {"actor": actor, "ip": ip, "ts": ts}


def kinds(findings: list[dict]) -> list[str]:
    return [item["kind"] for item in findings]


def main() -> int:
    # 1) 生产真实形态：大量 OPTIONS 401（无用户名）不应告警
    probes = [svn(ip=f"192.0.2.{n}", failures=40) for n in (149, 182, 192, 173)]
    findings = login_guard.aggregate([], probes)
    check("OPTIONS 401 挑战不触发任何告警", findings == [], findings)
    check("按 IP 的旧误报场景（4 个 IP 各 30+ 次）不再复现", len(findings) == 0, findings)

    # 2) 带用户名的 401 达到阈值 → 按账号聚合（跨 IP 合并）
    rows = [svn(username="admin", ip="10.0.0.1", method="PROPFIND", failures=20),
            svn(username="admin", ip="10.0.0.2", method="GET", failures=15)]
    findings = login_guard.aggregate([], rows)
    check("带用户名 401 达阈值按账号聚合", len(findings) == 1
          and findings[0]["key"] == "admin" and findings[0]["failures"] == 35,
          findings)
    check("账号告警来源 IP 合并展示", findings and findings[0]["ips"] == ["10.0.0.1", "10.0.0.2"],
          findings)

    # 3) 单 IP 撞库：>=5 个账号
    spray = [svn(username=f"user{i}", ip="10.9.9.9", method="REPORT", failures=8) for i in range(5)]
    findings = login_guard.aggregate([], spray)
    spray_hits = [item for item in findings if item["kind"] == "distributed"]
    check("单 IP 对 >=5 账号报撞库", len(spray_hits) == 1
          and spray_hits[0]["key"] == "ip:10.9.9.9", findings)
    spray4 = [svn(username=f"user{i}", ip="10.9.9.9", method="REPORT", failures=8) for i in range(4)]
    findings4 = login_guard.aggregate([], spray4)
    check("4 个账号不报撞库（阈值 5）",
          not [item for item in findings4 if item["kind"] == "distributed"], findings4)

    # 4) 无用户名、非 OPTIONS 的 401：高阈值才报「未认证探测」
    probe_get = [svn(username="", ip="10.8.8.8", method="GET", failures=150)]
    check("无用户名非 OPTIONS 150 次不报（阈值 200）",
          login_guard.aggregate([], probe_get) == [], login_guard.aggregate([], probe_get))
    probe_get_big = [svn(username="", ip="10.8.8.8", method="GET", failures=250)]
    unauth = login_guard.aggregate([], probe_get_big)
    check("无用户名非 OPTIONS 250 次报未认证探测",
          len(unauth) == 1 and unauth[0]["kind"] == "unauthenticated", unauth)
    check("未认证探测文案标明非 OPTIONS 挑战",
          "非 SVN 客户端 OPTIONS 挑战" in login_guard.message_for(unauth[0]),
          login_guard.message_for(unauth[0]))

    # 5) 控制台 login-failed：按账号统计
    console_rows = [console(actor="yangbo", ip="10.0.0.3") for _ in range(31)]
    findings = login_guard.aggregate(console_rows, [])
    check("控制台登录失败 >=30 按账号报", len(findings) == 1
          and findings[0]["key"] == "yangbo" and findings[0]["kind"] == "console", findings)

    # 6) 阈值以下不报
    check("账号失败 29 次不报（阈值 30）",
          login_guard.aggregate([], [svn(username="x", method="GET", failures=29)]) == [],
          login_guard.aggregate([], [svn(username="x", method="GET", failures=29)]))

    # 7) 本机回环（127.0.0.1/::1）不算外部爆破
    check("本机回环失败不计入",
          login_guard.aggregate([], [svn(username="admin", ip="127.0.0.1",
                                         method="GET", failures=100)]) == [],
          login_guard.aggregate([], [svn(username="admin", ip="127.0.0.1",
                                         method="GET", failures=100)]))

    # 8) counts()：页面数字与告警同口径（OPTIONS 不算失败）
    counts = login_guard.counts([], probes)
    check("counts：4 个 IP 的 OPTIONS 挑战全部排除",
          counts["total"] == 0 and counts["excluded_options"] == 160, counts)
    mixed = [svn(username="u", ip="10.0.0.7", method="GET", failures=12),
             svn(username="", ip="10.0.0.7", method="OPTIONS", failures=88)]
    counts2 = login_guard.counts([console(actor="a")], mixed)
    check("counts：真实失败=控制台+非 OPTIONS", counts2["total"] == 13
          and counts2["console"] == 1 and counts2["svn"] == 12
          and counts2["excluded_options"] == 88, counts2)

    # 9) 静态接线：app 用 login_guard，且概览/异常报表不再按 status>=400 计数
    app_src = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    store_src = (ROOT / "backend" / "store.py").read_text(encoding="utf-8")
    check("app 接线 login_guard", "login_guard.aggregate(" in app_src)
    check("app 定义统一失败口径入口", "_login_failure_findings(" in app_src)
    check("概览告警不再用 failure_count_recent 判暴力破解",
          "if fails >= 30" not in app_src)
    check("store 的 401 聚合带 method", "GROUP BY username, ip, method" in store_src)

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
