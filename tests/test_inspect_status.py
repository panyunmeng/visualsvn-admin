"""最近一次只读巡检结果的读取回归（rc47）。

事实：每日 08:00 计划任务写 `DataDir\\logs\\inspect-last.json`；控制台只读展示它。
约束：巡检文件缺失/损坏必须降级为"尚无记录/读取失败"，绝不能把系统健康页搞挂。

覆盖：
1) 正常文件 → available/ok/时间/版本/失败项/摘要字段解析；
2) 文件缺失 → available=False + 提示文案；
3) JSON 损坏 → available=False + reason（不抛异常）；
4) failures 结构异常 → 归一化为空列表；
5) app.py 已接线、前端已渲染（静态断言）。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import inspect_status  # noqa: E402

PASSED = 0
FAILED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"PASS {name}")
    else:
        FAILED += 1
        print(f"FAIL {name} :: {detail}")


SAMPLE = {
    "checked_at": "2026-11-27T08:00:03",
    "host": "SVN",
    "version": "0.1.1-rc46",
    "ok": True,
    "failures": [],
    "checks": {
        "hooks": {"total": 1047, "precommit": 1047, "revprop": 1047, "guard_current": 1047},
        "db": {"admins": 3, "audit_total": 7908, "audit_24h": 1400},
        "backup_dirs": 11,
        "release_files": 6,
    },
}


def write_result(data_dir: Path, payload) -> Path:
    logs = data_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / "inspect-last.json"
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def main() -> int:
    app_src = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    app_js = (ROOT / "webui" / "admin" / "static" / "app.js").read_text(encoding="utf-8")
    check("app.py 已接线巡检接口", "inspect_status" in app_src and "/admin/api/system/inspect" in app_src)
    check("系统健康页渲染最近巡检（前端）", "最近一次只读巡检" in app_js and "/system/inspect" in app_js)

    with tempfile.TemporaryDirectory(prefix="inspect-status-") as tmp:
        base = Path(tmp)

        # 正常
        write_result(base, SAMPLE)
        r = inspect_status.load_latest(base)
        check("正常文件 available=True", r["available"] is True, r)
        check("ok/时间/版本解析", r["ok"] is True and r["checked_at"].startswith("2026-11-27")
              and r["version"] == "0.1.1-rc46", r)
        sum_ = r["checks_summary"]
        check("摘要字段解析（钩子/审计/保留）",
              sum_.get("hooks_total") == 1047 and sum_.get("hooks_guard_current") == 1047
              and sum_.get("audit_total") == 7908 and sum_.get("backup_dirs") == 11, sum_)

        # 失败项
        payload = dict(SAMPLE)
        payload["ok"] = False
        payload["failures"] = [{"check": "hooks", "message": "pre-commit 覆盖 1/2"},
                               {"check": "disk", "message": "C 盘空闲 3GB"}]
        write_result(base, payload)
        r2 = inspect_status.load_latest(base)
        check("失败项归一化", r2["ok"] is False and r2["failure_count"] == 2
              and r2["failures"][0]["check"] == "hooks", r2)

        # 缺失
        base2 = Path(tmp) / "empty"
        base2.mkdir()
        r3 = inspect_status.load_latest(base2)
        check("缺失文件降级 available=False", r3["available"] is False and "尚无巡检结果" in r3["reason"], r3)

        # 损坏 JSON
        write_result(base, "{not json")
        r4 = inspect_status.load_latest(base)
        check("损坏 JSON 不抛异常", r4["available"] is False and r4["reason"].startswith("读取巡检结果失败"), r4)

        # failures 结构异常
        payload = dict(SAMPLE)
        payload["failures"] = "oops"
        write_result(base, payload)
        r5 = inspect_status.load_latest(base)
        check("failures 结构异常归一化为空列表", r5["failures"] == [] and r5["failure_count"] == 0, r5)

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
