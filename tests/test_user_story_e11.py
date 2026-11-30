"""用户故事 E11：权限申请审批全流程（v0.1.1-rc9 / 迭代 #28）。

普通用户申请 → 不能自批 → 管理员批准 → 授权写入生效 → 审计与通知 → 重复申请拒绝。

Run:  python tests\\test_user_story_e11.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-e11-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": ["manager"], "viewers": []}),
    encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import store  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def make_repo(name: str) -> None:
    folder = ROOT / name / "conf"
    folder.mkdir(parents=True, exist_ok=True)
    (ROOT / name / "format").write_text("5\n", encoding="ascii")
    (folder / "VisualSVN-SvnAuthz.ini").write_text("[/]\n", encoding="utf-8")


def main() -> int:
    store.init()
    make_repo("reqrepo")
    (ROOT / "htpasswd").write_text(
        "admin:$apr1$a\nmanager:$apr1$m\nrequester:$apr1$r\n", encoding="utf-8")
    vs._build_authz_snapshot()

    client = app_module.app.test_client()

    def as_user(name):
        return {"X-Remote-User": name, "X-VSVN-Console": "1"}

    created = client.post("/admin/api/requests", headers=as_user("requester"),
                          json={"repo": "reqrepo", "path": "/", "access": "r",
                                "reason": "接手项目需要只读", "allow_missing_path": True})
    payload = created.get_json() or {}
    items = payload.get("created") or payload.get("items") or []
    rid = (items[0].get("id") if items else "") or ""
    check("E11 普通用户提交申请成功", created.status_code in (200, 201) and bool(rid),
          payload)

    duplicate = client.post("/admin/api/requests", headers=as_user("requester"),
                            json={"repo": "reqrepo", "path": "/", "access": "r",
                                  "allow_missing_path": True})
    dup_payload = duplicate.get_json() or {}
    check("E11 重复申请被拒绝",
          "已有相同申请" in str(dup_payload.get("error") or "") or
          any("已有相同申请" in str(item.get("error", ""))
              for item in (dup_payload.get("errors") or [])), dup_payload)

    self_approve = client.post(f"/admin/api/requests/{rid}/approve",
                               headers=as_user("requester"), json={})
    check("E11 申请人不能自批", self_approve.status_code in (403, 400, 409),
          self_approve.status_code)

    approve = client.post(f"/admin/api/requests/{rid}/approve",
                          headers=as_user("admin"), json={"note": "同意"})
    check("E11 管理员批准成功", approve.status_code == 200, approve.status_code)
    sections = vs.authz_sections("reqrepo")
    check("E11 授权写入生效", sections.get("/", {}).get("requester") == "r", sections)
    row = store.get_access_request(rid)
    check("E11 申请状态为 approved", (row or {}).get("state") == "approved",
          (row or {}).get("state"))
    check("E11 申请带到期时间", bool((row or {}).get("expires_at")),
          (row or {}).get("expires_at"))
    _items, audit_total = store.query_audit(limit=50)
    check("E11 审批写审计", audit_total >= 1, audit_total)
    notices = store.list_notices("requester", "all", 20)
    check("E11 申请人收到审批结果通知", bool(notices),
          [(n.get("title")) for n in notices[:3]])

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
