"""批量离场 CSV 回归（v0.1.1-rc11 / 迭代 #47）。

覆盖：预览不写数据、批量执行转移授权/组并停用源账户、逐条错误、审计、权限。

Run:  python tests\\test_batch_offboard.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-batchoff-"))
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
    make_repo("alpha", "[/]\nold1 = rw\n")
    make_repo("beta", "[/]\nold2 = r\n")
    (ROOT / "groups.conf").write_text("[groups]\ng1 = old1\n", encoding="utf-8")
    (ROOT / "htpasswd").write_text(
        "admin:$apr1$a\nold1:$apr1$o1\nold2:$apr1$o2\nnew1:$apr1$n1\nnew2:$apr1$n2\n",
        encoding="utf-8")
    vs._build_authz_snapshot()
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "new1", "X-VSVN-Console": "1"}

    rows = [{"source": "old1", "target": "new1"}, {"source": "old2", "target": "new2"},
            {"source": "old1", "target": "old1"}, {"source": "nobody", "target": "new1"}]
    preview = client.post("/admin/api/accounts/batch-offboard",
                          json={"rows": rows, "dry_run": True}, headers=admin)
    payload = preview.get_json() or {}
    results = payload.get("results") or []
    check("预览接口 200", preview.status_code == 200 and payload.get("dry_run") is True,
          preview.status_code)
    check("预览逐条结果", len(results) == 4, len(results))
    check("预览有效行可执行", results[0].get("ok") is True and results[0].get("rules") == 1,
          results[0])
    check("预览同账户报错", "不能相同" in str(results[2].get("error")), results[2])
    check("预览不写 authz", vs.authz_sections("alpha").get("/", {}).get("old1") == "rw",
          vs.authz_sections("alpha"))
    check("预览不停用账户", "old1" in vs.list_users(), vs.list_users())

    execute = client.post("/admin/api/accounts/batch-offboard",
                          json={"rows": rows[:2]}, headers=admin)
    executed = execute.get_json() or {}
    check("执行接口 200", execute.status_code == 200 and executed.get("executed") == 2,
          executed)
    alpha = vs.authz_sections("alpha").get("/", {})
    beta = vs.authz_sections("beta").get("/", {})
    check("权限转移给新账户", alpha.get("new1") == "rw" and beta.get("new2") == "r",
          (alpha, beta))
    check("源账户已停用", "old1" not in vs.list_users() and "old2" not in vs.list_users(),
          vs.list_users())
    check("组关系转移", "new1" in (next(g for g in __import__("groups").list_groups()
          if g["name"] == "g1")["members"]), __import__("groups").list_groups())
    handovers = store.list_handovers("old1", 10) + store.list_handovers("old2", 10)
    check("生成两条交接记录", len(handovers) >= 2, len(handovers))
    _items, audit_total = store.query_audit(action="batch-offboard", limit=10)
    check("批量离场写审计", audit_total >= 1, audit_total)
    denied = client.post("/admin/api/accounts/batch-offboard",
                         json={"rows": rows[:1], "dry_run": True}, headers=viewer)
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
