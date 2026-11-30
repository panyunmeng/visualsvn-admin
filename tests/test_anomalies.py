"""审计异常检测回归（v0.1.1-rc9 / 迭代 #26）。

覆盖：15 分钟失败认证突增阈值、非工作时间权限变更、告警循环接入、
阈值以下不误报、权限边界。

Run:  python tests\\test_anomalies.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-anomaly-"))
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


def add_failures(count: int, method: str = "GET", username: str = "attacker") -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    now = time.time()
    with store.connect() as conn:
        conn.executemany(
            "INSERT INTO svn_access(ts, ts_epoch, username, ip, action, method, repo, path, uri, "
            "status, bytes) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [(ts, now, username, "10.0.0.9", "-", method, "alpha", "/", "/alpha/", 401, 0)
             for _ in range(count)])
        conn.commit()


def add_after_hours_audit(count: int) -> None:
    now = datetime.now()
    base = now.replace(hour=2, minute=5, second=0, microsecond=0)
    with store.connect() as conn:
        for index in range(count):
            ts = (base - timedelta(minutes=index)).isoformat(timespec="seconds")
            conn.execute("INSERT INTO audit(ts, actor, action, target, result) VALUES (?,?,?,?,?)",
                         (ts, "admin", "authz", f"alpha{index}", "ok"))
        conn.commit()


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nviewer1:$apr1$y\n", encoding="utf-8")
    add_failures(31)
    add_after_hours_audit(3)

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    resp = client.get("/admin/api/reports/anomalies", headers=admin)
    payload = resp.get_json() or {}
    check("异常接口 200", resp.status_code == 200 and bool(payload), resp.status_code)
    check("15 分钟失败认证 31 次", payload.get("fail_15m") == 31, payload.get("fail_15m"))
    check("原始 401 与口径一致（无 OPTIONS 时两者相等）",
          payload.get("fail_raw_15m") == 31
          and payload.get("fail_excluded_options_15m") == 0,
          (payload.get("fail_raw_15m"), payload.get("fail_excluded_options_15m")))
    after = payload.get("after_hours") or {}
    check("非工作时间变更 3 次", after.get("count") == 3, after)
    messages = [w.get("message") for w in payload.get("warnings") or []]
    check("输出两条告警", len(messages) == 2, messages)
    check("爆破告警文本（与通知中心同一句）",
          any("爆破" in m and "attacker" in m for m in messages), messages)
    check("非工作时间告警文本", any("非工作时间" in m for m in messages), messages)

    warnings = app_module._alert_warnings({})
    check("告警循环包含异常检测",
          any("爆破" in w.get("message", "") for w in warnings)
          and any("非工作时间" in w.get("message", "") for w in warnings),
          [w.get("message") for w in warnings])

    # rc84：卷容量的"剩余空间"告警曾写死 20GB。VM1 的 D: 总共 20GB，未满也永远
    # "剩余不足 20GB"，告警变成常驻噪音；改成占用率 + 1GB 绝对下限。
    gib = 1024 ** 3
    small_disk = [{"drive": "D:", "label": "仓库盘", "total": 20 * gib,
                   "free": 16.5 * gib, "percent": 17.5, "free_text": "16.5 GB"}]
    check("20GB 的小卷未满时不报剩余空间告警",
          app_module._disk_warnings(small_disk) == [], app_module._disk_warnings(small_disk))
    full_disk = [{"drive": "D:", "label": "仓库盘", "total": 2048 * gib,
                  "free": 100 * gib, "percent": 95, "free_text": "100.0 GB"}]
    full_msgs = app_module._disk_warnings(full_disk)
    check("占用 95% 判 danger", [w["level"] for w in full_msgs] == ["danger"], full_msgs)
    floor_disk = [{"drive": "C:", "label": "系统盘", "total": 4 * gib,
                   "free": 0.9 * gib, "percent": 77.5, "free_text": "0.9 GB"}]
    floor_msgs = app_module._disk_warnings(floor_disk)
    check("余量不足 1GB 即使占用不高也判 danger（覆盖警告级别）",
          [w["level"] for w in floor_msgs] == ["danger"]
          and any("不足 1GB" in w["message"] for w in floor_msgs), floor_msgs)
    warn_disk = [{"drive": "D:", "label": "仓库盘", "total": 2048 * gib,
                  "free": 300 * gib, "percent": 80, "free_text": "300.0 GB"}]
    warn_msgs = app_module._disk_warnings(warn_disk)
    check("占用 80% 判 warn", [w["level"] for w in warn_msgs] == ["warn"], warn_msgs)
    combined = app_module._disk_warnings(small_disk + full_disk + floor_disk + warn_disk)
    check("四块盘只产出三条结论（小卷不报）", len(combined) == 3,
          [w["message"] for w in combined])

    denied = client.get("/admin/api/reports/anomalies", headers=viewer)
    check("普通账号 403", denied.status_code == 403, denied.status_code)

    # SVN 客户端每次访问先发不带凭据的 OPTIONS 探测（401 挑战），不是密码错：
    # 400 条也不能报"暴力破解"——这正是生产 22 条误报的来源。
    with store.connect() as conn:
        conn.execute("DELETE FROM svn_access")
        conn.commit()
    add_failures(400, method="OPTIONS", username="")
    payload_opt = client.get("/admin/api/reports/anomalies", headers=admin).get_json() or {}
    check("OPTIONS 401 不计入失败认证",
          payload_opt.get("fail_15m") == 0
          and payload_opt.get("fail_raw_15m") == 400
          and payload_opt.get("fail_excluded_options_15m") == 400,
          (payload_opt.get("fail_15m"), payload_opt.get("fail_raw_15m"),
           payload_opt.get("fail_excluded_options_15m")))
    check("OPTIONS 挑战不产生爆破/探测告警",
          not any("爆破" in (w.get("message") or "") or "探测" in (w.get("message") or "")
                  for w in payload_opt.get("warnings") or []),
          payload_opt.get("warnings"))
    check("概览告警与异常报表同一口径",
          not any("爆破" in w.get("message", "") or "探测" in w.get("message", "")
                  for w in app_module._alert_warnings({})),
          [w.get("message") for w in app_module._alert_warnings({})])

    # 阈值以下不误报
    with store.connect() as conn:
        conn.execute("DELETE FROM svn_access")
        conn.commit()
    add_failures(10)
    payload2 = client.get("/admin/api/reports/anomalies", headers=admin).get_json() or {}
    check("失败认证低于阈值不告警", payload2.get("fail_15m") == 10
          and not any("爆破" in (w.get("message") or "") for w in payload2.get("warnings") or []),
          payload2.get("warnings"))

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
