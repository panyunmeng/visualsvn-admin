"""通知中心批量已读/撤销回归（v0.1.1-rc10 / 迭代 #31）。

覆盖：批量标记已读、撤销为未读、只作用于自己的通知、非法参数、空选择。

Run:  python tests\\test_notice_bulk.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-noticebulk-"))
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


def unread(user: str) -> int:
    return len(store.list_notices(user, "unread", 100))


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$a\nbob:$apr1$b\nalice:$apr1$c\n",
                                   encoding="utf-8")
    store.add_notice("bob", "access-change", "N1", "body")
    store.add_notice("bob", "account-attr", "N2", "body")
    store.add_notice("bob", "system", "N3", "body")
    store.add_notice("alice", "access-change", "A1", "body")
    bob_ids = [n["id"] for n in store.list_notices("bob", "all", 100)]
    alice_id = store.list_notices("alice", "all", 100)[0]["id"]

    client = app_module.app.test_client()
    bob = {"X-Remote-User": "bob", "X-VSVN-Console": "1"}

    resp = client.post("/admin/api/me/notices/bulk", json={"ids": bob_ids[:2], "action": "read"},
                       headers=bob)
    check("批量已读 200", resp.status_code == 200 and (resp.get_json() or {}).get("changed") == 2,
          resp.get_json())
    check("bob 未读剩 1 条", unread("bob") == 1, unread("bob"))
    check("alice 通知不受影响", unread("alice") == 1, unread("alice"))

    undo = client.post("/admin/api/me/notices/bulk", json={"ids": bob_ids[:2], "action": "unread"},
                       headers=bob)
    check("撤销为未读", undo.status_code == 200 and unread("bob") == 3, unread("bob"))

    steal = client.post("/admin/api/me/notices/bulk", json={"ids": [alice_id], "action": "read"},
                        headers=bob)
    check("不能标记别人的通知", steal.status_code == 200
          and (steal.get_json() or {}).get("changed") == 0 and unread("alice") == 1,
          steal.get_json())

    bad = client.post("/admin/api/me/notices/bulk", json={"ids": bob_ids, "action": "delete"},
                      headers=bob)
    check("非法动作 400", bad.status_code == 400, bad.status_code)
    empty = client.post("/admin/api/me/notices/bulk", json={"ids": []}, headers=bob)
    check("空选择 400", empty.status_code == 400, empty.status_code)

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
