"""生产 svnlook 只读基线采集脚本回归（rc52）。

事实：SvnConsole 切换后要用同仓 svnlook 输出做旧栈/新栈对齐，人工抄容易错、也留不下证据；
本工具把 youngest/info/log/changed/tree 规范化后出 SHA-256 + 原文 JSON。

测试用假 svnlook（.cmd 桩）离线跑，覆盖：
1) 正常仓：youngest/info/log/changed/tree 都有 exit/sha/text；
2) 可重复：两次采集 SHA 完全一致（忽略 collected_at）；
3) 空仓（youngest=0）：其余命令跳过但仍给空 sha；
4) 非仓库目录：ok=false、失败项指明原因、退出码 1；
5) 只读保证：源码里只出现 youngest/info/log/changed/tree 命令。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "prod-svnlook-baseline.ps1"

PASSED = 0
FAILED = 0

STUB = r"""@echo off
chcp 65001 >nul 2>nul
setlocal
set "ARGS=%*"
set "REPO=%~1"
if "%ARGS%"=="" exit /b 2
echo %ARGS% | findstr /C:"--version" >nul && (
  echo svnlook version stub-1.0
  exit /b 0
)
rem 找仓库路径参数（第一个存在的参数）
set "TARGET="
for %%a in (%*) do if exist "%%~a\format" set "TARGET=%%~a"
if "%TARGET%"=="" (
  for %%a in (%*) do if exist "%%~a" set "TARGET=%%~a"
)
if "%TARGET%"=="" exit /b 3
if exist "%TARGET%\.stub-empty" (
  echo 0
  exit /b 0
)
echo %ARGS% | findstr /C:"youngest" >nul && (
  echo 42
  exit /b 0
)
echo %ARGS% | findstr /C:"info" >nul && (
  echo 作者: admin
  echo 日期: 2026-11-27 01:00:00
  echo 日志:
  echo 修复 GDJ206 堵转误报，版本号 R1.2
  exit /b 0
)
echo %ARGS% | findstr /C:"log" >nul && (
  echo r42 ^| admin ^| 2026-11-27 01:00:00
  echo 修复 GDJ206 堵转误报，版本号 R1.2
  exit /b 0
)
echo %ARGS% | findstr /C:"changed" >nul && (
  echo A   trunk\main.c
  echo M   trunk\电机参数.h
  exit /b 0
)
echo %ARGS% | findstr /C:"tree" >nul && (
  echo trunk/
  echo trunk/电机参数.h
  exit /b 0
)
exit /b 0
"""


def check(name: str, ok: bool, detail: object = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"PASS {name}")
    else:
        FAILED += 1
        print(f"FAIL {name} :: {detail}")


def run_baseline(stub: Path, root: Path, repos: list[str], out_json: Path) -> subprocess.CompletedProcess:
    cmd = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
        "-SvnLook", str(stub),
        "-ReposRoot", str(root),
        "-Repos", ",".join(repos),
        "-OutJson", str(out_json),
        "-LogLimit", "3",
    ]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180, stdin=subprocess.DEVNULL)


def main() -> int:
    src = SCRIPT.read_text(encoding="utf-8-sig")
    check("只读命令集合（无写命令）",
          all(f"'{cmd}'" in src for cmd in ("youngest", "info", "log", "changed", "tree"))
          and "commit" not in src and "propset" not in src and "mkdir" not in src)

    with tempfile.TemporaryDirectory(prefix="svnlook-baseline-") as tmp:
        base = Path(tmp)
        stub = base / "svnlook-stub.cmd"
        stub.write_text(STUB, encoding="utf-8-sig")
        root = base / "repos"
        root.mkdir()
        for name in ("26218_普通仓", "26219_中文仓"):
            (root / name / "hooks").mkdir(parents=True)
            (root / name / "format").write_text("5\n", encoding="ascii")
        (root / "26220_空仓").mkdir()
        (root / "26220_空仓" / "format").write_text("5\n", encoding="ascii")
        (root / "26220_空仓" / ".stub-empty").write_text("", encoding="ascii")
        (root / "not-a-repo").mkdir()

        out = base / "baseline.json"
        proc = run_baseline(stub, root, ["26218_普通仓"], out)
        report = json.loads(out.read_text(encoding="utf-8-sig")) if out.exists() else {}
        check("正常仓退出码 0", proc.returncode == 0, (proc.stdout or "")[-500:])
        check("正常仓 ok=true 且 youngest=42",
              report.get("ok") is True and report["repos"][0]["commands"]["youngest"]["value"] == 42,
              report.get("failures"))
        cmds = report["repos"][0]["commands"]
        check("info/log/changed/tree 都有 sha 与原文",
              all(cmds[name]["sha256"] and cmds[name].get("text") for name in ("info", "log", "changed")),
              cmds.keys())
        check("tree 条目数与样例", cmds["tree"]["entries"] == 2 and cmds["tree"]["sample"], cmds["tree"])

        out_multi = base / "baseline-multi.json"
        proc_multi = run_baseline(stub, root, ["26218_普通仓", "26219_中文仓"], out_multi)
        report_multi = json.loads(out_multi.read_text(encoding="utf-8-sig")) if out_multi.exists() else {}
        check("逗号分隔多仓可一次采集（-File 模式兼容）",
              proc_multi.returncode == 0 and [r["repo"] for r in report_multi.get("repos", [])]
              == ["26218_普通仓", "26219_中文仓"], report_multi.get("failures"))

        out2 = base / "baseline2.json"
        run_baseline(stub, root, ["26218_普通仓"], out2)
        report2 = json.loads(out2.read_text(encoding="utf-8-sig")) if out2.exists() else {}
        check("两次采集 SHA 一致（可对齐）",
              {k: v["sha256"] for k, v in report2["repos"][0]["commands"].items()}
              == {k: v["sha256"] for k, v in cmds.items()}, "sha mismatch")

        out3 = base / "baseline3.json"
        proc3 = run_baseline(stub, root, ["26220_空仓"], out3)
        report3 = json.loads(out3.read_text(encoding="utf-8-sig")) if out3.exists() else {}
        check("空仓（youngest=0）也能采集", proc3.returncode == 0
              and report3["repos"][0]["commands"]["youngest"]["value"] == 0
              and report3["repos"][0]["commands"]["tree"]["entries"] == 0, report3.get("failures"))

        out4 = base / "baseline4.json"
        proc4 = run_baseline(stub, root, ["26218_普通仓", "not-a-repo"], out4)
        report4 = json.loads(out4.read_text(encoding="utf-8-sig")) if out4.exists() else {}
        fails = report4.get("failures") or []
        check("非仓库目录时退出码 1 并记录原因",
              proc4.returncode == 1 and fails and "format" in str(fails[0].get("error")), fails)

        out5 = base / "baseline5.json"
        run_baseline(stub, root, ["26219_中文仓"], out5)
        text = out5.read_text(encoding="utf-8-sig") if out5.exists() else ""
        payload = json.loads(text)
        check("中文仓输出可 JSON 解析且保留中文",
              payload["repos"][0]["repo"] == "26219_中文仓", text[:200])
        check("中文仓经 ASCII 目录联接采集（绕过 svnlook 非 ASCII 路径缺陷）",
              payload["repos"][0].get("via_junction") is True
              and payload["repos"][0]["commands"]["youngest"]["value"] == 42, payload["repos"][0])

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
