"""健康检查必须是“快探针”：不能在大库/写并发时做全库扫描。

对应 2026-11-24 生产 503：门狗每 10s 调 /admin/api/health，旧实现每次都跑
PRAGMA quick_check，库大时偶发阻塞十几秒，连续两次失败就会重启控制台，
造成 Apache 503。改为缓存 quick_check 后，health 只读内存状态。

Run:  python tests\\test_health_liveness.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

tmp = Path(tempfile.mkdtemp(prefix="vsadmin-health-test-"))
for name in ("data", "repos", "templates"):
    (tmp / name).mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_ADMIN_DATA"] = str(tmp / "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = str(tmp / "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(tmp / "templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(tmp / "data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")

import app as app_module  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:200]))


def main() -> int:
    client = app_module.app.test_client()
    first = client.get("/admin/api/health")
    payload = first.get_json() or {}
    checks = payload.get("checks") or {}
    check("健康检查 200", first.status_code == 200, first.status_code)
    check("返回 db=ok（缓存）", checks.get("db") == "ok", checks.get("db"))
    check("返回 uptime", isinstance(checks.get("uptime"), int), checks.get("uptime"))
    check("db_checked_age 为 None 或整数",
          checks.get("db_checked_age") is None or isinstance(checks.get("db_checked_age"), int),
          checks.get("db_checked_age"))

    started = time.time()
    for _ in range(20):
        response = client.get("/admin/api/health")
        assert response.status_code == 200
    elapsed = time.time() - started
    check("20 次健康检查总耗时 < 2s", elapsed < 2.0, f"{elapsed:.2f}s")

    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + detail + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
