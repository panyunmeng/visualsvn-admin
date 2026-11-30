"""加组影响面预览回归（v0.1.1-rc8 / 迭代 #18）。

覆盖：加入组后新增/升级仓库路径权限、已是成员无变化、非法分组/账户、
普通账号不可用、只读不写审计。

Run:  python tests\\test_group_impact.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-impact-"))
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


def make_repo(name: str, authz: str) -> None:
    folder = ROOT / name / "conf"
    folder.mkdir(parents=True, exist_ok=True)
    (ROOT / name / "format").write_text("5\n", encoding="ascii")
    (folder / "VisualSVN-SvnAuthz.ini").write_text(authz, encoding="utf-8")


def main() -> int:
    store.init()
    make_repo("alpha", "[/]\n@group1 = rw\n")
    make_repo("beta", "[/]\n@group1 = r\n[/src]\n@group1 = rw\n")
    make_repo("gamma", "[/]\nalice = rw\n")
    (ROOT / "groups.conf").write_text("[groups]\ngroup1 = bob\n", encoding="utf-8")
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nalice:$apr1$y\nbob:$apr1$z\n",
                                   encoding="utf-8")
    vs._build_authz_snapshot()

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "bob", "X-VSVN-Console": "1"}

    before_audit = store.query_audit(limit=1)[1]
    resp = client.get("/admin/api/groups/group1/impact?account=alice", headers=admin)
    payload = resp.get_json() or {}
    impact = payload.get("impact") or {}
    items = impact.get("items") or []
    check("影响面接口 200", resp.status_code == 200, resp.status_code)
    check("alice 加入后新增 alpha rw",
          any(i["repo"] == "alpha" and i["path"] == "/" and i["after"] == "rw"
              and i["before"] == "none" for i in items), items)
    check("beta /src 权限升级为 rw",
          any(i["repo"] == "beta" and i["path"] == "/src" and i["after"] == "rw"
              for i in items), items)
    check("新仓库列表包含 alpha/beta",
          set(impact.get("new_repos") or []) >= {"alpha", "beta"}, impact.get("new_repos"))
    check("gamma 直接授权不受组影响",
          not any(i["repo"] == "gamma" for i in items), items)

    resp2 = client.get("/admin/api/groups/group1/impact?account=bob", headers=admin)
    impact2 = (resp2.get_json() or {}).get("impact") or {}
    check("已是成员则无新增", impact2.get("already_member") is True and not impact2.get("items"),
          impact2)

    after_audit = store.query_audit(limit=1)[1]
    check("管理端预览不写审计", after_audit == before_audit, f"{before_audit}->{after_audit}")

    missing_group = client.get("/admin/api/groups/nope/impact?account=alice", headers=admin)
    check("分组不存在 404", missing_group.status_code == 404, missing_group.status_code)
    missing_acc = client.get("/admin/api/groups/group1/impact", headers=admin)
    check("缺少账户 400", missing_acc.status_code == 400, missing_acc.status_code)
    denied = client.get("/admin/api/groups/group1/impact?account=alice", headers=viewer)
    check("普通账号不可用（403）", denied.status_code == 403, denied.status_code)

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
