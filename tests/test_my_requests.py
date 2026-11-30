"""普通用户「我的申请」回归（v0.1.1-rc10 / 迭代 #33）。

覆盖：查看本人申请、撤回 pending、撤回他人 403、已批准不能按撤回处理、
状态筛选、撤回审计。

Run:  python tests\\test_my_requests.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-myreq-"))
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


def main() -> int:
    store.init()
    make_repo("reqrepo")
    (ROOT / "htpasswd").write_text(
        "admin:$apr1$a\nrequester:$apr1$r\nbob:$apr1$b\n", encoding="utf-8")
    vs._build_authz_snapshot()
    client = app_module.app.test_client()

    def as_user(name):
        return {"X-Remote-User": name, "X-VSVN-Console": "1"}

    req = client.post("/admin/api/requests", headers=as_user("requester"),
                      json={"repo": "reqrepo", "path": "/", "access": "r",
                            "allow_missing_path": True})
    payload = req.get_json() or {}
    created = payload.get("created") or payload.get("items") or []
    rid = (created[0].get("id") if created else "") or ""
    check("申请创建成功", bool(rid), payload)

    other = client.post("/admin/api/requests", headers=as_user("bob"),
                        json={"repo": "reqrepo", "path": "/", "access": "r",
                              "allow_missing_path": True})
    other_payload = other.get_json() or {}
    other_created = other_payload.get("created") or other_payload.get("items") or []
    other_id = (other_created[0].get("id") if other_created else "") or ""
    check("第二条申请创建", bool(other_id), other_payload)

    mine = client.get("/admin/api/requests?scope=mine", headers=as_user("requester"))
    items = (mine.get_json() or {}).get("items") or []
    check("我的申请只包含本人", [item["id"] for item in items] == [rid],
          [item["id"] for item in items])

    steal = client.post(f"/admin/api/requests/{other_id}/revoke", headers=as_user("requester"),
                        json={})
    check("不能撤回他人申请", steal.status_code == 403, steal.status_code)

    withdraw = client.post(f"/admin/api/requests/{rid}/revoke", headers=as_user("requester"),
                           json={})
    check("撤回自己的待审批申请", withdraw.status_code == 200, withdraw.status_code)
    row = store.get_access_request(rid)
    check("申请状态变为 revoked", (row or {}).get("state") == "revoked",
          (row or {}).get("state"))

    filtered = client.get("/admin/api/requests?scope=mine&state=revoked",
                          headers=as_user("requester"))
    filtered_items = (filtered.get_json() or {}).get("items") or []
    check("状态筛选只返回已撤回", [item["id"] for item in filtered_items] == [rid],
          [item["id"] for item in filtered_items])

    approve = client.post(f"/admin/api/requests/{other_id}/approve", headers=as_user("admin"),
                          json={})
    check("另一条申请可被批准", approve.status_code == 200, approve.status_code)
    approved_withdraw = client.post(f"/admin/api/requests/{other_id}/revoke",
                                    headers=as_user("bob"), json={})
    check("已批准不能按“撤回”处理", approved_withdraw.status_code != 200,
          approved_withdraw.status_code)

    # rc81：到期回收后的申请要能按状态筛出，并有再次申请的出口。
    from datetime import datetime, timedelta, timezone
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    store.update_access_request(other_id, state="approved", expires_at=past)
    expired_count = app_module.expire_access_requests()
    expired_row = store.get_access_request(other_id) or {}
    check("到期自动回收记为 expired", expired_row.get("state") == "expired",
          (expired_count, expired_row.get("state")))
    expired_list = (client.get("/admin/api/requests?scope=mine&state=expired",
                               headers=as_user("bob")).get_json() or {}).get("items") or []
    check("按已到期状态可筛出本人申请", [item["id"] for item in expired_list] == [other_id],
          [item["id"] for item in expired_list])

    _items, audit_total = store.query_audit(action="request-revoke", limit=10)
    check("撤回写审计", audit_total >= 1, audit_total)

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
