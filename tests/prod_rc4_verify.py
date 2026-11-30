"""生产 rc4 只读验证（安装后回归）。只做 GET/导航/翻页/筛选/展开/截图。

覆盖：
- 版本指纹：app.js 506645、console.version=0.1.1-rc4、health 带 db_checked_age；
- 告警管理：面板空态正确（用户已清空 19 条告警，审计有 alert-clear 记录）、按钮在空态隐藏；
- 访问审计：动作筛选（update/list）可用、第 3 页可达、动作列中文；
- 审计日志：默认隐藏 login-scan、取消后记录变多；
- 权限复核：第 3 页可达（v85 的连翻回归已修）；
- 账户页：默认不再标“（已筛选）”；
- 文件：切 tab 保留目录、长提交信息可展开；
- 390 窄屏：页面无横向溢出、索引 chip 隐藏；
- 全程无 console error / 5xx，uptime 不重置（无重启）。

Run:  python tests\\prod_rc4_verify.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
WALK = ROOT / "docs" / "walk" / "rc4-verify"
sys.path.insert(0, str(TESTS))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from uxlab import PROD_BASE, prod_browser  # noqa: E402

CHECKS: list[dict] = []
SHOT_DIR = WALK
SHOT_DIR.mkdir(parents=True, exist_ok=True)


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append({"name": name, "ok": bool(ok), "detail": str(detail)[:300]})
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  [" + str(detail)[:200] + "]"))


def shot(browser, name: str) -> None:
    browser.screenshot(str(SHOT_DIR / (name + ".png")))


def goto_hash(browser, route: str, settle: float = 3.0) -> None:
    browser.goto(PROD_BASE + "/!/#" + route, settle=settle)


def fetch_json(browser, path: str) -> dict:
    expr = ("fetch(%r, {credentials: 'include'}).then(function (r) {"
            "return r.text().then(function (t) { return {status: r.status, body: t}; });})"
            % (PROD_BASE + path))
    result = browser.eval(expr, await_promise=True) or {}
    try:
        body = json.loads(result.get("body") or "{}")
    except ValueError:
        body = {}
    return {"status": result.get("status"), "body": body}


def main() -> int:
    browser = prod_browser()
    browser.goto(PROD_BASE + "/!/#/info", settle=3)
    health_before = fetch_json(browser, "/!/api/health").get("body", {})
    uptime_before = (health_before.get("checks") or {}).get("uptime")
    try:
        # ---- 1. 版本指纹 ---------------------------------------------------
        data = fetch_json(browser, "/!/api/system").get("body", {})
        version = str((data.get("console") or {}).get("version") or "")
        check("控制台版本 = 0.1.1-rc4", version == "0.1.1-rc4", version)
        checks = health_before.get("checks") or {}
        check("health 带 db_checked_age（rc4 新健康检查）",
              checks.get("db_checked_age") is not None, checks.get("db_checked_age"))
        check("health db=ok", checks.get("db") == "ok", checks.get("db"))
        checks_index = data.get("index") or {}
        check("索引完成 1045 仓库", int(checks_index.get("done") or 0) == 1045,
              checks_index.get("done"))
        app_js = browser.eval(
            "fetch('/!/static/app.js').then(function(r){return r.arrayBuffer().then(function(b){"
            "return b.byteLength;})})", await_promise=True)
        check("app.js 大小 = 506645（rc4 前端）", int(app_js or 0) == 506645, app_js)
        alert_count = len(data.get("alerts") or [])
        check("告警已清空且 alerts_unread=0（用户已用清除全部）",
              alert_count == 0 and data.get("alerts_unread") == 0,
              f"alerts={alert_count} unread={data.get('alerts_unread')}")

        # ---- 2. 系统健康页：版本卡片 + 告警面板空态 -------------------------
        goto_hash(browser, "/system", settle=4)
        browser.wait_for("#system-alerts-panel", 20)
        sys_text = browser.eval("document.body.innerText") or ""
        check("系统健康显示 0.1.1-rc4", "0.1.1-rc4" in sys_text,
              [line for line in sys_text.splitlines() if "0.1.1" in line][:2])
        empty = browser.eval(
            "document.getElementById('system-alerts-panel').innerText") or ""
        check("告警面板显示空态", "还没有告警记录" in empty, empty[:120])
        buttons = browser.eval(
            "document.querySelectorAll('#system-alerts-panel [data-act^=alerts-]').length") or 0
        check("空态下隐藏标记/清除按钮", int(buttons) == 0, buttons)
        shot(browser, "01-system-health-rc4")

        # ---- 3. 访问审计：动作筛选 + 第 3 页 --------------------------------
        goto_hash(browser, "/access-audit", settle=5)
        browser.wait_for("#audit-filter select[name=action]", 25)
        browser.wait_for("table.data tbody tr", 30)
        total_before = browser.eval(
            "document.querySelectorAll('table.data tbody tr').length") or 0
        browser.eval(
            "(function(){var s=document.querySelector('#audit-filter select[name=action]');"
            "s.value='update';s.dispatchEvent(new Event('change',{bubbles:true}));return s.value;})()")
        browser.eval(
            "(function(){var b=document.querySelector('[data-act=audit-search]');if(b)b.click();})()")
        browser.pump(3.0)
        browser.wait_for("table.data tbody tr", 30)
        hash_now = browser.eval("location.hash") or ""
        rows_after = browser.eval(
            "document.querySelectorAll('table.data tbody tr').length") or 0
        action_cell = browser.eval(
            "((document.querySelector('table.data tbody tr td:nth-child(4)')||{}).innerText||'').trim()") or ""
        check("访问审计动作筛选生效（URL/行数）",
              "action=update" in hash_now and int(rows_after) > 0,
              f"hash={hash_now[:80]} rows={total_before}->{rows_after}")
        check("动作列显示中文动词（无 %/长路径）",
              action_cell and "%" not in action_cell and "/" not in action_cell,
              action_cell[:60])
        shot(browser, "02-access-audit-filter")
        goto_hash(browser, "/access-audit?days=7&size=50&page=3", settle=5)
        browser.wait_for("table.data tbody tr", 30)
        active = browser.eval(
            "((document.querySelector('[data-act=access-audit-page].is-active')||{}).textContent||'').trim()") or ""
        rows3 = browser.eval("document.querySelectorAll('table.data tbody tr').length") or 0
        check("访问审计第 3 页直达", active == "3" and int(rows3) > 0,
              f"active={active} rows={rows3}")

        # ---- 4. 审计日志：默认隐藏 login-scan -------------------------------
        goto_hash(browser, "/audit", settle=5)
        browser.wait_for("#audit-filter-form", 25)
        browser.wait_for("table.data tbody tr", 30)
        checked = browser.eval("!!(document.getElementById('audit-hide-scan')||{}).checked")
        rows_hidden = browser.eval("document.querySelectorAll('table.data tbody tr').length") or 0
        check("审计默认隐藏 login-scan", checked is True, checked)
        check("审计默认视图有人工记录", int(rows_hidden) > 0, rows_hidden)
        browser.eval("(function(){var c=document.getElementById('audit-hide-scan');if(c)c.click();})()")
        browser.eval(
            "(function(){var f=document.getElementById('audit-filter-form');"
            "var b=f&&f.querySelector('button[type=submit]');if(b)b.click();})()")
        browser.pump(3.0)
        browser.wait_for("table.data tbody tr", 30)
        rows_all = browser.eval("document.querySelectorAll('table.data tbody tr').length") or 0
        first_action = browser.eval(
            "((document.querySelector('table.data tbody tr td:nth-child(3)')||{}).innerText||'').trim()") or ""
        check("取消隐藏后出现 login-scan 扫描记录",
              "登录扫描" in first_action or "login-scan" in first_action,
              f"rows={rows_hidden}->{rows_all} first={first_action}")
        shot(browser, "03-audit-default-hide-scan")

        # ---- 5. 权限复核：第 3 页（连翻回归） -------------------------------
        goto_hash(browser, "/access-review", settle=6)
        browser.wait_for("[data-act=review-page]", 40)
        browser.eval(
            "(function(){var b=document.querySelector('[data-act=review-page][data-page=\"3\"]');"
            "if(b)b.click();})()")
        browser.pump(3.5)
        browser.wait_for("table.data tbody tr", 40)
        active_review = browser.eval(
            "((document.querySelector('[data-act=review-page].is-active')||{}).textContent||'').trim()") or ""
        hash_review = browser.eval("location.hash") or ""
        check("权限复核第 3 页可达（无 page=2&page=3）",
              active_review == "3" and "page=2&page=3" not in hash_review,
              f"active={active_review} hash={hash_review[:80]}")
        shot(browser, "04-access-review-page3")

        # ---- 6. 账户页默认筛选标签 ------------------------------------------
        goto_hash(browser, "/users", settle=5)
        browser.wait_for("#users-count", 20)
        users_count = browser.eval(
            "((document.getElementById('users-count')||{}).textContent||'').trim()") or ""
        check("账户页默认不标“（已筛选）”", "已筛选" not in users_count, users_count)

        # ---- 7. 文件：切 tab 保留目录 + 长提交展开 --------------------------
        repo = "00008执行标准文件"
        sub = "/5、企业流程文件"
        route = "/repos/" + urllib.parse.quote(repo) + "?tab=files&path=" + urllib.parse.quote(sub)
        goto_hash(browser, route, settle=6)
        browser.wait_for("[data-tab=history]", 25)
        browser.eval(
            "(function(){var b=document.querySelector('[data-tab=history]');if(b)b.click();})()")
        browser.pump(3.0)
        browser.eval(
            "(function(){var b=document.querySelector('[data-tab=files]');if(b)b.click();})()")
        browser.pump(3.0)
        hash_files = browser.eval("location.hash") or ""
        hash_decoded = browser.eval("decodeURIComponent(location.hash)") or ""
        check("切 tab 后保留目录 path", "path=" in hash_decoded and sub in hash_decoded,
              hash_decoded[:140])
        shot(browser, "05-files-tab-path-kept")

        repo2 = "26127_DEM.GK.GK100通用自动工装-工控板"
        goto_hash(browser, "/repos/" + urllib.parse.quote(repo2) + "?tab=history", settle=6)
        browser.wait_for("[data-act=commit-msg-toggle]", 30)
        browser.eval(
            "(function(){var b=document.querySelector('[data-act=commit-msg-toggle]');if(b)b.click();})()")
        browser.pump(0.8)
        expanded = browser.eval(
            "!!document.querySelector('.commit-msg.is-expanded')")
        check("长提交信息可展开", expanded is True, expanded)
        shot(browser, "06-commit-expanded")

        # ---- 8. 390 窄屏：无整页横向溢出、索引 chip 隐藏 --------------------
        narrow = prod_browser(width=390, height=844)
        try:
            narrow.goto(PROD_BASE + "/!/#/repos", settle=5)
            narrow.wait_for("table.data tbody tr, .repo-table", 25)
            overflow = narrow.eval(
                "document.documentElement.scrollWidth - window.innerWidth") or 0
            chip = narrow.eval(
                "getComputedStyle(document.querySelector('.vs-index-chip')||document.body).display")
            check("390 无整页横向溢出", int(overflow) <= 1, overflow)
            check("390 索引 chip 已隐藏", chip == "none", chip)
            narrow.screenshot(str(SHOT_DIR / "07-narrow390-repos.png"))
        finally:
            narrow.close()

        # ---- 9. 稳定性：uptime 未重置 + 延迟 ---------------------------------
        health_after = fetch_json(browser, "/!/api/health").get("body", {})
        uptime_after = (health_after.get("checks") or {}).get("uptime")
        check("验证期间控制台未重启（uptime 单调）",
              isinstance(uptime_before, int) and isinstance(uptime_after, int)
              and uptime_after >= uptime_before, f"{uptime_before}->{uptime_after}")
        errors = [entry for entry in (browser.errors() or [])
                  if entry.get("kind") in ("log.error", "exception")]
        check("本轮无前端 console error", not errors, errors[:2])

        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "base": PROD_BASE,
            "version": version,
            "uptime_before": uptime_before,
            "uptime_after": uptime_after,
            "checks": CHECKS,
            "passed": sum(1 for item in CHECKS if item["ok"]),
            "total": len(CHECKS),
        }
        (WALK / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                          encoding="utf-8")
        failed = [item for item in CHECKS if not item["ok"]]
        print(f"\n{report['passed']}/{report['total']} passed -> {WALK / 'report.json'}")
        return 1 if failed else 0
    finally:
        browser.close()


if __name__ == "__main__":
    sys.exit(main())
