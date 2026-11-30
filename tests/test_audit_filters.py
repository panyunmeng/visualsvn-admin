"""审计日志筛选回归：hide_scan 排除 login-scan、动作筛选、分页偏移。

对应 v85 修复：/audit 默认被 login-scan（每 30 秒系统扫描）淹没，
表单新增“隐藏 login-scan”勾选，后端 query_audit 支持 exclude_action。

Run:  python tests\\test_audit_filters.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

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

tmp = Path(tempfile.mkdtemp(prefix="vsadmin-audit-filter-"))
os.environ["VSVSN_ADMIN_DATA"] = str(tmp / "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = str(tmp / "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(tmp / "templates")
for name in ("data", "repos", "templates"):
    (tmp / name).mkdir(parents=True, exist_ok=True)

import store  # noqa: E402


def main() -> int:
    store.init()
    for index in range(4):
        store.audit("admin", "user", f"target{index}", f"人工操作 {index}")
    for index in range(20):
        store.audit("system", "login-scan", "system", "findings=0")
    store.audit("admin", "account-attr", "someone", "改属性")

    checks = []
    all_items, all_total = store.query_audit(limit=100)
    checks.append(("默认能看到全部记录", all_total == 25, all_total))
    scan_items, scan_total = store.query_audit(limit=100, action="login-scan")
    checks.append(("按动作筛选 login-scan", scan_total == 20, scan_total))
    human_items, human_total = store.query_audit(limit=100, exclude_action="login-scan")
    checks.append(("hide_scan 排除 login-scan", human_total == 5, human_total))
    checks.append(("hide_scan 结果里没有 login-scan",
                   all(item["action"] != "login-scan" for item in human_items), ""))

    attr_items, attr_total = store.query_audit(limit=100, action="account-attr")
    checks.append(("控制台动作 account-attr 可筛选", attr_total == 1, attr_total))
    _hits, hit_total = store.query_audit(limit=100, text="account-attr")
    checks.append(("审计关键字能匹配动作名", hit_total == 1, hit_total))
    page1, total = store.query_audit(limit=2, offset=0, exclude_action="login-scan")
    page2, _ = store.query_audit(limit=2, offset=2, exclude_action="login-scan")
    checks.append(("隐藏扫描后分页偏移正确",
                   len(page1) == 2 and len(page2) == 2
                   and page1[0]["id"] != page2[0]["id"], f"{len(page1)}/{len(page2)}"))

    failed = [(name, detail) for name, ok, detail in checks if not ok]
    for name, ok, detail in checks:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + str(detail) + "]") if detail and not ok else ""))
    print(f"\n{len(checks) - len(failed)}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
