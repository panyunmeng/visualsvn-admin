"""只读 API Token 回归（v0.1.1-rc12 / 迭代 #52）。

覆盖：创建（只显示一次）、列表脱敏、X-Api-Token/Bearer 鉴权、只读限制、
撤销后立即失效、审计、权限边界。

Run:  python tests\\test_api_tokens.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-token-"))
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
    make_repo("alpha")
    (ROOT / "htpasswd").write_text("admin:$apr1$a\nviewer1:$apr1$v\n", encoding="utf-8")
    client = app_module.app.test_client()
    superadmin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    created = client.post("/admin/api/tokens", json={"name": "报表脚本"}, headers=superadmin)
    payload = created.get_json() or {}
    token = payload.get("token") or ""
    token_id = payload.get("id") or ""
    check("创建 token 返回完整值", created.status_code == 200 and token.startswith("vsa_"),
          payload)
    listing = client.get("/admin/api/tokens", headers=superadmin).get_json() or {}
    items = listing.get("items") or []
    check("列表包含 token 且脱敏", any(item.get("id") == token_id
          and item.get("prefix") == token[:12]
          and "token" not in item for item in items), items)
    check("列表不含完整 token", token not in json.dumps(listing), "")

    api_headers = {"X-Api-Token": token}
    read = client.get("/admin/api/repos?size=1", headers=api_headers)
    check("token 可只读访问", read.status_code == 200, read.status_code)
    me = client.get("/admin/api/me", headers=api_headers).get_json() or {}
    check("token 身份为创建者", me.get("user") == "admin", me.get("user"))
    bearer = client.get("/admin/api/me", headers={"Authorization": "Bearer " + token})
    check("Bearer 方式可用", bearer.status_code == 200, bearer.status_code)
    write = client.post("/admin/api/users", json={"username": "hacker", "password": "123456"},
                        headers=api_headers)
    check("token 不能写（403）", write.status_code == 403, write.status_code)
    delete = client.delete("/admin/api/tokens/" + token_id, headers=api_headers)
    check("token 不能自行管理 token", delete.status_code == 403, delete.status_code)

    revoke = client.delete("/admin/api/tokens/" + token_id, headers=superadmin)
    check("超管可撤销 token", revoke.status_code == 200, revoke.status_code)
    after = client.get("/admin/api/me", headers=api_headers)
    check("撤销后立即失效（401）", after.status_code == 401, after.status_code)
    _items, audit_total = store.query_audit(action="api-token", limit=10)
    check("创建/撤销写审计", audit_total >= 2, audit_total)
    denied = client.post("/admin/api/tokens", json={"name": "x"}, headers=viewer)
    check("普通账号不能创建 token", denied.status_code == 403, denied.status_code)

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
