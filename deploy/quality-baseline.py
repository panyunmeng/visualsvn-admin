"""提交卫生的"基线日"一次性落库（幂等）：基线 = 功能第一次安装/启用的日期。

背景（用户 2026-11-26 裁决）：控制台会频繁重装升级，基线日不能被每次安装刷新；
应以"这个功能第一次装到本机"为准。因此：

* 首次运行：把 first_install_at 落成"最早证据"（已有 commit_quality 行取最早判定日，
  否则取当天），并把 quality_effective_from / audit_effective_from 落成该日期；
* 之后每次安装再运行：只读不写，绝不覆盖已有基线。

安装器在装完后以本机 Python 调用本脚本（见 deploy/install.ps1）。

用法：python deploy/quality-baseline.py --data-dir D:\\VSAdminData
退出码：0 = 已就绪（首次写入或已存在均可），1 = 失败。
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKEND = os.path.join(ROOT, "backend")
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)
VENDOR = os.path.join(BACKEND, "vendor")
if os.path.isdir(VENDOR) and VENDOR not in sys.path:
    sys.path.insert(0, VENDOR)


def _earliest_judged_day(store) -> str:
    """已有判定记录时，用最早一次判定日作为"功能首次启用"的证据。"""
    try:
        with store.connect() as conn:
            row = conn.execute("SELECT MIN(judged_at) FROM commit_quality").fetchone()
    except Exception:
        return ""
    raw = (row or [""])[0] or ""
    raw = str(raw).strip()
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return raw[:10] if len(raw) >= 10 else ""


def _earliest_audit_day(store) -> str:
    try:
        with store.connect() as conn:
            row = conn.execute(
                "SELECT MIN(ts) FROM audit WHERE action LIKE 'commit-quality%' OR action = 'precommit-audit'"
            ).fetchone()
    except Exception:
        return ""
    raw = str((row or [""])[0] or "").strip()
    return raw[:10] if len(raw) >= 10 else ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default=os.environ.get("VSVSN_ADMIN_DATA", ""))
    args = parser.parse_args()
    data_dir = (args.data_dir or "").strip()
    if not data_dir:
        print("缺少 --data-dir（或先设 VSVSN_ADMIN_DATA）", flush=True)
        return 1
    os.environ["VSVSN_ADMIN_DATA"] = data_dir

    import store  # noqa: E402  (路径在 import 前已就绪)

    # 全新数据目录（安装器先于控制台初始化调用）也要能落基线：显式建表。
    # 注意 auto_recover=False：否则空目录会被 store.init 用"最近的备份库"填充，
    # 脚本就会读到别的环境（生产/验收机）的基线，测试里真实踩过。
    store.init(auto_recover=False)
    import config as _config
    expected_db = os.path.join(data_dir, "admin.db")
    if os.path.abspath(_config.DB_PATH) != os.path.abspath(expected_db):
        print(f"数据目录解析异常：期望 {expected_db}，实际 {_config.DB_PATH}", flush=True)
        return 1

    existing_install = (store.get_meta("quality_first_install_at", "") or "").strip()
    existing_quality = (store.get_meta("quality_effective_from", "") or "").strip()
    existing_audit = (store.get_meta("audit_effective_from", "") or "").strip()

    # 已有 install_at 就是唯一权威日期，缺的键按它补、漂移的键按它纠；
    # 重新推算（derived/当天）只在"从未有过首次安装记录"时使用。
    pinned = existing_install[:10]
    pinned = pinned if re.match(r"^\d{4}-\d{2}-\d{2}$", pinned) else ""

    def align(key: str, current: str) -> None:
        if pinned and current and current != pinned:
            print(f"基线漂移已纠正：{key} {current} → {pinned}（以首次安装为准）", flush=True)
            store.set_meta(key, pinned)

    if existing_install and existing_quality and existing_audit:
        align("quality_effective_from", existing_quality)
        align("audit_effective_from", existing_audit)
        print(f"基线已存在，保持不变：effective_from={store.get_meta('quality_effective_from', '')} "
              f"install_at={existing_install}", flush=True)
        return 0

    derived = _earliest_judged_day(store) or _earliest_audit_day(store)
    first_day = pinned or derived or date.today().isoformat()
    if not existing_install:
        # 已有历史证据时，安装时间用"当天 + 00:00"表示"不早于该日首次启用"
        store.set_meta("quality_first_install_at", f"{first_day}T00:00:00")
    if not existing_quality:
        store.set_meta("quality_effective_from", first_day)
    if not existing_audit:
        store.set_meta("audit_effective_from", first_day)
    align("quality_effective_from", (store.get_meta("quality_effective_from", "") or "").strip())
    align("audit_effective_from", (store.get_meta("audit_effective_from", "") or "").strip())
    print(
        f"基线已落库：effective_from={store.get_meta('quality_effective_from', '')} "
        f"install_at={store.get_meta('quality_first_install_at', '')} "
        f"(依据={'首次安装记录' if pinned else (derived or '无历史判定，取当天')})",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
