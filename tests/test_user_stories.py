"""用户故事端到端验收脚本（v0.1.1-rc9 / 迭代 #25）。

E9 新员工入职：建号 → 入组 → 组授权仓库 → 验证生效 → 审计留痕。
E10 离职交接：停用/继承权限 → 双人复核 → 组与仓库权限转移 → 审计链完整。

Run:  python tests\\test_user_stories.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-stories-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin", "manager"], "admins": [], "viewers": []}),
    encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import groups  # noqa: E402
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
    make_repo("alpha", "[/]\n")
    make_repo("beta", "[/]\nolduser = rw\n")
    (ROOT / "groups.conf").write_text("[groups]\noldgroup = olduser\n", encoding="utf-8")
    (ROOT / "htpasswd").write_text(
        "admin:$apr1$a\nmanager:$apr1$m\nolduser:$apr1$o\n",
        encoding="utf-8")
    vs._build_authz_snapshot()

    client = app_module.app.test_client()

    def as_user(name):
        return {"X-Remote-User": name, "X-VSVN-Console": "1"}

    superadmin = as_user("admin")

    # ================= E9：新员工入职 =================
    created = client.post("/admin/api/users",
                          json={"username": "newhire", "password": "welcome123"},
                          headers=superadmin)
    check("E9 建号成功", created.status_code == 200, created.status_code)
    check("E9 账号出现在 htpasswd", "newhire" in vs.list_users())

    group = client.post("/admin/api/groups",
                        json={"name": "qa-team", "members": ["newhire"]},
                        headers=superadmin)
    check("E9 创建分组并加入新员工", group.status_code == 200, group.status_code)
    groups_data = client.get("/admin/api/groups", headers=superadmin).get_json() or {}
    qa = next((g for g in groups_data.get("items") or [] if g.get("name") == "qa-team"), {})
    check("E9 分组成员正确",
          [m.get("username") for m in (qa.get("members") or [])] == ["newhire"], qa)

    grant = client.post("/admin/api/repos/alpha/access/rules",
                        json={"path": "/", "account": "@qa-team", "access": "r"},
                        headers=superadmin)
    check("E9 组授权仓库成功", grant.status_code in (200, 202), grant.status_code)
    sections = vs.authz_sections("alpha")
    check("E9 authz 写入组规则", sections.get("/", {}).get("@qa-team") == "r", sections)
    group_map = {item["name"]: item["members"] for item in groups.list_groups()}
    access = vs.effective_access(sections, "newhire", group_map, "/")
    check("E9 新员工生效权限为可读", access in ("read", "r"), access)
    _items, audit_total = store.query_audit(limit=50)
    check("E9 入职操作有审计", audit_total >= 1, audit_total)

    # ================= E10：离职交接 =================
    req = client.post("/admin/api/accounts/olduser/inherit",
                      json={"target": "newhire", "reason": "离职交接", "require_approval": True},
                      headers=as_user("manager"))
    pending = (req.get_json() or {}).get("pending") or ""
    check("E10 提交双人复核", req.status_code == 200 and bool(pending), req.status_code)
    check("E10 待复核阶段不动权限",
          vs.authz_sections("beta").get("/", {}).get("olduser") == "rw",
          vs.authz_sections("beta"))

    approve = client.post(f"/admin/api/handovers/pending/{pending}/approve",
                          json={"note": "同意交接"}, headers=as_user("admin"))
    check("E10 第二人批准执行", approve.status_code == 200, approve.status_code)
    beta = vs.authz_sections("beta").get("/", {})
    check("E10 仓库权限转给新员工", beta.get("newhire") == "rw" and "olduser" not in beta, beta)
    check("E10 源账户已停用/移除", "olduser" not in vs.list_users(), vs.list_users())
    handovers = store.list_handovers("olduser", 10)
    check("E10 生成交接记录", bool(handovers) and handovers[0].get("mode") == "inherit",
          handovers[:1])
    chain = store.verify_audit_chain()
    check("E10 审计链完整", bool(chain.get("ok")), chain)
    _items, approve_audit = store.query_audit(action="handover-inherit-approve", limit=10)
    check("E10 批准有审计", approve_audit >= 1, approve_audit)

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
