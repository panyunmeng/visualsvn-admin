"""作者排行“查看全部”接口回归（v0.1.1-rc14 / 迭代 #61）。

覆盖：返回全部作者（超过首页 10 条上限）、按提交数排序、分页、可见仓库范围、
天数收敛、未认证 401。

Run:  python tests\\test_activity_authors.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-authors-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import store  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def make_repo(name: str, authz: str) -> None:
    folder = ROOT / name / "conf"
    folder.mkdir(parents=True, exist_ok=True)
    (ROOT / name / "format").write_text("5\n", encoding="ascii")
    (folder / "VisualSVN-SvnAuthz.ini").write_text(authz, encoding="utf-8")


def main() -> int:
    store.init()
    make_repo("alpha", "[/]\nviewer1 = r\n")
    make_repo("beta", "[/]\n")
    (ROOT / "htpasswd").write_text("admin:$apr1$a\nviewer1:$apr1$v\n", encoding="utf-8")
    vs._build_authz_snapshot()
    today = time.strftime("%Y-%m-%d")
    with store.connect() as conn:
        rows = [("alpha", today, "user%02d" % i, 20 - i) for i in range(15)]
        rows += [("beta", today, "beta%02d" % i, 5) for i in range(4)]
        conn.executemany(
            "INSERT OR REPLACE INTO activity(repo, day, author, commits) VALUES (?,?,?,?)", rows)
        conn.commit()

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    data = client.get("/admin/api/activity/authors?days=30&limit=500", headers=admin).get_json() or {}
    items = data.get("items") or []
    check("全量作者超过概览 10 条上限", len(items) == 19 and data.get("total") == 19,
          f"items={len(items)} total={data.get('total')}")
    check("按提交数降序", (items[0].get("author") == "user00"
          and items[0].get("commits") == 20), items[:2])
    check("包含尾部作者", any(item.get("author") == "beta03" for item in items), items[-1:])
    page = client.get("/admin/api/activity/authors?days=30&limit=5&offset=5",
                      headers=admin).get_json() or {}
    check("分页 limit/offset", len(page.get("items") or []) == 5
          and (page.get("items") or [])[0].get("author") == items[5].get("author"),
          page.get("items"))
    check("days 收敛", (client.get("/admin/api/activity/authors?days=0",
                                  headers=admin).get_json() or {}).get("days") == 1)

    scoped = client.get("/admin/api/activity/authors?days=30", headers=viewer).get_json() or {}
    scoped_authors = {item.get("author") for item in scoped.get("items") or []}
    check("普通账号只看到可读仓库作者", scoped_authors == {"user%02d" % i for i in range(15)},
          scoped_authors)
    check("未认证 401", client.get("/admin/api/activity/authors").status_code == 401)

    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + str(detail) + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    sys.exit(code)
