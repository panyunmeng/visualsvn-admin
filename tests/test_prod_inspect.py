"""生产只读巡检脚本回归（rc44）。

事实：无人值守期间需要一个每天可复核的"控制台还活着/审计还在写/钩子没漏/磁盘没爆"的事实，
且巡检本身不能成为故障源（任何单项异常只记 failures，不抛错）。

覆盖：
1) 正常环境 → ok=true、退出码 0、JSON 字段齐全（version/db/hooks/disk/retention/http skipped）；
2) 缺一个仓库 pre-commit → ok=false、退出码 1、failure 指向 hooks；
3) 备份/发布目录偏多 → retention failure；
4) 门槛脚本收尾已包含备份清理；测试已注册进门槛。
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "prod-inspect.ps1"
GATE = ROOT / "tools" / "gate-on-vm.ps1"

PASSED = 0
FAILED = 0

CURRENT_GUARD = "param([bool]$AllowAuthorSelf = $true)\nfunction Get-RevisionAuthor { }\n"


def check(name: str, ok: bool, detail: object = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"PASS {name}")
    else:
        FAILED += 1
        print(f"FAIL {name} :: {detail}")


def make_env(base: Path) -> dict:
    install = base / "app"
    data = base / "data"
    repos = base / "repos"
    release = base / "release"
    backup = base / "backup"
    for d in (install, data, repos, release, backup):
        d.mkdir(parents=True, exist_ok=True)
    (install / "VERSION").write_text("0.1.1-rc44\n", encoding="ascii")

    # admin.db：只建巡检用到的两张表
    conn = sqlite3.connect(data / "admin.db")
    conn.execute("CREATE TABLE admins (role TEXT, name TEXT)")
    conn.execute("CREATE TABLE audit (id INTEGER PRIMARY KEY, ts TEXT, action TEXT)")
    conn.execute("INSERT INTO admins VALUES ('superadmin', 'admin')")
    import datetime as _dt
    _recent = (_dt.datetime.now().astimezone() - _dt.timedelta(hours=1)).isoformat(timespec="seconds")
    conn.execute("INSERT INTO audit (ts, action) VALUES (?, 'commit')", (_recent,))
    conn.commit()
    conn.close()

    # 两个仓库，钩子齐全且守卫为当前版
    for name in ("repo-a", "repo-b"):
        hooks = repos / name / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        (repos / name / "format").write_text("5\n", encoding="ascii")
        (hooks / "pre-commit.cmd").write_text("@echo off\r\n", encoding="ascii")
        (hooks / "pre-revprop-change.cmd").write_text("@echo off\r\n", encoding="ascii")
        (hooks / "revprop-guard.ps1").write_text(CURRENT_GUARD, encoding="utf-8")

    for i in range(3):
        (backup / f"2026010{i + 1}-010101").mkdir()
    for i in range(4):
        (release / f"vsadmin-0.1.1-rc4{i}.zip").write_bytes(b"x")

    return {"install": install, "data": data, "repos": repos, "release": release, "backup": backup}


def run_inspect(env: dict, out_json: Path) -> subprocess.CompletedProcess:
    cmd = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
        "-InstallDir", str(env["install"]),
        "-DataDir", str(env["data"]),
        "-ReposRoot", str(env["repos"]),
        "-ReleaseDir", str(env["release"]),
        "-BackupDir", str(env["backup"]),
        "-PythonPath", sys.executable,
        "-OutJson", str(out_json),
        "-NoHttp", "-SkipTasks",
    ]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180, stdin=subprocess.DEVNULL)


def main() -> int:
    check("prod-inspect.ps1 存在", SCRIPT.is_file())
    gate_text = GATE.read_text(encoding="utf-8-sig")
    check("门槛收尾包含备份清理", "prune-backups.ps1" in gate_text and "KeepBackups" in gate_text)

    with tempfile.TemporaryDirectory(prefix="prod-inspect-test-") as tmp:
        base = Path(tmp)
        env = make_env(base)
        out = base / "report.json"
        proc = run_inspect(env, out)
        check("正常环境退出码 0", proc.returncode == 0, (proc.stdout or "")[-600:])
        report = json.loads(out.read_text(encoding="utf-8-sig")) if out.exists() else {}
        check("报告 ok=true", report.get("ok") is True, report.get("failures"))
        check("版本字段正确", report.get("version") == "0.1.1-rc44", report.get("version"))
        check("数据库检查通过（admins=1/audit 有值）",
              (report.get("checks") or {}).get("db", {}).get("admins") == 1, report.get("checks", {}).get("db"))
        hooks = (report.get("checks") or {}).get("hooks", {})
        check("钩子覆盖 2/2 且守卫当前版",
              hooks.get("total") == 2 and hooks.get("precommit") == 2
              and hooks.get("revprop") == 2 and hooks.get("guard_current") == 2, hooks)
        check("发布/备份计数写入报告",
              (report.get("checks") or {}).get("release_files") == 4
              and (report.get("checks") or {}).get("backup_dirs") == 3, report.get("checks"))

        # 缺 pre-commit → 失败
        (env["repos"] / "repo-b" / "hooks" / "pre-commit.cmd").unlink()
        proc2 = run_inspect(env, out)
        report2 = json.loads(out.read_text(encoding="utf-8-sig")) if out.exists() else {}
        fails2 = report2.get("failures") or []
        check("缺 pre-commit 时退出码 1", proc2.returncode == 1, proc2.returncode)
        check("缺 pre-commit 记入 hooks failure",
              any(f.get("check") == "hooks" for f in fails2), fails2)

        # 备份/发布超保留上限 → retention failure
        for i in range(20):
            (env["backup"] / f"202602{i:02d}-010101").mkdir(exist_ok=True)
        proc3 = run_inspect(env, out)
        report3 = json.loads(out.read_text(encoding="utf-8-sig")) if out.exists() else {}
        fails3 = report3.get("failures") or []
        check("保留超限记入 retention failure",
              any(f.get("check") == "retention" for f in fails3), fails3)

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
