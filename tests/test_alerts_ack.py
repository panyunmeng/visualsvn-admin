"""告警“标记已读 / 清除”回归（纯临时目录，Flask test client）。

对应 v0.1.1-rc2 新增：系统健康 → 最近告警的
- 「全部标记已读」/ 行内「标记已读」；
- 「清除已读」/「清除全部」（写审计、不可恢复需确认由前端负责）；
- /api/system 返回 alerts_unread；未读状态持久化在 meta alert_log。

Run:  python tests\\test_alerts_ack.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

tmp = Path(tempfile.mkdtemp(prefix="vsadmin-alert-test-"))
for name in ("data", "repos", "templates"):
    (tmp / name).mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_ADMIN_DATA"] = str(tmp / "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = str(tmp / "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(tmp / "templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(Path(os.environ["VSVSN_ADMIN_DATA"]) / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}),
    encoding="utf-8")

import app as app_module  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def main() -> int:
    store.init()
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "chenjiadong", "X-VSVN-Console": "1"}  # 非管理员

    for index in range(3):
        app_module._append_alert({"level": "danger", "event_id": 4107,
                                  "message": f"登录失败激增 {index}", "delivered": True})

    data = client.get("/admin/api/system", headers=admin).get_json()
    check("system 返回告警与未读数", len(data.get("alerts") or []) == 3 and data.get("alerts_unread") == 3,
          f"{len(data.get('alerts') or [])}/{data.get('alerts_unread')}")
    first_id = str((data.get("alerts") or [])[0].get("id") or "")
    check("每条告警都有稳定 id", bool(first_id), first_id)

    resp = client.post("/admin/api/system/alerts/ack", json={"ids": [first_id]}, headers=admin)
    check("单条标记已读", resp.status_code == 200 and resp.get_json().get("changed") == 1, resp.status_code)
    data = client.get("/admin/api/system", headers=admin).get_json()
    check("单条已读后未读=2", data.get("alerts_unread") == 2, data.get("alerts_unread"))

    resp = client.post("/admin/api/system/alerts/ack", json={"all": True}, headers=admin)
    check("全部标记已读", resp.status_code == 200 and resp.get_json().get("changed") == 2,
          resp.get_json())
    data = client.get("/admin/api/system", headers=admin).get_json()
    check("全部已读后未读=0", data.get("alerts_unread") == 0, data.get("alerts_unread"))

    resp = client.post("/admin/api/system/alerts/clear", json={"mode": "read"}, headers=admin)
    check("清除已读", resp.status_code == 200 and resp.get_json().get("removed") == 3,
          resp.get_json())
    data = client.get("/admin/api/system", headers=admin).get_json()
    check("清除已读后列表为空", not (data.get("alerts") or []), data.get("alerts"))

    app_module._append_alert({"level": "warn", "event_id": 4100, "message": "容量告警", "delivered": False})
    app_module._append_alert({"level": "warn", "event_id": 4100, "message": "容量告警2", "delivered": False})
    resp = client.post("/admin/api/system/alerts/clear", json={"mode": "all"}, headers=admin)
    check("清除全部", resp.status_code == 200 and resp.get_json().get("removed") == 2,
          resp.get_json())
    data = client.get("/admin/api/system", headers=admin).get_json()
    check("清除全部后为空", not (data.get("alerts") or []))

    resp = client.post("/admin/api/system/alerts/clear", json={"mode": "bogus"}, headers=admin)
    check("非法清除模式返回 400", resp.status_code == 400, resp.status_code)

    resp = client.post("/admin/api/system/alerts/ack", json={"all": True}, headers=viewer)
    check("普通账号不能操作告警", resp.status_code == 403, resp.status_code)

    items, total = store.query_audit(limit=20, action="alert-ack")
    check("标记已读写审计", total >= 1, total)
    items, total = store.query_audit(limit=20, action="alert-clear")
    check("清除告警写审计", total >= 2, total)

    failed = [(name, detail) for name, ok, detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + detail + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
