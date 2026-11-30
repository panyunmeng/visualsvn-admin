"""账户交接向导预览回归（v0.1.1-rc11 / 迭代 #45）。

覆盖：继承清单预览（直接授权/组/控制台角色/警告）、只读不改权限、
非法参数与权限边界。

Run:  python tests\\test_handover_preview.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-hwiz-"))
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
    make_repo("alpha", "[/]\nolduser = rw\n")
    make_repo("beta", "[/]\nolduser = r\n")
    (ROOT / "groups.conf").write_text("[groups]\noldgroup = olduser\nqa = olduser,newuser\n",
                                      encoding="utf-8")
    (ROOT / "htpasswd").write_text(
        "admin:$apr1$a\nolduser:$apr1$o\nnewuser:$apr1$n\nviewer1:$apr1$v\n",
        encoding="utf-8")
    vs._build_authz_snapshot()
    client = app_module.app.test_client()

    def as_user(name):
        return {"X-Remote-User": name, "X-VSVN-Console": "1"}

    before = vs.authz_sections("alpha")
    resp = client.get("/admin/api/accounts/olduser/inherit/preview?target=newuser",
                      headers=as_user("admin"))
    payload = resp.get_json() or {}
    check("预览接口 200", resp.status_code == 200 and payload.get("ok") is True,
          resp.status_code)
    rules = payload.get("rules") or []
    check("预览直接授权 2 条", len(rules) == 2, rules)
    repos = {rule.get("repo") for rule in rules}
    check("预览仓库去重计数", (payload.get("counts") or {}).get("repos") == 2
          and repos == {"alpha", "beta"}, payload.get("counts"))
    check("预览组关系", sorted(payload.get("groups") or []) == ["oldgroup", "qa"],
          payload.get("groups"))
    check("预览控制台角色", payload.get("console_role") in ("", "viewer"), payload.get("console_role"))
    check("重叠组给出警告",
          any("newuser" in w or "接收账户已在组" in w for w in payload.get("warnings") or []),
          payload.get("warnings"))
    check("预览只读不改 authz", vs.authz_sections("alpha") == before, vs.authz_sections("alpha"))

    missing = client.get("/admin/api/accounts/olduser/inherit/preview?target=nobody",
                         headers=as_user("admin"))
    check("接收账户不存在 404", missing.status_code == 404, missing.status_code)
    no_target = client.get("/admin/api/accounts/olduser/inherit/preview",
                           headers=as_user("admin"))
    check("缺少目标 400", no_target.status_code == 400, no_target.status_code)
    self_target = client.get("/admin/api/accounts/olduser/inherit/preview?target=olduser",
                             headers=as_user("admin"))
    check("不能交接给自己 400", self_target.status_code == 400, self_target.status_code)
    denied = client.get("/admin/api/accounts/olduser/inherit/preview?target=newuser",
                        headers=as_user("viewer1"))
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
