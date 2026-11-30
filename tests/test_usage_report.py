"""使用报表回归（v0.1.1-rc9 / 迭代 #23）。

覆盖：近 N 天提交聚合、活跃仓库/作者排序、SVN 访问量与失败认证、权限边界。

Run:  python tests\\test_usage_report.py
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

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-usage-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nviewer1:$apr1$y\n", encoding="utf-8")
    today = time.strftime("%Y-%m-%d")
    now_epoch = time.time()
    ts = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    with store.connect() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO activity(repo, day, author, commits) VALUES (?,?,?,?)",
            [("alpha", today, "bob", 5), ("alpha", today, "carol", 2),
             ("beta", today, "bob", 1)])
        conn.executemany(
            "INSERT INTO svn_access(ts, ts_epoch, username, ip, action, method, repo, path, uri, "
            "status, bytes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(ts, now_epoch, "bob", "127.0.0.1", "update /x r1", "GET", "alpha", "/x", "/alpha/x", 200, 10),
             (ts, now_epoch, "bob", "127.0.0.1", "-", "GET", "alpha", "/", "/alpha/", 401, 0),
             (ts, now_epoch, "carol", "127.0.0.1", "commit /y r2", "GET", "beta", "/y", "/beta/y", 200, 20),
             (ts, now_epoch, "dave", "127.0.0.1", "-", "GET", "beta", "/", "/beta/", 403, 0)])
        conn.commit()

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    resp = client.get("/admin/api/reports/usage?days=30", headers=admin)
    report = ((resp.get_json() or {}).get("report") or {})
    check("报表接口 200", resp.status_code == 200 and bool(report), resp.status_code)
    check("提交总数 8", report.get("commit_total") == 8, report.get("commit_total"))
    check("活跃仓库 alpha 第一",
          (report.get("top_repos") or [{}])[0] == {"repo": "alpha", "commits": 7},
          report.get("top_repos"))
    check("活跃作者 bob 第一",
          (report.get("top_authors") or [{}])[0] == {"author": "bob", "commits": 6},
          report.get("top_authors"))
    check("SVN 访问 4 次/3 用户",
          report.get("access_total") == 4 and report.get("access_users") == 3,
          f"{report.get('access_total')}/{report.get('access_users')}")
    check("失败认证 2 次", report.get("fail_total") == 2, report.get("fail_total"))
    check("失败认证按天聚合", bool(report.get("fail_series")), report.get("fail_series"))

    clamp = client.get("/admin/api/reports/usage?days=0", headers=admin)
    check("days 自动收敛到 1", ((clamp.get_json() or {}).get("report") or {}).get("days") == 1,
          (clamp.get_json() or {}).get("report"))
    denied = client.get("/admin/api/reports/usage", headers=viewer)
    check("普通账号 403", denied.status_code == 403, denied.status_code)

    export = client.get("/admin/api/reports/usage/export?days=30", headers=admin)
    body = export.get_data(as_text=True)
    check("CSV 导出 200 且为 text/csv",
          export.status_code == 200 and "text/csv" in (export.headers.get("Content-Type") or ""),
          export.headers.get("Content-Type"))
    check("CSV 含表头与合计", "类型,名称,数值" in body and "提交总数" in body, body[:120])
    check("CSV 含活跃仓库与作者", "alpha" in body and "bob" in body, body[:200])
    check("CSV 带下载文件名", "usage-report-30d.csv" in
          (export.headers.get("Content-Disposition") or ""),
          export.headers.get("Content-Disposition"))
    denied_export = client.get("/admin/api/reports/usage/export", headers=viewer)
    check("普通账号导出 403", denied_export.status_code == 403, denied_export.status_code)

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
