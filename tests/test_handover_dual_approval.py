"""账户交接双人复核回归（v0.1.1-rc8 / 迭代 #11）。

覆盖：发起继承默认进入待复核、申请人不能自批、另一名超管批准后执行、
拒绝不改权限、重复处理 409、普通账号不可见待复核列表、审计记录。

Run:  python tests\\test_handover_dual_approval.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-dual-"))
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


def write_htpasswd(users: list[str]) -> None:
    (ROOT / "htpasswd").write_text(
        "".join(f"{user}:$apr1$fake{i}\n" for i, user in enumerate(users)),
        encoding="utf-8")


def main() -> int:
    store.init()
    make_repo("alpha", "[/]\nolduser = rw\n")
    make_repo("beta", "[/]\nold2 = rw\n")
    (ROOT / "groups.conf").write_text("[groups]\ngroup1 = olduser,newuser\n",
                                      encoding="utf-8")
    write_htpasswd(["olduser", "old2", "newuser", "admin", "manager", "viewer1"])
    vs._build_authz_snapshot()

    client = app_module.app.test_client()

    def post(path, actor, payload=None):
        headers = {"X-Remote-User": actor, "X-VSVN-Console": "1"}
        return client.post(path, json=payload or {}, headers=headers)

    def get(path, actor):
        headers = {"X-Remote-User": actor, "X-VSVN-Console": "1"}
        return client.get(path, headers=headers)

    # ---- 发起待复核：不立即改权限 --------------------------------------
    resp = post("/admin/api/accounts/olduser/inherit", "admin",
                {"target": "newuser", "reason": "离职交接", "require_approval": True})
    payload = resp.get_json() or {}
    pending_id = payload.get("pending") or ""
    check("发起双人复核返回 pending", resp.status_code == 200 and bool(pending_id),
          f"{resp.status_code} {payload}")
    alpha = vs.authz_sections("alpha").get("/", {})
    check("待复核阶段不动权限", alpha.get("olduser") == "rw", alpha)
    pending = store.list_handover_pending("pending", 10)
    check("待复核列表可见", any(item["id"] == pending_id for item in pending), len(pending))
    check("待复核记录带申请人与目标",
          any(item["actor"] == "admin" and item["target"] == "newuser"
              for item in pending), pending)

    # ---- 自批被拒 ------------------------------------------------------
    self_approve = post(f"/admin/api/handovers/pending/{pending_id}/approve", "admin")
    check("申请人不能自己复核（403）", self_approve.status_code == 403, self_approve.status_code)

    # ---- 另一名超管批准后执行 ------------------------------------------
    approve = post(f"/admin/api/handovers/pending/{pending_id}/approve", "manager",
                   {"note": "同意"})
    check("另一名超管批准并执行", approve.status_code == 200, approve.status_code)
    alpha = vs.authz_sections("alpha").get("/", {})
    check("批准后权限已转给新账户", alpha.get("newuser") == "rw" and "olduser" not in alpha,
          alpha)
    handovers = store.list_handovers("olduser", 10)
    check("生成 inherit 交接记录", bool(handovers) and handovers[0].get("mode") == "inherit",
          handovers[:1])
    _items, approve_audit = store.query_audit(action="handover-inherit-approve", limit=10)
    check("批准写审计", approve_audit >= 1, approve_audit)

    again = post(f"/admin/api/handovers/pending/{pending_id}/approve", "manager")
    check("重复批准返回 409", again.status_code == 409, again.status_code)

    # ---- 拒绝：不改权限 -------------------------------------------------
    resp2 = post("/admin/api/accounts/old2/inherit", "admin",
                 {"target": "newuser", "require_approval": True})
    pending2 = (resp2.get_json() or {}).get("pending") or ""
    reject = post(f"/admin/api/handovers/pending/{pending2}/reject", "manager",
                  {"note": "信息不全"})
    check("另一名超管可拒绝", reject.status_code == 200, reject.status_code)
    beta = vs.authz_sections("beta").get("/", {})
    check("拒绝后权限未变化", beta.get("old2") == "rw", beta)
    item2 = store.get_handover_pending(pending2)
    check("拒绝记录状态与备注", item2 and item2.get("state") == "rejected"
          and item2.get("note") == "信息不全", item2)
    _items, reject_audit = store.query_audit(action="handover-inherit-reject", limit=10)
    check("拒绝写审计", reject_audit >= 1, reject_audit)

    # ---- 权限边界 ------------------------------------------------------
    forbidden = get("/admin/api/handovers/pending", "viewer1")
    check("普通账号看不到待复核（403）", forbidden.status_code == 403, forbidden.status_code)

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
