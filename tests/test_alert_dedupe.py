"""告警去重（rc80）。

背景（生产 2026-11-27 只读取证）：14:46～19:06 通知中心每 10 分钟新增一条
「控制台容量告警：15 分钟内失败认证 N 次」，event_id/target 完全相同、数字一次比一次大；
容量巡检是无状态重算，`_send_alert` 没有去重，同一风险被刷成几十条未读。

本测试锁定：
1) 同一 key 在窗口内只放行一次，窗口过期后恢复；
2) 不同 key / 不同 target 互不影响；
3) `_send_alert` 真正用上该判定（抑制时不写告警列表）；
4) 去重表有上限，不会无限增长。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-dedupe-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
for sub in ("_data", "_templates", "_backup_db"):
    (ROOT / sub).mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"]}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, object]] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    CHECKS.append((name, bool(ok), detail))


def main() -> int:
    store.init()
    allows = app_module._alert_dedupe_allows
    store.set_meta(app_module._ALERT_DEDUPE_META, "")

    check("首次放行", allows("4103:capacity", 360, now=1000.0) is True)
    check("窗口内第二次被抑制", allows("4103:capacity", 360, now=1000.0 + 60) is False)
    check("窗口边界前仍抑制",
          allows("4103:capacity", 360, now=1000.0 + 359 * 60) is False)
    check("窗口过期后放行",
          allows("4103:capacity", 360, now=1000.0 + 361 * 60) is True)
    check("不同 target 互不影响",
          allows("4103:backup", 360, now=1000.0 + 362 * 60) is True)
    check("dedupe_minutes=0 视为不去重",
          allows("4103:none", 0, now=1000.0) is True
          and allows("4103:none", 0, now=1000.0) is True)

    # 去重表上限：不会无限增长
    store.set_meta(app_module._ALERT_DEDUPE_META, "")
    for index in range(130):
        allows("4103:k%d" % index, 360, now=2000.0 + index)
    raw = store.get_meta(app_module._ALERT_DEDUPE_META, "") or "{}"
    data = json.loads(raw)
    check("去重表最多保留 100 个键", 0 < len(data) <= 100, len(data))

    # _send_alert 接线：抑制时不追加告警条目
    store.set_meta(app_module._ALERT_DEDUPE_META, "")
    appended: list = []
    original_append = app_module._append_alert
    original_script = app_module._alert_script
    try:
        app_module._append_alert = lambda item: appended.append(item)
        app_module._alert_script = lambda: ""  # 不存在外部脚本，避免起进程
        first = app_module._send_alert("容量告警 A", "danger", 4103, "capacity",
                                       dedupe_minutes=360)
        check("首次告警被记录", first is False and len(appended) == 1, appended)
        second = app_module._send_alert("容量告警 B（数字更大）", "danger", 4103,
                                        "capacity", dedupe_minutes=360)
        check("窗口内重复告警被抑制", second is False and len(appended) == 1, appended)
        other = app_module._send_alert("备份告警", "warn", 4103, "backup",
                                       dedupe_minutes=360)
        check("不同 target 不被抑制", other is False and len(appended) == 2, appended)
    finally:
        app_module._append_alert = original_append
        app_module._alert_script = original_script

    src = (Path(__file__).resolve().parent.parent / "backend" / "app.py").read_text(
        encoding="utf-8")
    check("容量巡检使用 6 小时去重", 'dedupe_minutes=360' in src)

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
