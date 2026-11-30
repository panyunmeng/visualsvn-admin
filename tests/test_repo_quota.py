"""仓库容量配额预警回归（v0.1.1-rc8 / 迭代 #16）。

覆盖：设置/查询/取消配额、80/95 阈值告警、非法值 400、审计、权限边界。

Run:  python tests\\test_repo_quota.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-quota-"))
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


MB = 1024 ** 2
GB = 1024 ** 3


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nviewer1:$apr1$y\n", encoding="utf-8")
    with store.connect() as conn:
        now = store.now()
        conn.executemany(
            "INSERT INTO repo_stats(name, revision, size_bytes, indexed_at) VALUES (?,?,?,?)",
            [("alpha", 1, 100 * MB, now), ("beta", 2, 950 * MB, now),
             ("gamma", 3, 10 * MB, now)])
        conn.commit()

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    resp = client.put("/admin/api/repos/alpha/quota", json={"bytes": 100 * MB}, headers=admin)
    check("设置配额 200", resp.status_code == 200, resp.status_code)
    got = client.get("/admin/api/repos/alpha/quota", headers=admin).get_json() or {}
    check("查询配额正确", got.get("quota") == 100 * MB and got.get("size") == 100 * MB, got)
    overview = client.get("/admin/api/repos/quota-overview", headers=admin).get_json() or {}
    item = next((i for i in overview.get("items") or [] if i["repo"] == "alpha"), {})
    check("概览使用率 100% 且 danger", item.get("percent") == 100.0 and item.get("level") == "danger",
          item)

    client.put("/admin/api/repos/beta/quota", json={"bytes": GB}, headers=admin)
    overview = client.get("/admin/api/repos/quota-overview", headers=admin).get_json() or {}
    beta = next((i for i in overview.get("items") or [] if i["repo"] == "beta"), {})
    check("beta 92.8% 为 warn", beta.get("level") == "warn", beta)

    warnings = app_module._quota_warnings()
    check("告警包含 danger 与 warn",
          any(w["level"] == "danger" and "alpha" in w["message"] for w in warnings)
          and any(w["level"] == "warn" and "beta" in w["message"] for w in warnings),
          warnings)

    bad = client.put("/admin/api/repos/alpha/quota", json={"bytes": -1}, headers=admin)
    check("负数配额 400", bad.status_code == 400, bad.status_code)
    bad2 = client.put("/admin/api/repos/alpha/quota", json={"bytes": "abc"}, headers=admin)
    check("非数字配额 400", bad2.status_code == 400, bad2.status_code)
    huge = client.put("/admin/api/repos/alpha/quota", json={"bytes": 11 * 1024 ** 4}, headers=admin)
    check("超过 10TB 400", huge.status_code == 400, huge.status_code)

    cleared = client.put("/admin/api/repos/alpha/quota", json={"bytes": 0}, headers=admin)
    check("0 表示取消配额", cleared.status_code == 200)
    got = client.get("/admin/api/repos/alpha/quota", headers=admin).get_json() or {}
    check("取消后配额为 0", got.get("quota") == 0, got)

    _items, audit_total = store.query_audit(action="repo-quota", limit=20)
    check("配额变更写审计", audit_total >= 3, audit_total)
    denied = client.put("/admin/api/repos/alpha/quota", json={"bytes": MB}, headers=viewer)
    check("普通账号不能改配额（403）", denied.status_code == 403, denied.status_code)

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
