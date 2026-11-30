"""审批时效「限时」可配置（rc75）。

背景：`SLA_PENDING_HOURS = 24` 写死在 app.py，页面文案却把 24 当成产品事实；
不同团队/权限级别的处理时限不同，管理员没法调。本测试锁定：

1) 默认 24 小时，store 读写与 1～720 边界；
2) `_sla_report` 的超时判定与 `summary.sla_pending_hours` 跟随配置；
3) PUT `/admin/api/requests/sla/settings` 权限（viewer 403）、非法值 400、合法值生效并写审计；
4) 页面有「限时」选择框并调用该接口。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-sla-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
for sub in ("_data", "_templates", "_backup_db"):
    (ROOT / sub).mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": ["viewer1"]}),
    encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, object]] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    CHECKS.append((name, bool(ok), detail))


def backdate(request_id: str, hours: int) -> None:
    stamp = (datetime.now(timezone.utc).astimezone() -
             timedelta(hours=hours)).isoformat(timespec="seconds")
    with store.connect() as conn:
        conn.execute("UPDATE access_request SET created_at = ? WHERE id = ?",
                     (stamp, request_id))
        conn.commit()


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nviewer1:$apr1$y\n", encoding="utf-8")
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    check("默认限时 24 小时", store.get_sla_pending_hours() == 24,
          store.get_sla_pending_hours())
    store.set_sla_pending_hours(0)
    check("限时下限被夹到 1 小时", store.get_sla_pending_hours() == 1,
          store.get_sla_pending_hours())
    store.set_sla_pending_hours(5000)
    check("限时上限被夹到 720 小时", store.get_sla_pending_hours() == 720,
          store.get_sla_pending_hours())
    store.set_meta("sla_pending_hours", "abc")
    check("非法配置回落默认 24", store.get_sla_pending_hours() == 24,
          store.get_sla_pending_hours())
    store.set_meta("sla_pending_hours", "")

    store.create_access_request({"id": "req-old", "requester": "viewer1", "repo": "alpha",
                                 "path": "/", "access": "rw", "reason": "等 30 小时"})
    backdate("req-old", 30)

    first = (client.get("/admin/api/requests/sla", headers=admin).get_json() or {}).get("report") or {}
    summary = first.get("summary") or {}
    check("默认口径：30 小时申请算超时",
          int(summary.get("sla_pending_hours") or 0) == 24
          and int(summary.get("overdue") or 0) >= 1, summary)
    check("超时清单含该申请",
          any(row.get("id") == "req-old" for row in first.get("overdue") or []),
          first.get("overdue"))

    denied = client.put("/admin/api/requests/sla/settings", headers=viewer,
                        json={"pending_hours": 48})
    check("普通账户不能改限时", denied.status_code == 403, denied.status_code)

    for bad in (0, -1, 721, "abc", None):
        resp = client.put("/admin/api/requests/sla/settings", headers=admin,
                          json={"pending_hours": bad})
        if resp.status_code != 400:
            check(f"非法限时被拒绝：{bad!r}", False, resp.status_code)
            break
    else:
        check("非法限时（0/-1/721/abc/None）均 400", True)

    saved = client.put("/admin/api/requests/sla/settings", headers=admin,
                       json={"pending_hours": 48})
    check("管理员可改为 48 小时",
          saved.status_code == 200 and (saved.get_json() or {}).get("pending_hours") == 48,
          saved.get_json())
    second = (client.get("/admin/api/requests/sla", headers=admin).get_json() or {}).get("report") or {}
    summary2 = second.get("summary") or {}
    check("改口径后 30 小时不再超时",
          int(summary2.get("sla_pending_hours") or 0) == 48
          and not any(row.get("id") == "req-old" for row in second.get("overdue") or []),
          summary2)
    with store.connect() as conn:
        audits = [dict(row) for row in conn.execute(
            "SELECT action, detail FROM audit WHERE action = 'sla-settings'").fetchall()]
    check("改限时写审计", bool(audits) and "pending_hours=48" in (audits[-1].get("detail") or ""),
          audits[-1] if audits else None)

    export = client.get("/admin/api/requests/sla/export", headers=admin)
    csv_text = export.data.decode("utf-8-sig", "replace")
    check("导出 CSV 带当前限时",
          export.status_code == 200 and "限时（小时）" in csv_text and "48" in csv_text,
          csv_text[:120])

    # rc81：审批页列表/统计/催办曾各自写死 24 小时，与「权限审批时效」配置不一致。
    store.set_meta("sla_pending_hours", "")

    def pending_item() -> dict:
        listed = (client.get("/admin/api/requests?scope=review&state=pending",
                             headers=admin).get_json() or {}).get("items") or []
        return next((item for item in listed if item.get("id") == "req-old"), {})

    check("默认 24 小时：待审批行判定超时", pending_item().get("overdue") is True,
          pending_item().get("overdue"))
    stats24 = client.get("/admin/api/requests/stats", headers=admin).get_json() or {}
    check("统计页限时与默认一致",
          int(stats24.get("sla_pending_hours") or 0) == 24
          and int(stats24.get("overdue") or 0) >= 1, stats24)

    store.set_sla_pending_hours(48)
    check("限时改 48 小时后同一行不再超时", pending_item().get("overdue") is False,
          pending_item().get("overdue"))
    stats48 = client.get("/admin/api/requests/stats", headers=admin).get_json() or {}
    check("统计口径跟随 48 小时",
          int(stats48.get("sla_pending_hours") or 0) == 48
          and int(stats48.get("overdue") or 0) == 0, stats48)
    filtered48 = (client.get("/admin/api/requests?scope=review&state=pending&overdue=1",
                             headers=admin).get_json() or {}).get("items") or []
    check("overdue=1 过滤跟随 48 小时（30 小时不算超时）",
          not any(item.get("id") == "req-old" for item in filtered48), filtered48)

    store.set_sla_pending_hours(24)
    filtered24 = (client.get("/admin/api/requests?scope=review&state=pending&overdue=1",
                             headers=admin).get_json() or {}).get("items") or []
    check("overdue=1 过滤跟随 24 小时（30 小时算超时）",
          any(item.get("id") == "req-old" for item in filtered24), filtered24)

    reminded = app_module.remind_overdue_requests()
    reminded_row = store.get_access_request("req-old") or {}
    check("催办按 24 小时限时发出一次",
          reminded == 1 and bool(reminded_row.get("reminded_at")),
          (reminded, reminded_row.get("reminded_at")))
    _rows, _total = store.query_audit(action="request-overdue", limit=10)
    detail_text = " ".join(str(row.get("detail") or "") for row in _rows)
    check("催办审计写明实际限时", "waited>24h" in detail_text, detail_text[:120])
    check("已催办不重复", app_module.remind_overdue_requests() == 0)

    store.create_access_request({"id": "req-30", "requester": "viewer1", "repo": "alpha",
                                 "path": "/", "access": "r", "reason": "30 小时"})
    backdate("req-30", 30)
    store.set_sla_pending_hours(48)
    check("限时 48 小时时 30 小时的申请不催办", app_module.remind_overdue_requests() == 0)
    store.set_meta("sla_pending_hours", "")

    # rc82：决策目标 48 小时原先是只出现在响应里的常量，没有任何度量；
    # 报表只给平均/P90，读者无法回答"多少申请在 48 小时内处理完"。
    def stamp(hours_ago: float) -> str:
        return (datetime.now(timezone.utc) -
                timedelta(hours=hours_ago)).isoformat(timespec="seconds")

    store.create_access_request({"id": "req-fast", "requester": "viewer1", "repo": "alpha",
                                 "path": "/", "access": "r", "reason": "10 小时处理"})
    store.update_access_request("req-fast", state="approved", decided_by="admin",
                                created_at=stamp(30), decided_at=stamp(20))
    store.create_access_request({"id": "req-slow", "requester": "viewer1", "repo": "alpha",
                                 "path": "/", "access": "r", "reason": "50 小时处理"})
    store.update_access_request("req-slow", state="approved", decided_by="admin",
                                created_at=stamp(60), decided_at=stamp(10))
    report = (client.get("/admin/api/requests/sla", headers=admin).get_json() or {}).get("report") or {}
    sla_summary = report.get("summary") or {}
    check("决策目标 48 小时随报表给出",
          int(sla_summary.get("sla_decision_hours") or 0) == 48, sla_summary)
    check("按时决策数与占比按 48 小时算",
          int(sla_summary.get("within_decision_30") or 0) == 1
          and abs(float(sla_summary.get("decision_sla_pct") or 0) - 50.0) < 0.01, sla_summary)
    admin_row = next((row for row in report.get("workload") or []
                      if row.get("admin") == "admin"), {})
    check("工作量表带每位管理员的按时决策率",
          abs(float(admin_row.get("on_time_pct") or 0) - 50.0) < 0.01, admin_row)
    sla_csv = client.get("/admin/api/requests/sla/export", headers=admin).data.decode("utf-8-sig", "replace")
    check("CSV 带决策目标与按时决策率",
          "决策目标（小时）" in sla_csv and "按时决策率(%)" in sla_csv, sla_csv[:160])

    js = (Path(__file__).resolve().parent.parent /
          "webui" / "admin" / "static" / "app.js").read_text(encoding="utf-8")
    check("页面有限时选择框", 'id="sla-hours"' in js and "限时 " in js)
    check("页面调用限时设置接口", "/requests/sla/settings" in js)
    check("统计卡片按配置的限时显示", "stats.sla_pending_hours" in js)
    check("页头说明不再写死 24 小时",
          "「超时」指待审批超过审批时效" in js and "「超时」指待审批超过 24 小时" not in js)
    check("页面显示按时决策率（48 小时目标）",
          "decision_sla_pct" in js and "sla_decision_hours" in js)
    check("工作量表有「按时决策」列", "按时决策" in js and "on_time_pct" in js)

    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name +
              (("  [" + str(detail) + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    sys.exit(code)
