"""只读复现：普通账号概览是否泄露全部作者/总量。"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from uxlab import Lab  # noqa: E402

VIEWER = "changhongyu"


def api(base, user, path):
    req = urllib.request.Request(base + path)
    req.add_header("X-Remote-User", user)
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main() -> int:
    lab = Lab("viewerprobe")
    lab.start()
    try:
        viewer_repos = api(lab.base, VIEWER, "/admin/api/repos?page=1&size=100")
        names = [r["name"] for r in (viewer_repos.get("items") or [])]
        print("viewer readable repos:", len(names), names[:5])
        if not names:
            print("viewer 没有可见仓库，改用第一个 fixture 仓库名做 activity 行")
            names = ["sample-repo"]
        conn = sqlite3.connect(str(lab.data / "admin.db"))
        cols = [row[1] for row in conn.execute("PRAGMA table_info(activity)")]
        print("activity columns:", cols)
        day = time.strftime("%Y-%m-%d")
        repo = names[0]
        rows = [
            (day, repo, VIEWER, 3),
            (day, repo, "admin", 7),
            (day, repo, "hudan", 5),
        ]
        for row in rows:
            conn.execute("INSERT INTO activity(day, repo, author, commits) VALUES (?,?,?,?)", row)
        conn.commit()
        conn.close()

        v_act = api(lab.base, VIEWER, "/admin/api/activity?days=30")
        a_act = api(lab.base, "admin", "/admin/api/activity?days=30")
        print("viewer /activity total=", v_act.get("total"),
              "authors=", [a.get("author") for a in (v_act.get("authors") or [])])
        print("admin  /activity total=", a_act.get("total"),
              "authors=", [a.get("author") for a in (a_act.get("authors") or [])])
        v_sum = api(lab.base, VIEWER, "/admin/api/summary")
        print("viewer /summary repos=", v_sum.get("repos"),
              "activity.total=", (v_sum.get("activity") or {}).get("total"),
              "activity.authors=", [(a.get("author"), a.get("commits"))
                                    for a in ((v_sum.get("activity") or {}).get("authors") or [])],
              "recent=", [(r.get("name"), r.get("author")) for r in (v_sum.get("recent") or [])])

        # 前端 DOM：作者排行
        browser = lab.browser(user=VIEWER)
        try:
            browser.goto(lab.base + "/#/info", settle=4)
            browser.wait_for("#author-rank", 20)
            rank_text = browser.eval("document.getElementById('author-rank').innerText") or ""
            sub = browser.eval("(document.getElementById('activity-sub')||{}).textContent || ''") or ""
            print("DOM author-rank:\n", rank_text)
            print("DOM activity-sub:", sub)
        finally:
            browser.close()
    finally:
        lab.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
