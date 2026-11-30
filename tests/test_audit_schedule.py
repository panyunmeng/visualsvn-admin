"""审计报表定时导出回归（v0.1.1-rc12 / 迭代 #51）。

覆盖：定时设置读取/保存、参数校验、立即生成 CSV 文件、超管通知、审计、权限。

Run:  python tests\\test_audit_schedule.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-asched-"))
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
    (ROOT / "htpasswd").write_text("admin:$apr1$a\nviewer1:$apr1$v\n", encoding="utf-8")
    store.audit("admin", "user", "test", "seed")
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    got = client.get("/admin/api/reports/audit-schedule", headers=admin)
    data = got.get_json() or {}
    check("读取默认设置", got.status_code == 200 and
          (data.get("settings") or {}).get("enabled") is False, data.get("settings"))

    saved = client.put("/admin/api/reports/audit-schedule",
                       json={"enabled": True, "hour": 0, "days": 7}, headers=admin)
    settings = (saved.get_json() or {}).get("settings") or {}
    check("保存设置", saved.status_code == 200 and settings.get("enabled") is True
          and settings.get("hour") == 0 and settings.get("days") == 7, settings)
    bad_hour = client.put("/admin/api/reports/audit-schedule", json={"hour": 24}, headers=admin)
    check("非法小时 400", bad_hour.status_code == 400, bad_hour.status_code)
    bad_days = client.put("/admin/api/reports/audit-schedule", json={"days": 0}, headers=admin)
    check("非法天数 400", bad_days.status_code == 400, bad_days.status_code)

    run = client.post("/admin/api/reports/audit-schedule/run-now", json={}, headers=admin)
    result = run.get_json() or {}
    report_path = Path(result.get("path") or "")
    check("立即生成成功", run.status_code == 200 and report_path.is_file(),
          f"{run.status_code} {result.get('file')}")
    if report_path.is_file():
        text = report_path.read_text(encoding="utf-8-sig")
        check("CSV 含表头与记录", "操作者" in text and "seed" in text, text[:120])
    notices = store.list_notices("admin", "all", 20)
    check("超管收到生成通知",
          any("审计报表已生成" in (n.get("title") or "") for n in notices),
          [n.get("title") for n in notices[:3]])
    _items, audit_total = store.query_audit(action="report-schedule-run", limit=10)
    check("生成写审计", audit_total >= 1, audit_total)
    latest = client.get("/admin/api/reports/audit-schedule", headers=admin).get_json() or {}
    check("返回最新文件名", bool(latest.get("latest_file")), latest.get("latest_file"))
    denied = client.get("/admin/api/reports/audit-schedule", headers=viewer)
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
