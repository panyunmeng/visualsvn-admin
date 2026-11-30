"""svn:log 改写历史存储与接口接线回归（rc55）。

事实：SVN 不保留 revprop 历史，旧日志只在 pre-revprop-change 钩子放行前可读；
因此内容必须在钩子侧上报（截断 4096），后端 log_rewrites 表留痕，180 天保留。

覆盖：
1) store.init 幂等（两次不报错）；
2) add/get/for 字段与排序；
3) 钩子重试不重复写（UNIQUE 去重）；
4) 超长内容截断到 4096 且 truncated=1；
5) latest/recent 按 actor 过滤；
6) prune 按时间删除；
7) 钩子上报字段与接口接线（静态断言）。
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

DATA = tempfile.mkdtemp(prefix="vsadmin-rewrites-test-")
os.environ["VSVSN_ADMIN_DATA"] = DATA
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = tempfile.mkdtemp(prefix="vsadmin-rewrites-repos-")
os.environ["VSVSN_TEMPLATE_DIRS"] = ""

import config  # noqa: E402,F401
import store  # noqa: E402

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


def main() -> int:
    app_src = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    guard_src = (ROOT / "deploy" / "revprop-guard.ps1").read_text(encoding="utf-8-sig")
    store_src = (ROOT / "backend" / "store.py").read_text(encoding="utf-8-sig")
    check("钩子上报 old_log/new_log/truncated", all(
        token in guard_src for token in ("old_log", "new_log", "truncated")))
    check("接口接线（history/diff）",
          "/admin/api/quality/rewrite-history" in app_src and "/admin/api/quality/rewrite-diff" in app_src)
    check("store 暴露三个函数", all(name in store_src for name in (
        "def log_rewrite_add", "def log_rewrites_for", "def log_rewrites_prune")))

    store.init()
    store.init()  # 幂等
    check("store.init 幂等", True)

    added = store.log_rewrite_add(
        "26218_测试仓", 12, "admin", "author",
        "旧日志：修复堵转", "新日志：修复 GDJ206 堵转误报，版本 R1.2",
        "oldsha", "newsha", at="2026-11-27T01:00:00")
    check("新增一行", added == 1, added)
    row = store.log_rewrite_get(1)
    check("按 id 读取字段完整",
          row and row["repo"] == "26218_测试仓" and row["revision"] == 12
          and row["actor"] == "admin" and row["authz"] == "author"
          and "GDJ206" in row["new_log"], row)

    dup = store.log_rewrite_add(
        "26218_测试仓", 12, "admin", "author",
        "旧日志：修复堵转", "新日志：修复 GDJ206 堵转误报，版本 R1.2",
        "oldsha", "newsha", at="2026-11-27T01:00:00")
    check("重试不重复写（UNIQUE 去重）", dup == 0, dup)
    later = store.log_rewrite_add(
        "26218_测试仓", 12, "admin", "admin",
        "第二版", "第三版", at="2026-11-27T02:00:00")
    check("不同时间可再写", later == 1, later)
    rows = store.log_rewrites_for("26218_测试仓", 12)
    check("列表按时间倒序且含两条", len(rows) == 2 and rows[0]["at"].startswith("2026-11-27T02"), rows)

    # 钩子上报的是绝对路径，落库必须归一化到仓库名，否则按仓名查不到（rc55 生产实改测试发现）
    store.log_rewrite_add(r"D:\SVNRepo\26218_测试仓", 99, "admin", "admin",
                          "a", "b", at="2026-11-27T03:00:00")
    check("钩子绝对路径归一化为仓库名", len(store.log_rewrites_for("26218_测试仓", 99)) == 1,
          store.log_rewrites_for("26218_测试仓", 99))

    big = "长" * 5000
    store.log_rewrite_add("repo-big", 7, "x", "admin", big, big, at="2026-11-26T00:00:00")
    big_row = store.log_rewrites_for("repo-big", 7)[0]
    check("超长内容截断到 4096", len(big_row["old_log"]) == store.LOG_REWRITE_CAP
          and len(big_row["new_log"]) == store.LOG_REWRITE_CAP, len(big_row["old_log"]))
    check("截断标记为 1", int(big_row["truncated"]) == 1, big_row["truncated"])

    mine = store.log_rewrites_recent("admin")
    check("按 actor 过滤", mine and all(item["actor"] == "admin" for item in mine), mine)
    allrows = store.log_rewrites_recent("")
    check("不带 actor 返回全部", len(allrows) >= 3, len(allrows))

    removed = store.log_rewrites_prune("2026-11-27T00:00:00")
    check("prune 删除早于阈值（含 big 记录）", removed == 1, removed)
    check("prune 后 11-26 的旧记录被清掉", store.log_rewrites_for("repo-big", 7) == [],
          store.log_rewrites_for("repo-big", 7))

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
