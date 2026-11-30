"""到期提醒设置回归（v0.1.1-rc12 / 迭代 #54）。

覆盖：窗口/开关读取保存、个人中心 expiring 窗口生效、T-7/T-1 开关控制提醒、
参数校验、审计、权限边界。

Run:  python tests\\test_reminder_settings.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-remind-"))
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


def add_request(rid: str, days_left: float) -> None:
    expires = time.strftime("%Y-%m-%dT%H:%M:%S+08:00",
                            time.localtime(time.time() + days_left * 86400))
    with store.connect() as conn:
        conn.execute(
            "INSERT INTO access_request(id, requester, repo, path, access, state, created_at, "
            "expires_at, decided_by) VALUES (?,?,?,?,?,?,?,?,?)",
            (rid, "bob", "alpha", "/", "r", "approved", store.now(), expires, "admin"))
        conn.commit()


def main() -> int:
    store.init()
    make_repo("alpha")
    (ROOT / "htpasswd").write_text("admin:$apr1$a\nbob:$apr1$b\nviewer1:$apr1$v\n",
                                   encoding="utf-8")
    add_request("r5", 5)
    add_request("r20", 20)
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    defaults = client.get("/admin/api/settings/reminders", headers=admin).get_json() or {}
    check("默认设置", (defaults.get("settings") or {}).get("window") == 30
          and (defaults.get("settings") or {}).get("t7") is True, defaults)

    saved = client.put("/admin/api/settings/reminders",
                       json={"window": 7, "t7": False, "t1": True}, headers=admin)
    check("保存设置", saved.status_code == 200 and
          (saved.get_json() or {}).get("settings", {}).get("window") == 7, saved.get_json())
    bad = client.put("/admin/api/settings/reminders", json={"window": 0}, headers=admin)
    check("窗口范围校验 400", bad.status_code == 400, bad.status_code)

    profile = client.get("/admin/api/me/profile", headers={"X-Remote-User": "bob",
                                                           "X-VSVN-Console": "1"}).get_json() or {}
    expiring = profile.get("expiring") or []
    check("个人中心窗口 7 天只显示 5 天内的", [row["id"] for row in expiring] == ["r5"], expiring)

    reminded = app_module._remind_expiring_permissions()
    check("T-7 关闭时不提醒", reminded == 0, reminded)
    client.put("/admin/api/settings/reminders", json={"t7": True}, headers=admin)
    with store.connect() as conn:
        conn.execute("UPDATE access_request SET remind7_at = '' WHERE id = 'r5'")
        conn.commit()
    reminded2 = app_module._remind_expiring_permissions()
    check("T-7 开启后提醒", reminded2 >= 1, reminded2)
    notices = store.list_notices("bob", "all", 20)
    check("提醒通知包含到期信息",
          any("即将到期" in (n.get("title") or "") for n in notices),
          [n.get("title") for n in notices[:3]])
    _items, audit_total = store.query_audit(action="reminder-settings", limit=10)
    check("设置变更写审计", audit_total >= 1, audit_total)
    denied = client.put("/admin/api/settings/reminders", json={"window": 10}, headers=viewer)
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
