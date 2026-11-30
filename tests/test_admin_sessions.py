"""管理员踢出账户会话回归（v0.1.1-rc9 / 迭代 #24）。

覆盖：超管踢出目标账户全部会话（epoch 递增）、写审计、账号不存在 404、
普通账号 403、重复踢出生效。

Run:  python tests\\test_admin_sessions.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-sessions-"))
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


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nbob:$apr1$y\nviewer1:$apr1$z\n",
                                   encoding="utf-8")
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    first = client.post("/admin/api/accounts/bob/sessions/revoke", json={}, headers=admin)
    payload = first.get_json() or {}
    check("踢出会话 200", first.status_code == 200, first.status_code)
    epoch1 = int(payload.get("epoch") or 0)
    check("返回认证代次", epoch1 >= 1, payload)

    second = client.post("/admin/api/accounts/bob/sessions/revoke", json={}, headers=admin)
    epoch2 = int((second.get_json() or {}).get("epoch") or 0)
    check("重复踢出 epoch 递增", epoch2 > epoch1, f"{epoch1}->{epoch2}")

    _items, audit_count = store.query_audit(action="session-revoke", limit=20)
    check("踢出写审计", audit_count >= 2, audit_count)

    missing = client.post("/admin/api/accounts/nobody/sessions/revoke", json={}, headers=admin)
    check("账号不存在 404", missing.status_code == 404, missing.status_code)
    denied = client.post("/admin/api/accounts/bob/sessions/revoke", json={}, headers=viewer)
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
