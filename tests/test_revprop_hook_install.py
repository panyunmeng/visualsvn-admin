"""revprop 钩子安装器的安全性与分批上线回归（rc33）。

生产上要一次替换 1000+ 仓库的 pre-revprop-change 钩子，所以安装器必须证明自己：
1) 只改名备份、不删除任何文件；2) 支持 -Repo 单个仓库灰度；3) 可 -Rollback 还原；
4) 重跑幂等（不产生无意义 .bak）；5) .cmd 显式带 -DataDir；6) 未知仓库必须拒绝。

跑法：python tests/test_revprop_hook_install.py
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "install-revprop-hook.ps1"
GUARD = ROOT / "deploy" / "revprop-guard.ps1"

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


def make_repo(root: Path, name: str, legacy_hook: str = "@echo off\r\nexit /b 0\r\n") -> Path:
    repo = root / name
    (repo / "hooks").mkdir(parents=True, exist_ok=True)
    (repo / "format").write_text("5\n", encoding="ascii")
    # svnadmin create 的 hooks 目录自带 *.tmpl 示例模板；它不是活动钩子，安装器不能把它当旧钩子改名。
    (repo / "hooks" / "pre-revprop-change.tmpl").write_text("#!/bin/sh\nexit 0\n", encoding="ascii")
    if legacy_hook:
        (repo / "hooks" / "pre-revprop-change.cmd").write_text(legacy_hook, encoding="ascii")
    return repo


def run_installer(*args: str) -> subprocess.CompletedProcess:
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", str(SCRIPT), *args]
    return subprocess.run(cmd, capture_output=True, timeout=180,
                          stdin=subprocess.DEVNULL,
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def snapshot(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            out[str(path.relative_to(root))] = path.read_text(encoding="utf-8", errors="replace")
    return out


def main() -> int:
    check("install-revprop-hook.ps1 存在", SCRIPT.is_file())
    raw = SCRIPT.read_bytes()
    check("install-revprop-hook.ps1 带 UTF-8 BOM", raw[:3] == b"\xef\xbb\xbf", raw[:3])
    text = raw.decode("utf-8-sig")

    # 静态安全审计：禁用不可恢复的删除/覆盖写法
    check("不含递归强删（Remove-Item -Recurse / rm -rf / del /s）",
          not re.search(r"Remove-Item[^\r\n]*-Recurse", text)
          and "rm -rf" not in text and "del /s" not in text, "")
    check("只做改名备份（Move-Item ... .bak-）", ".bak-$stamp" in text and "Move-Item" in text)
    check("支持 -Repo 灰度参数", re.search(r"\[string\[\]\]\$Repo", text) is not None)
    check("支持 -Rollback 回滚", re.search(r"\[switch\]\$Rollback", text) is not None)
    check("生成的 .cmd 显式带 -DataDir", "-DataDir" in text and "dataArg" in text)
    check("幂等跳过（同内容不重复备份）", "skipped" in text and ("Get-FileSha256" in text or "Get-FileHash" in text))
    check("支持 -HookServiceAccount（钩子运行账户）", re.search(r"\[string\]\$HookServiceAccount", text) is not None)
    check("运行账户授权用 SID（NetworkService=S-1-5-20，避免本地化组名）",
          "S-1-5-20" in text and "icacls.exe" in text)

    lex = Path(tempfile.mkdtemp(prefix="revprop-hook-test-"))
    try:
        repo_a = make_repo(lex / "repos", "hook-test-a")
        repo_b = make_repo(lex / "repos", "hook-test-b")
        repos_root = lex / "repos"

        # 1) DryRun 不改盘
        before = snapshot(lex)
        proc = run_installer("-ReposRoot", str(repos_root), "-DryRun")
        check("DryRun 退出码 2", proc.returncode == 2, proc.returncode)
        check("DryRun 未修改任何文件", snapshot(lex) == before)

        # 2) 灰度只装指定仓
        proc = run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-a",
                             "-DataDir", "D:\\VSAdminData")
        out = (proc.stdout or b"").decode("utf-8", "replace") + (proc.stderr or b"").decode("utf-8", "replace")
        check("灰度安装退出码 0", proc.returncode == 0, out[-400:])
        a_cmd = (repo_a / "hooks" / "pre-revprop-change.cmd")
        b_cmd = (repo_b / "hooks" / "pre-revprop-change.cmd")
        check("目标仓钩子已换成守卫转发", "revprop-guard.ps1" in a_cmd.read_text(encoding="ascii"))
        check("非目标仓钩子保持原样", "revprop-guard.ps1" not in b_cmd.read_text(encoding="ascii"),
              b_cmd.read_text(encoding="ascii")[:80])
        check("目标仓守卫脚本已复制", (repo_a / "hooks" / "revprop-guard.ps1").is_file())
        check("旧钩子已改名备份", any(p.name.startswith("pre-revprop-change.cmd.bak-")
                                 for p in (repo_a / "hooks").iterdir()))
        cmd_text = a_cmd.read_text(encoding="ascii")
        check("转发命令带 -DataDir D:\\VSAdminData", '-DataDir "D:\\VSAdminData"' in cmd_text, cmd_text)
        # 回归：数组元素 'cmd' + $dataArg 少括号时，PowerShell 的逗号优先级会把 -DataDir
        # 拆成独立一行，cmd.exe 以 9009 拒绝所有 svn:log 改写，而安装器自检发现不了。
        cmd_lines = cmd_text.splitlines()
        check("生成的 .cmd 恰好 4 行（转发命令未被换行切断）", len(cmd_lines) == 4, cmd_lines)
        check("转发命令单行同时带 -Action 与 -DataDir",
              len(cmd_lines) > 2 and "-Action" in cmd_lines[2] and "-DataDir" in cmd_lines[2],
              cmd_lines[2] if len(cmd_lines) > 2 else cmd_lines)
        tmpl = repo_a / "hooks" / "pre-revprop-change.tmpl"
        tmpl_baks = [p.name for p in (repo_a / "hooks").iterdir()
                     if p.name.startswith("pre-revprop-change.tmpl.bak-")]
        check("stock .tmpl 模板未被当旧钩子改名", tmpl.is_file() and not tmpl_baks, tmpl_baks)

        # 3) 重跑幂等：不再产生新的 .bak
        baks_before = len(list((repo_a / "hooks").glob("*.bak-*")))
        proc = run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-a",
                             "-DataDir", "D:\\VSAdminData")
        baks_after = len(list((repo_a / "hooks").glob("*.bak-*")))
        out = (proc.stdout or b"").decode("utf-8", "replace")
        check("重跑幂等（.bak 数量不增加）", proc.returncode == 0 and baks_after == baks_before,
              f"{baks_before}->{baks_after} rc={proc.returncode}")

        # 3b) 包更新只换了守卫脚本：应"仅升级守卫"，不再给 .cmd 制造新 .bak
        baks_a = len(list((repo_a / "hooks").glob("*.bak-*")))
        guard_dst = repo_a / "hooks" / "revprop-guard.ps1"
        guard_dst.write_text("# old guard version\r\n", encoding="ascii")
        proc = run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-a",
                             "-DataDir", "D:\\VSAdminData")
        out = (proc.stdout or b"").decode("utf-8", "replace")
        baks_after2 = len(list((repo_a / "hooks").glob("*.bak-*")))
        check("仅升级守卫时不再产生新 .bak", proc.returncode == 0 and baks_after2 == baks_a,
              f"{baks_a}->{baks_after2} rc={proc.returncode}")
        check("仅升级守卫时守卫内容已更新", "revprop-guard" in guard_dst.read_text(encoding="utf-8", errors="replace")
              or "revprop-guard" in out)

        # 4) 未知仓库必须拒绝
        proc = run_installer("-ReposRoot", str(repos_root), "-Repo", "not-exists")
        check("未知仓库被拒绝（退出码 1）", proc.returncode == 1, proc.returncode)

        # 4.5) 钩子运行账户授权：HTTP 部署时钩子以服务账户（NetworkService）运行，
        # 必须能读 worker token、写审计目录，否则 console 授权 fail-closed 拒绝所有人。
        data = lex / "data"
        (data / "logs").mkdir(parents=True, exist_ok=True)
        (data / "quality-worker-token.txt").write_text("test-token\n", encoding="ascii")
        proc = run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-b",
                             "-DataDir", str(data),
                             "-HookServiceAccount", "NT AUTHORITY\\NetworkService")
        out = ((proc.stdout or b"") + (proc.stderr or b"")).decode("utf-8", "replace")
        check("安装器接受 -HookServiceAccount 并授权成功",
              proc.returncode == 0 and "NetworkService" in out, out[-400:])
        token_acl = (subprocess.run(["icacls", str(data / "quality-worker-token.txt")],
                                    capture_output=True).stdout or b"").decode("mbcs", "replace")
        check("worker token 已授权给服务账户 SID",
              "S-1-5-20" in token_acl or "NETWORK SERVICE" in token_acl.upper(), token_acl)
        logs_acl = (subprocess.run(["icacls", str(data / "logs")],
                                   capture_output=True).stdout or b"").decode("mbcs", "replace")
        check("审计目录已授权给服务账户 SID",
              "S-1-5-20" in logs_acl or "NETWORK SERVICE" in logs_acl.upper(), logs_acl)

        # 5) 回滚还原旧钩子
        proc = run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-a", "-Rollback")
        out = (proc.stdout or b"").decode("utf-8", "replace") + (proc.stderr or b"").decode("utf-8", "replace")
        restored = a_cmd.read_text(encoding="ascii") if a_cmd.exists() else ""
        check("回滚退出码 0", proc.returncode == 0, out[-400:])
        check("回滚后旧钩子内容还原", "revprop-guard.ps1" not in restored and restored.strip() != "",
              restored[:120])
        check("回滚保留现场（.rolledback-* / .bak-*）",
              any(p.name.startswith("pre-revprop-change.cmd.rolledback-")
                  for p in (repo_a / "hooks").iterdir()))

        # 5b) 原本无钩子的仓：回滚后应回到「无钩子」状态
        repo_c = make_repo(lex / "repos", "hook-test-c", legacy_hook="")
        proc = run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-c",
                             "-DataDir", "D:\\VSAdminData")
        installed_c = (repo_c / "hooks" / "pre-revprop-change.cmd").is_file()
        proc2 = run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-c", "-Rollback")
        left = (repo_c / "hooks" / "pre-revprop-change.cmd").exists()
        check("无旧钩子仓：安装成功且回滚后不残留活动钩子",
              installed_c and not left, f"installed={installed_c} left={left}")

        # 5c) 多旧钩子（.cmd + .bat）仓：回滚必须整批还原，不能只还原其中一个
        repo_d = make_repo(lex / "repos", "hook-test-d")
        (repo_d / "hooks" / "pre-revprop-change.bat").write_text("@echo off\r\nexit /b 0\r\n", encoding="ascii")
        run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-d", "-DataDir", "D:\\VSAdminData")
        proc = run_installer("-ReposRoot", str(repos_root), "-Repo", "hook-test-d", "-Rollback")
        d_cmd = repo_d / "hooks" / "pre-revprop-change.cmd"
        d_bat = repo_d / "hooks" / "pre-revprop-change.bat"
        check("多旧钩子仓回滚整批还原 .cmd + .bat",
              proc.returncode == 0 and d_cmd.is_file() and d_bat.is_file()
              and "revprop-guard.ps1" not in d_cmd.read_text(encoding="ascii"),
              f"rc={proc.returncode} cmd={d_cmd.exists()} bat={d_bat.exists()}")

        # 6) 回滚后再全量安装：两个仓都应装上
        proc = run_installer("-ReposRoot", str(repos_root), "-DataDir", "D:\\VSAdminData")
        check("全量安装退出码 0", proc.returncode == 0, proc.returncode)
        check("全量后两个仓都有守卫",
              "revprop-guard.ps1" in a_cmd.read_text(encoding="ascii")
              and "revprop-guard.ps1" in b_cmd.read_text(encoding="ascii"))
    finally:
        shutil.rmtree(lex, ignore_errors=True)

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
