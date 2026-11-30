"""访问权模拟器回归（v0.1.1-rc8 / 迭代 #7）。

覆盖只读权限模拟：直接授权、组授权、路径继承、无规则、失效组引用、
停用/存档账户、API 权限边界、不写审计。

Run:  python tests\\test_access_simulator.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-sim-"))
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
    make_repo("alpha", "[/]\nalice = rw\n@group1 = r\n")
    make_repo("beta", "[/src]\nalice = r\n")
    make_repo("gamma", "[/]\nalice = rw\n[/readonly]\nalice = r\n")
    make_repo("delta", "[/]\n@missing_group = r\n")
    (ROOT / "groups.conf").write_text("[groups]\ngroup1 = bob\n", encoding="utf-8")
    write_htpasswd(["alice", "bob", "admin", "olduser"])
    vs._build_authz_snapshot()

    # ---- 直接授权 ------------------------------------------------------
    r = app_module._simulate_access("alice", "alpha", "/", "read")
    check("直接授权 rw 可读", r["allowed"] is True and r["access"] == "rw", r)
    check("直接授权来源=user", r["source"] == "user" and r["from"] == "/", r)
    r = app_module._simulate_access("alice", "alpha", "/", "write")
    check("直接授权 rw 可写", r["allowed"] is True, r)
    r = app_module._simulate_access("alice", "beta", "/src", "write")
    check("只读 r 不能写", r["allowed"] is False and r["access"] == "r", r)

    # ---- 组授权 --------------------------------------------------------
    r = app_module._simulate_access("bob", "alpha", "/", "read")
    check("组授权生效", r["allowed"] is True and r["source"] == "group", r)

    # ---- 路径继承 ------------------------------------------------------
    r = app_module._simulate_access("alice", "gamma", "/readonly/x.txt", "read")
    check("命中更深的 /readonly 规则", r["allowed"] is True and r["from"] == "/readonly", r)
    r = app_module._simulate_access("alice", "gamma", "/other/x.txt", "read")
    check("未命中子路径时继承根规则", r["allowed"] is True and r["from"] == "/", r)

    # ---- 无规则 / 无效组 ------------------------------------------------
    r = app_module._simulate_access("nobody", "alpha", "/", "read")
    check("无规则则拒绝", r["allowed"] is False and r["access"] == "none", r)
    r = app_module._simulate_access("alice", "delta", "/", "read")
    check("仓库引用失效组时判定为无权限", r["broken"] is True and r["allowed"] is False, r)

    # ---- 停用/存档账户标识 ----------------------------------------------
    vs.remove_user("olduser", before_remove=lambda line: store.archive_account(
        "olduser", line, "disabled", "test", "admin"))
    r = app_module._simulate_access("olduser", "alpha", "/", "read")
    check("停用账户被标记（且不在 htpasswd）",
          r["account_exists"] is False and r["account_archived"] is True, r)

    # ---- API 边界 ------------------------------------------------------
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "bob", "X-VSVN-Console": "1"}
    before = store.query_audit(limit=1)[1]
    resp = client.post("/admin/api/permissions/simulate",
                       json={"account": "alice", "repo": "alpha", "path": "/", "op": "read"},
                       headers=admin)
    payload = resp.get_json() or {}
    check("API 模拟返回 200", resp.status_code == 200 and payload.get("ok") is True, resp.status_code)
    check("API 结果与 helper 一致",
          (payload.get("result") or {}).get("access") == "rw", payload.get("result"))
    after = store.query_audit(limit=1)[1]
    check("模拟不写审计", before == after, f"{before}->{after}")
    bad = client.post("/admin/api/permissions/simulate",
                      json={"account": "alice", "repo": "nope"}, headers=admin)
    check("不存在的仓库返回 404", bad.status_code == 404, bad.status_code)
    denied = client.post("/admin/api/permissions/simulate",
                         json={"account": "alice", "repo": "alpha"}, headers=viewer)
    check("普通账号调用被拒绝（403）", denied.status_code == 403, denied.status_code)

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
