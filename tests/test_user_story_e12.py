"""用户故事 E12：临时权限到期自动回收（v0.1.1-rc10 / 迭代 #38）。

申请并批准临时权限 → 到期后自动回收 authz → 申请状态 expired → 通知申请人/审批人
→ 审计留痕；规则被手工修改时不误删（conflict 保持 approved + last_error）。

Run:  python tests\\test_user_story_e12.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-e12-"))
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
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def make_repo(name: str) -> None:
    folder = ROOT / name / "conf"
    folder.mkdir(parents=True, exist_ok=True)
    (ROOT / name / "format").write_text("5\n", encoding="ascii")
    (folder / "VisualSVN-SvnAuthz.ini").write_text("[/]\n", encoding="utf-8")


def force_expired(rid: str) -> None:
    with store.connect() as conn:
        conn.execute("UPDATE access_request SET expires_at = ? WHERE id = ?",
                     ("2020-01-01T00:00:00+08:00", rid))
        conn.commit()


def main() -> int:
    store.init()
    make_repo("alpha")
    (ROOT / "htpasswd").write_text("admin:$apr1$a\nbob:$apr1$b\n", encoding="utf-8")
    vs._build_authz_snapshot()
    client = app_module.app.test_client()

    def as_user(name):
        return {"X-Remote-User": name, "X-VSVN-Console": "1"}

    created = client.post("/admin/api/requests", headers=as_user("bob"),
                          json={"repo": "alpha", "path": "/", "access": "r",
                                "allow_missing_path": True, "days": 1})
    payload = created.get_json() or {}
    items = payload.get("created") or payload.get("items") or []
    rid = (items[0].get("id") if items else "") or ""
    check("E12 临时申请创建", bool(rid), payload)

    approve = client.post(f"/admin/api/requests/{rid}/approve",
                          headers=as_user("admin"), json={})
    check("E12 批准临时权限", approve.status_code == 200, approve.status_code)
    check("E12 权限已写入", vs.authz_sections("alpha").get("/", {}).get("bob") == "r",
          vs.authz_sections("alpha"))

    force_expired(rid)
    expired_count = app_module.expire_access_requests()
    check("E12 到期任务回收 1 条", expired_count == 1, expired_count)
    check("E12 authz 已移除", "bob" not in vs.authz_sections("alpha").get("/", {}),
          vs.authz_sections("alpha"))
    row = store.get_access_request(rid)
    check("E12 申请状态 expired", (row or {}).get("state") == "expired", (row or {}).get("state"))
    notices = store.list_notices("bob", "all", 20)
    check("E12 申请人收到到期通知",
          any("到期" in (n.get("title") or "") or "回收" in (n.get("body") or "") for n in notices),
          [(n.get("title")) for n in notices[:3]])
    _items, audit_total = store.query_audit(action="request-expire", limit=10)
    check("E12 到期回收写审计", audit_total >= 1, audit_total)

    # 规则被手工修改：不误删
    created2 = client.post("/admin/api/requests", headers=as_user("bob"),
                           json={"repo": "alpha", "path": "/", "access": "r",
                                 "allow_missing_path": True, "days": 1})
    items2 = ((created2.get_json() or {}).get("created")
              or (created2.get_json() or {}).get("items") or [])
    rid2 = (items2[0].get("id") if items2 else "") or ""
    client.post(f"/admin/api/requests/{rid2}/approve", headers=as_user("admin"), json={})
    vs.write_authz("alpha", "[/]\nbob = rw\n")
    vs._build_authz_snapshot()
    force_expired(rid2)
    count2 = app_module.expire_access_requests()
    check("E12 规则冲突不回收", count2 == 0, count2)
    check("E12 冲突权限保留", vs.authz_sections("alpha").get("/", {}).get("bob") == "rw",
          vs.authz_sections("alpha"))
    row2 = store.get_access_request(rid2)
    check("E12 冲突申请回退 approved",
          (row2 or {}).get("state") == "approved"
          and "规则已被修改" in str((row2 or {}).get("last_error") or ""), row2)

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
