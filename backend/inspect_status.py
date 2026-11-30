"""最近一次只读巡检结果的读取与规整。

数据来源：`deploy/install.ps1` 注册的每日任务 `VisualSVN Admin Console Inspect`
运行 `tools/prod-inspect.ps1 -OutJson <DataDir>\\logs\\inspect-last.json`。

控制台只读展示它，回答"最近一次巡检什么时候跑的、是不是 ok、失败项是什么"；
巡检本身失败（脚本异常/文件损坏）不能影响页面 → 这里全部走容错解析，不抛异常。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

RESULT_FILE = os.path.join("logs", "inspect-last.json")
MAX_FAILURES = 20


def _normalize_failures(raw) -> list[dict]:
    items: list[dict] = []
    if not isinstance(raw, list):
        return items
    for item in raw[:MAX_FAILURES]:
        if isinstance(item, dict):
            items.append({
                "check": str(item.get("check") or ""),
                "message": str(item.get("message") or "")[:400],
            })
    return items


def load_latest(data_dir: str | os.PathLike[str]) -> dict:
    """读取最近一次巡检结果；缺失/损坏时返回 available=False 与原因。"""
    path = Path(data_dir) / RESULT_FILE
    result: dict = {
        "available": False,
        "ok": None,
        "checked_at": "",
        "version": "",
        "failures": [],
        "failure_count": 0,
        "checks_summary": {},
        "file_mtime": "",
        "reason": "",
    }
    try:
        if not path.is_file():
            result["reason"] = "尚无巡检结果（每日 08:00 由计划任务生成）"
            return result
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            result["reason"] = "巡检结果格式异常"
            return result
        raw_failures = parsed.get("failures")
        failures = _normalize_failures(raw_failures)
        failure_count = len(raw_failures) if isinstance(raw_failures, list) else 0
        checks = parsed.get("checks") or {}
        hooks = checks.get("hooks") if isinstance(checks, dict) else None
        db = checks.get("db") if isinstance(checks, dict) else None
        result.update({
            "available": True,
            "ok": bool(parsed.get("ok")),
            "checked_at": str(parsed.get("checked_at") or ""),
            "version": str(parsed.get("version") or ""),
            "failures": failures,
            "failure_count": failure_count,
            "checks_summary": {
                "hooks_total": (hooks or {}).get("total") if isinstance(hooks, dict) else None,
                "hooks_guard_current": (hooks or {}).get("guard_current") if isinstance(hooks, dict) else None,
                "audit_total": (db or {}).get("audit_total") if isinstance(db, dict) else None,
                "audit_24h": (db or {}).get("audit_24h") if isinstance(db, dict) else None,
                "backup_dirs": checks.get("backup_dirs") if isinstance(checks, dict) else None,
                "release_files": checks.get("release_files") if isinstance(checks, dict) else None,
            },
        })
        try:
            result["file_mtime"] = _mtime_iso(path)
        except OSError:
            pass
    except Exception as exc:  # 展示层永不因巡检文件异常而报错
        result["reason"] = f"读取巡检结果失败：{exc}"
    return result


def _mtime_iso(path: Path) -> str:
    import datetime

    return datetime.datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
