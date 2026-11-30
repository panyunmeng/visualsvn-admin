"""Login-failure alerts fire only on sustained brute force, not on typos.

Run: python tests\\test_login_alert.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="vsadmin-loginalert-")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
os.environ["VSVSN_ADMIN_DATA"] = os.path.join(ROOT, "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = os.path.join(ROOT, "_backup_db")
os.makedirs(os.path.join(ROOT, "_backup_db"), exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = os.path.join(ROOT, "repos")
os.environ["VSVSN_DIRECT_MODE"] = "0"

import app  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


def run(console_rows=(), svn_rows=(), notices=()):
    app.store.recent_login_failed = lambda _m: list(console_rows)
    app.store.recent_svn_failures = lambda _m: list(svn_rows)
    app.store.list_admins = lambda: [{"username": "boss", "role": "superadmin"}]
    app.store.has_recent_notice = lambda *_a, **_k: bool(notices)
    app.store.add_notice = lambda *_a, **_k: None
    app.store.set_meta = lambda *_a, **_k: None
    app.store.audit = lambda *_a, **_k: None
    app.store.now = lambda: "2026-11-23T23:00:00+08:00"
    alerts = []
    app._send_alert = lambda msg, level, code, key: alerts.append((msg, key))
    result = app._scan_login_failures("system", 15, 30)
    return result, alerts


try:
    rows = [{"actor": "alice", "ip": "10.0.0.8", "ts": "2026-11-23T22:59:00+08:00"} for _ in range(5)]
    result, alerts = run(console_rows=rows)
    check("几次输错密码不报警", result["count"] == 0 and not alerts, (result["count"], alerts))

    rows = [{"actor": "alice", "ip": "10.0.0.8", "ts": "2026-11-23T22:59:00+08:00"} for _ in range(30)]
    result, alerts = run(console_rows=rows)
    check("同一账号 15 分钟 30 次才报警", result["count"] == 1 and len(alerts) == 1, (result["count"], alerts))

    rows = [{"actor": "alice", "ip": "127.0.0.1", "ts": "2026-11-23T22:59:00+08:00"} for _ in range(50)]
    result, alerts = run(console_rows=rows)
    check("本机/监控失败不触发", result["count"] == 0 and not alerts, (result["count"], alerts))

    svn = [{"username": f"u{i}", "ip": "10.0.0.9", "failures": 8,
            "last_ts": "2026-11-23T22:59:00+08:00"} for i in range(5)]
    result, alerts = run(svn_rows=svn)
    check("同一 IP 撞库多账号报警", any(f["kind"] == "distributed" for f in result["findings"]),
          result["findings"])

    rows = [{"actor": "alice", "ip": "10.0.0.8", "ts": "2026-11-23T22:59:00+08:00"} for _ in range(30)]
    result, alerts = run(console_rows=rows, notices=[1])
    check("6 小时内不重复提醒", not alerts, alerts)
finally:
    shutil.rmtree(ROOT, ignore_errors=True)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)
