"""系统健康页的计划任务清单（rc67）。

背景：`_tasks_status()` 原来硬编码 5 个任务名，漏了 `Inspect`、
`LogRewrite Prune`、`Quality Judge`。生产 `/api/system` 因此只返回 4 个任务，
每 10 分钟跑一次、决定 judged_by 是 rules 还是 llm 的质量判定 worker 看不见——
AI 判定实际没生效时页面仍然全绿（2026-11-27 生产实测：配置 llm，358 条全 rules）。

本测试锁定：
1) 清单覆盖安装器注册的全部 8 个任务；
2) 全部存在时 8 条都返回，Quality Judge 在列；
3) 可选任务缺失（NativeShell 无 SiteProbe、-SkipQualityJudge 无 Quality Judge）被剔除，
   不把安装参数选择判成故障；
4) 必选任务缺失要保留在列表里（state=missing、ok=False），让门禁变红；
5) 门禁文案按实际任务数生成，不再写死数字。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-tasks-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
for sub in ("_data", "_templates", "_backup_db"):
    (ROOT / sub).mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []

EXPECTED_TASKS = {
    "VisualSVN Admin Console",
    "VisualSVN Admin Console Watchdog",
    "VisualSVN Admin Console Backup",
    "VisualSVN Admin Console Inspect",
    "VisualSVN Admin Console LogRewrite Prune",
    "VisualSVN-Console-CapacityWatch",
    "VisualSVN Admin Console Quality Judge",
    "VisualSVN-Console-SiteProbe",
}


def check(name: str, ok: bool, detail: object = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def fake_query(missing: set[str] | None = None, state: str = "Ready",
               last_result: int = 0, calls: list | None = None,
               arguments: str = "-NoProfile -File quality-judge.ps1 -Limit 100"):
    """替身：返回 _query_tasks_powershell 的批量结果（缺失的不返回）。"""
    missing = missing or set()

    def _query(names: list[str]) -> dict:
        if calls is not None:
            calls.append(list(names))
        out = {}
        for name in names:
            if name in missing:
                continue
            out[name] = {"name": name, "state": state, "last_result": last_result,
                         "last_run": "", "next_run": "", "arguments": arguments}
        return out

    return _query


def reset_cache() -> None:
    app_module._TASK_CACHE.clear()
    app_module._TASK_CACHE.update({"at": 0.0, "value": {}})

def main() -> int:
    names = [name for name, _optional in app_module.CONSOLE_TASKS]
    check("清单覆盖安装器注册的全部 8 个任务",
          set(names) == EXPECTED_TASKS, sorted(set(names) ^ EXPECTED_TASKS))
    check("清单无重复", len(names) == len(set(names)), len(names))
    check("质量判定与巡检任务在清单里",
          "VisualSVN Admin Console Quality Judge" in names
          and "VisualSVN Admin Console Inspect" in names
          and "VisualSVN Admin Console LogRewrite Prune" in names,
          names)

    original = app_module._query_tasks_powershell
    try:
        calls: list = []
        reset_cache()
        app_module._query_tasks_powershell = fake_query(calls=calls)
        all_rows = app_module._tasks_status()
        check("全部存在时返回 8 条", len(all_rows) == 8, len(all_rows))
        check("一次批量查询覆盖全部 8 个任务",
              len(calls) == 1 and sorted(calls[0]) == sorted(EXPECTED_TASKS), calls)
        check("质量判定 worker 出现在健康页",
              any(row["name"] == "VisualSVN Admin Console Quality Judge" for row in all_rows),
              [row["name"] for row in all_rows])
        check("全部正常时门禁可绿", all(row["ok"] for row in all_rows),
              [(row["name"], row["ok"]) for row in all_rows])
        check("动作参数与状态同源取回",
              app_module._scheduled_task_arguments("VisualSVN Admin Console Quality Judge")
              == "-NoProfile -File quality-judge.ps1 -Limit 100",
              app_module._scheduled_task_arguments("VisualSVN Admin Console Quality Judge"))
        check("缓存命中不再起新进程（总共 1 次查询）", len(calls) == 1, calls)
        second = app_module._tasks_info(names)
        check("缓存命中仍带派生字段 ok（否则门禁 KeyError）",
              all("ok" in row and row["ok"] for row in second.values()),
              [(k, sorted(v.keys())) for k, v in second.items()])

        reset_cache()
        app_module._query_tasks_powershell = fake_query(
            missing={"VisualSVN-Console-SiteProbe", "VisualSVN Admin Console Quality Judge"})
        optional_rows = app_module._tasks_status()
        check("可选任务缺失被剔除（6 条）", len(optional_rows) == 6, len(optional_rows))
        check("被剔除的是 SiteProbe 与 Quality Judge",
              not any(row["name"] in ("VisualSVN-Console-SiteProbe",
                                      "VisualSVN Admin Console Quality Judge")
                      for row in optional_rows),
              [row["name"] for row in optional_rows])
        check("可选任务缺失不把门禁判红", all(row["ok"] for row in optional_rows),
              [(row["name"], row["ok"]) for row in optional_rows])

        reset_cache()
        app_module._query_tasks_powershell = fake_query(
            missing={"VisualSVN Admin Console Inspect"})
        required_rows = app_module._tasks_status()
        inspect_row = next((row for row in required_rows
                            if row["name"] == "VisualSVN Admin Console Inspect"), None)
        check("必选任务缺失仍保留并判红",
              inspect_row is not None and inspect_row["state"] == "missing"
              and inspect_row["ok"] is False, inspect_row)
        check("必选缺失时门禁变红", not all(row["ok"] for row in required_rows),
              [(row["name"], row["ok"]) for row in required_rows])
    finally:
        app_module._query_tasks_powershell = original

    # COM 返回数字状态（1 Disabled / 2 Queued / 3 Ready / 4 Running）
    rows = app_module._task_rows_from_json(
        '[{"name":"X","state":4,"last_result":0,"arguments":"-Limit 1"}]')
    check("COM 数字状态 4 映射为 Running",
          rows.get("X", {}).get("state") == "Running"
          and rows["X"].get("arguments") == "-Limit 1", rows)
    rows = app_module._task_rows_from_json('[{"name":"Y","state":1}]')
    check("COM 数字状态 1 映射为 Disabled", rows.get("Y", {}).get("state") == "Disabled", rows)

    # COM 不可用（受限环境）时回退 Get-ScheduledTask 实现
    original_com = app_module._query_tasks_com
    original_cmdlet = app_module._query_tasks_cmdlet
    try:
        app_module._query_tasks_com = lambda names: {}
        app_module._query_tasks_cmdlet = lambda names: {
            "X": {"name": "X", "state": "Ready", "last_result": 0,
                  "last_run": "", "next_run": "", "arguments": ""}}
        fallback = app_module._query_tasks_powershell(["X"])
        check("COM 不可用时回退 cmdlet 实现",
              fallback.get("X", {}).get("state") == "Ready", fallback)
    finally:
        app_module._query_tasks_com = original_com
        app_module._query_tasks_cmdlet = original_cmdlet

    src = (Path(__file__).resolve().parent.parent / "backend" / "app.py").read_text(encoding="utf-8")
    check("门禁文案按实际任务数生成", '"label": f"{len(tasks)} 个计划任务正常"' in src)
    check("不再硬编码旧的 5 任务名列表",
          'names = ["VisualSVN Admin Console", "VisualSVN Admin Console Backup",' not in src)

    docs_dir = Path(__file__).resolve().parent.parent / "docs"
    # 交付说明/生产部署方案会逐条列任务名；清单类文档只要求数量正确。
    docs_expect_jq = {"交付说明.md": True, "生产部署方案.md": True,
                      "cutover-checklist.md": False}
    for doc_name, expect_jq in docs_expect_jq.items():
        doc_path = docs_dir / doc_name
        if not doc_path.is_file():
            check(f"文档存在：{doc_name}", False, str(doc_path))
            continue
        text = doc_path.read_text(encoding="utf-8")
        check(f"{doc_name} 写的是 8 个计划任务",
              "5 个计划任务" not in text and "8 个计划任务" in text, doc_name)
        if expect_jq:
            check(f"{doc_name} 提到质量判定任务", "Quality Judge" in text, doc_name)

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
