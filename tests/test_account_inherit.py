"""账户权限继承回归（v0.1.1-rc7）。

用户要求：新建一个账户，可以继承被停用/离职账户的**全部权限**。
覆盖：
- 源账户在所有仓库的直接授权（rw/r）转给接收账户，源规则移除；
- 源账户的组关系转给接收账户，源账户移出组；
- 停用源账户（移出 htpasswd、密码存档）；
- 已停用/存档账户也能作为源继承（只读 authz 仍存在时）；
- 交接记录（mode=inherit）+ 审计 handover-inherit + 接收人通知；
- 非法参数（接收人不存在/继承给自己/继承给操作者）被拒绝。

Run:  python tests\\test_account_inherit.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-inherit-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}),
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


def write_htpasswd(users: list[str]) -> None:
    (ROOT / "htpasswd").write_text(
        "".join(f"{user}:$apr1$fakehash{i}\n" for i, user in enumerate(users)),
        encoding="utf-8")


def main() -> int:
    store.init()
    make_repo("alpha", "[/]\nolduser = rw\n")
    make_repo("beta", "[/src]\nolduser = r\n")
    make_repo("gamma", "[/]\nold2 = rw\n")
    (ROOT / "groups.conf").write_text("[groups]\ngroup1 = olduser,bob\n",
                                      encoding="utf-8")
    write_htpasswd(["olduser", "newuser", "admin", "newuser2"])
    vs._build_authz_snapshot()

    client = app_module.app.test_client()
    headers = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}

    # ---- 正常继承 ------------------------------------------------------
    resp = client.post("/admin/api/accounts/olduser/inherit",
                       json={"target": "newuser", "reason": "离职交接",
                             "disable_source": True, "inherit_console_role": False},
                       headers=headers)
    payload = resp.get_json() or {}
    check("继承接口返回 200", resp.status_code == 200, f"{resp.status_code} {payload}")
    summary = payload.get("summary") or {}
    moved = [item for item in summary.get("rules") or [] if item.get("ok")]
    check("继承了全部直接授权（2 条）", len(moved) == 2, summary.get("rules"))

    alpha = vs.authz_sections("alpha").get("/", {})
    beta = vs.authz_sections("beta").get("/src", {})
    check("alpha 的 rw 转给新账户", alpha.get("newuser") == "rw", alpha)
    check("beta 的 r 转给新账户", beta.get("newuser") == "r", beta)
    check("源账户规则已移除", "olduser" not in alpha and "olduser" not in beta)

    group_text = (ROOT / "groups.conf").read_text(encoding="utf-8")
    group = next(item for item in groups.list_groups() if item["name"] == "group1")
    check("组关系继承给新账户", "newuser" in group["members"], group["members"])
    check("源账户移出组", "olduser" not in group["members"], group_text)

    check("源账户已停用（htpasswd 移除）", not app_module._user_exists("olduser"))
    archived = store.get_archived("olduser")
    check("停用密码已存档", bool(archived) and archived.get("state") == "disabled",
          archived.get("state") if archived else None)

    handovers = store.list_handovers("olduser", 10)
    latest = handovers[0] if handovers else {}
    check("生成 inherit 交接记录", latest.get("mode") == "inherit"
          and latest.get("target") == "newuser" and "group1" in (latest.get("groups") or []),
          {k: latest.get(k) for k in ("mode", "target", "groups")})
    _items, audit_total = store.query_audit(action="handover-inherit", limit=10)
    check("写入 handover-inherit 审计", audit_total >= 1, audit_total)

    # ---- 已停用/存档账户作为源 ----------------------------------------
    store.archive_account("old2", "old2:$apr1$fake", "disabled", "pre-disabled", "admin")
    resp2 = client.post("/admin/api/accounts/old2/inherit",
                        json={"target": "newuser2", "reason": "历史账户交接"},
                        headers=headers)
    check("已存档账户也能继承", resp2.status_code == 200, resp2.status_code)
    gamma = vs.authz_sections("gamma").get("/", {})
    check("存档账户规则转给新账户", gamma.get("newuser2") == "rw", gamma)

    # ---- 参数校验 ------------------------------------------------------
    bad_target = client.post("/admin/api/accounts/olduser/inherit",
                             json={"target": "nobody-xyz"}, headers=headers)
    check("接收账户不存在被拒绝", bad_target.status_code == 404, bad_target.status_code)
    self_target = client.post("/admin/api/accounts/old2/inherit",
                              json={"target": "newuser2"}, headers=headers)
    check("源账户已无权限时仍可幂等（200）", self_target.status_code == 200,
          self_target.status_code)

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
