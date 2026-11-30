"""Ordinary accounts must only see their own commits.

The API forces `author = current_user` for viewers, and the summary/date
queries accept the same author filter. This test exercises the SQL layer with a
temporary database.

Run: python tests\\test_commit_scope.py
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="vsadmin-commits-")
os.environ["VSVSN_ADMIN_DATA"] = ROOT
os.environ["VSVSN_BACKUP_DB_DIR"] = os.path.join(ROOT, "_backup_db")
os.makedirs(os.path.join(ROOT, "_backup_db"), exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = os.path.join(ROOT, "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = os.path.join(ROOT, "templates")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import config  # noqa: E402
import store  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


try:
    store.init()
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO commits(repo, revision, author, day, ts, message, files) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                ("repoA", 1, "alice", "2026-11-20", "2026-11-20 10:00:00", "a1", 1),
                ("repoA", 2, "bob", "2026-11-20", "2026-11-20 11:00:00", "b1", 2),
                ("repoB", 3, "alice", "2026-11-20", "2026-11-20 12:00:00", "a2", 3),
                ("repoB", 4, "carol", "2026-11-21", "2026-11-21 09:00:00", "c1", 4),
            ],
        )
        conn.commit()

    rows, total = store.query_commits("2026-11-20", author="alice")
    check("query_commits 只返回本人", total == 2 and {r["author"] for r in rows} == {"alice"}, total)

    rows, total = store.query_commits("2026-11-20", author="alice", allowed={"repoA"})
    check("query_commits 叠加仓库范围", total == 1 and rows[0]["repo"] == "repoA", total)

    summary = store.commit_summary("2026-11-20", author="alice")
    check("summary 只统计本人", summary["total"] == 2 and
          [a["author"] for a in summary["authors"]] == ["alice"], summary)

    summary = store.commit_summary("2026-11-20", allowed={"repoA"}, author="alice")
    check("summary 叠加仓库范围", summary["total"] == 1 and
          [r["repo"] for r in summary["repos"]] == ["repoA"], summary)

    days = store.commit_days(author="alice")
    check("日期列表只统计本人", len(days) == 1 and days[0]["day"] == "2026-11-20"
          and days[0]["commits"] == 2, days)

    days = store.commit_days(author="bob")
    check("日期列表随作者变化", len(days) == 1 and days[0]["commits"] == 1, days)

    # API layer: a viewer who passes author=bob must still get only alice.
    import app as appmod  # noqa: E402

    appmod.current_user = lambda: "alice"
    appmod.role_of = lambda user: "viewer"
    appmod._user_scope = lambda user, role: {"readable": None, "writable": None, "partial": set()}
    appmod.indexer.maybe_refresh = lambda: None

    # v0.1.1-rc5：普通账号也能评审——按可见仓库看全部提交，author 参数正常生效。
    with appmod.app.test_request_context("/admin/api/commits?date=2026-11-20"):
        payload = appmod.api_commits.__wrapped__().get_json()
    check("viewer API 返回可见仓库全部作者", payload["total"] == 3 and
          {item["author"] for item in payload["items"]} == {"alice", "bob"}, payload["total"])
    check("viewer summary 含多名作者", [a["author"] for a in payload["summary"]["authors"]] == ["alice", "bob"],
          payload["summary"])

    with appmod.app.test_request_context("/admin/api/commits?date=2026-11-20&author=bob"):
        payload_bob = appmod.api_commits.__wrapped__().get_json()
    check("viewer API 尊重 author 筛选（评审按人看）", payload_bob["total"] == 1 and
          {item["author"] for item in payload_bob["items"]} == {"bob"}, payload_bob["total"])

    with appmod.app.test_request_context("/admin/api/commits/dates"):
        dates = appmod.api_commit_dates.__wrapped__().get_json()
    check("viewer 日期接口统计可见全部提交",
          len(dates["items"]) == 2 and dates["items"][0]["commits"] == 1
          and dates["items"][1]["commits"] == 3, dates)
finally:
    shutil.rmtree(ROOT, ignore_errors=True)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)
