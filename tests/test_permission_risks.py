"""权限风险看板回归（v0.1.1-rc11 / 迭代 #46）。

覆盖：停用/离职账户残留授权与组、失效组成员、只读、权限边界。

Run:  python tests\\test_permission_risks.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-risks-"))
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
    make_repo("alpha", "[/]\nleaver = rw\nactiveuser = r\n")
    (ROOT / "groups.conf").write_text(
        "[groups]\ngroup1 = leaver,activeuser,ghost\n", encoding="utf-8")
    (ROOT / "htpasswd").write_text("admin:$apr1$a\nactiveuser:$apr1$b\n",
                                   encoding="utf-8")
    store.archive_account("leaver", "leaver:$apr1$x", "disabled", actor="admin")
    vs._build_authz_snapshot()

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "activeuser", "X-VSVN-Console": "1"}

    resp = client.get("/admin/api/reports/permission-risks", headers=admin)
    payload = resp.get_json() or {}
    counts = payload.get("counts") or {}
    check("风险接口 200", resp.status_code == 200 and payload.get("ok") is True,
          resp.status_code)
    check("停用账户残留 1 个", counts.get("disabled_accounts") == 1, counts)
    check("残留规则 1 条", counts.get("rules") == 1, counts)
    items = payload.get("disabled_with_perms") or []
    check("残留账户明细", bool(items) and items[0].get("user") == "leaver"
          and items[0].get("rules") == 1, items)
    check("残留账户带组信息", items and "group1" in (items[0].get("groups") or []), items)
    orphans = payload.get("orphan_members") or []
    check("失效组成员 detected", len(orphans) == 1 and orphans[0].get("member") == "ghost",
          orphans)
    check("活跃账户成员不算失效", all(item.get("member") != "activeuser" for item in orphans),
          orphans)
    denied = client.get("/admin/api/reports/permission-risks", headers=viewer)
    check("普通账号 403", denied.status_code == 403, denied.status_code)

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
