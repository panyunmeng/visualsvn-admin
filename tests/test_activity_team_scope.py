"""普通账号「团队竞争视图」回归（v0.1.1-rc5）。

产品要求（用户明确）：普通账号在概览应看到**可见仓库范围内的团队提交总量与
多作者排行**（竞争氛围），个人统计放在个人中心；最近提交显示可见仓库的提交。
所以：
- /activity、/summary.activity 对 viewer 只按仓库范围过滤，**不按作者过滤**；
- 个人中心 /me/profile 仍只统计本人（query_user_activity）；
- 仓库范围外（allowed 之外）的数据仍然不可见。

Run:  python tests\\test_activity_team_scope.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

tmp = Path(tempfile.mkdtemp(prefix="vsadmin-team-activity-"))
for name in ("data", "repos", "templates"):
    (tmp / name).mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_ADMIN_DATA"] = str(tmp / "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = str(tmp / "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(tmp / "templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"

import app as app_module  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def main() -> int:
    store.init()
    day = time.strftime("%Y-%m-%d")
    with sqlite3.connect(str(tmp / "data" / "admin.db")) as conn:
        rows = [
            (day, "repo-a", "alice", 3),
            (day, "repo-a", "bob", 7),
            (day, "repo-b", "bob", 11),
            (day, "repo-outside", "mallory", 100),
        ]
        conn.executemany("INSERT INTO activity(day, repo, author, commits) VALUES (?,?,?,?)", rows)
        commit_rows = [
            ("repo-a", 1, "alice", day, day + "T09:00:00+08:00", "fix a", 2),
            ("repo-a", 2, "bob", day, day + "T10:00:00+08:00", "review a", 1),
            ("repo-b", 1, "bob", day, day + "T11:00:00+08:00", "feat b", 3),
            ("repo-outside", 1, "mallory", day, day + "T12:00:00+08:00", "outside", 1),
        ]
        conn.executemany(
            "INSERT INTO commits(repo, revision, author, day, ts, message, files) VALUES (?,?,?,?,?,?,?)",
            commit_rows)
        conn.commit()

    team = store.query_activity(30, None, "")
    check("团队视图：作者排行包含多人", {a["author"] for a in team["authors"]} == {"alice", "bob", "mallory"},
          [a["author"] for a in team["authors"]])
    check("团队视图：总量为全部提交", team["total"] == 121, team["total"])

    scoped = store.query_activity(30, {"repo-a", "repo-b"}, "")
    check("普通账号：只统计可见仓库", scoped["total"] == 21, scoped["total"])
    check("普通账号：作者排行仍是可见仓库内的多人",
          {a["author"] for a in scoped["authors"]} == {"alice", "bob"},
          [a["author"] for a in scoped["authors"]])
    check("仓库范围外数据不可见", "mallory" not in {a["author"] for a in scoped["authors"]})

    mine = store.query_user_activity("alice", 30)
    mine_total = sum(int(item.get("commits") or 0) for item in mine.get("series") or [])
    check("个人中心仍只统计本人", mine_total == 3, mine_total)

    app_src = (ROOT / "backend/app.py").read_text(encoding="utf-8")
    check("api_activity 不再按 viewer 过滤作者",
          'store.query_activity(days, allowed, "")' in app_src
          and 'query_activity(days, allowed, user if role' not in app_src,
          "api_activity team view")
    check("summary 的 activity 使用团队视图",
          'store.query_activity(14, allowed, "")' in app_src)
    check("summary 不再按 viewer 过滤最近提交",
          "an ordinary account only sees its own last commits" not in app_src)

    items, total = store.query_commits(day, "", "", "", 100, 0, {"repo-a", "repo-b"})
    check("提交审计：可见仓库内多人提交都能看到", total == 3,
          f"total={total} authors={[i.get('author') for i in items]}")
    check("提交审计：作者是多人的（可评审）",
          {i.get("author") for i in items} == {"alice", "bob"},
          [i.get("author") for i in items])
    outside, outside_total = store.query_commits(day, "", "", "", 100, 0, {"repo-a", "repo-b"})
    check("提交审计：范围外仓库不可见", "mallory" not in {i.get("author") for i in outside_total and outside})
    days = store.commit_days({"repo-a", "repo-b"}, "")
    check("日期选择器按可见仓库统计（不按作者）", bool(days) and days[0].get("commits") == 3,
          days[:2])
    def _func_body(src: str, name: str) -> str:
        start = src.find("def " + name + "(")
        if start < 0:
            return ""
        nxt = src.find("\ndef ", start + 1)
        return src[start:nxt if nxt > 0 else len(src)]

    check("api_commits 不再强制 viewer=本人",
          "author = user" not in _func_body(app_src, "api_commits"),
          "api_commits team audit")
    check("commit_days 不再按 viewer 过滤作者", 'store.commit_days(allowed, "")' in app_src)

    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + str(detail) + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
