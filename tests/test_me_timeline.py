"""「我的权限时间线」回归（v0.1.1-rc8 / 迭代 #9）。

覆盖：只返回本人相关 + 权限类动作、排除无关动作/他人记录、分页与 limit 上限、
未认证 401、只读不写审计。

Run:  python tests\\test_me_timeline.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-timeline-"))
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
    store.audit("bob", "request-apply", "repo:proj-pdf", "申请 proj-pdf 只读")
    store.audit("admin1", "request-approve", "bob", "批准 bob 的申请")
    store.audit("bob", "group", "@engineer", "加入组 engineer")
    store.audit("alice", "request-apply", "repo:secret", "alice 申请 secret")
    store.audit("bob", "login", "bob", "登录成功")  # 非权限类，不应出现
    store.audit("bob", "handover-inherit", "olduser", "继承 olduser 权限 -> bob")

    client = app_module.app.test_client()
    headers = {"X-Remote-User": "bob", "X-VSVN-Console": "1"}
    before = store.query_audit(limit=1)[1]
    resp = client.get("/admin/api/me/permissions/timeline", headers=headers)
    payload = resp.get_json() or {}
    items = payload.get("items") or []
    check("时间线 API 200", resp.status_code == 200 and payload.get("ok") is True, resp.status_code)
    actions = [row.get("action") for row in items]
    check("包含本人申请/组/交接记录",
          {"request-apply", "group", "handover-inherit"} <= set(actions), actions)
    check("包含“别人批准我”的记录", "request-approve" in actions, actions)
    check("排除他人记录（alice）",
          not any("alice" in str(row.get("detail")) for row in items), items)
    check("排除非权限类动作（login）", "login" not in actions, actions)
    after = store.query_audit(limit=1)[1]
    check("读取时间线不写审计", before == after, f"{before}->{after}")

    resp = client.get("/admin/api/me/permissions/timeline?limit=1&offset=1", headers=headers)
    page = (resp.get_json() or {}).get("items") or []
    check("分页 limit=1 生效", len(page) == 1, len(page))
    resp = client.get("/admin/api/me/permissions/timeline?limit=999", headers=headers)
    check("limit 上限 50", (resp.get_json() or {}).get("limit") == 50,
          (resp.get_json() or {}).get("limit"))

    anon = app_module.app.test_client().get("/admin/api/me/permissions/timeline")
    check("未认证 401", anon.status_code == 401, anon.status_code)

    # 直接调用 store 层：无用户返回空
    empty, total = store.query_permission_timeline("", 20, 0)
    check("空用户名返回空", empty == [] and total == 0, total)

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
