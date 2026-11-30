"""通知偏好设置回归（v0.1.1-rc8 / 迭代 #17）。

覆盖：默认全开、关闭某类后 add_notice 跳过、安全类强制开启、按用户隔离、
非法值 400、重新开启、审计。

Run:  python tests\\test_notice_prefs.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-prefs-"))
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


def count_notices(user="bob"):
    return len(store.list_notices(user, "all", 100))


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nbob:$apr1$y\n", encoding="utf-8")
    client = app_module.app.test_client()
    headers = {"X-Remote-User": "bob", "X-VSVN-Console": "1"}

    defaults = client.get("/admin/api/me/notifications/prefs", headers=headers).get_json() or {}
    check("默认偏好全开", (defaults.get("prefs") or {}) ==
          {"security": True, "access": True, "account": True, "system": True}, defaults)

    store.add_notice("bob", "access-change", "A", "body")
    store.add_notice("bob", "account-attr", "B", "body")
    check("默认接收 access/account 通知", count_notices() == 2, count_notices())

    resp = client.put("/admin/api/me/notifications/prefs",
                      json={"prefs": {"access": False}}, headers=headers)
    check("保存偏好 200", resp.status_code == 200, resp.status_code)
    store.add_notice("bob", "access-change", "A2", "body")
    check("关闭 access 后跳过该类通知", count_notices() == 2, count_notices())
    store.add_notice("bob", "handover-assigned", "H", "body")
    check("handover 也属于 access，同样跳过", count_notices() == 2, count_notices())
    store.add_notice("bob", "security-alert", "S", "body")
    check("安全类通知强制开启", count_notices() == 3, count_notices())
    store.add_notice("bob", "account-attr", "B2", "body")
    check("account 类未关闭仍接收", count_notices() == 4, count_notices())

    client.put("/admin/api/me/notifications/prefs",
               json={"prefs": {"security": False, "access": True}}, headers=headers)
    check("security 不能关闭", store.get_notify_prefs("bob")["security"] is True,
          store.get_notify_prefs("bob"))
    store.add_notice("bob", "access-change", "A3", "body")
    check("重新开启 access 后恢复接收", count_notices() == 5, count_notices())

    # 按用户隔离
    store.add_notice("admin", "access-change", "P", "body")
    check("其他用户偏好独立", count_notices("admin") == 1, count_notices("admin"))

    bad = client.put("/admin/api/me/notifications/prefs",
                     json={"prefs": {"access": "yes"}}, headers=headers)
    check("非布尔值 400", bad.status_code == 400, bad.status_code)
    empty = client.put("/admin/api/me/notifications/prefs", json={}, headers=headers)
    check("空偏好 400", empty.status_code == 400, empty.status_code)
    _items, audit_total = store.query_audit(action="notice-prefs", limit=10)
    check("偏好变更写审计", audit_total >= 1, audit_total)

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
