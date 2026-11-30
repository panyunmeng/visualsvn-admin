"""rc23 提交前置拦截回归：策略判定表、warn/block、fail-open、真实 SVN 钩子集成。

单测用 `-Evaluate` 纯判定（不调 svnlook）；集成段在验收机创建临时 SVN 仓库，
装薄 wrapper 后真实 commit，验证退出码/中文原因/pre-revprop-change 审计。

Run:  python tests\\test_precommit_guard.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECKS: list[tuple[str, bool, str]] = []
POWERSHELL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                          "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
SVN_BIN = r"C:\Program Files\VisualSVN Server\bin"
PYTHON = sys.executable
WORK = Path(tempfile.mkdtemp(prefix="vsadmin-precommit-"))


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def setup_hooks() -> Path:
    hooks = WORK / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    for source, target in (
        (ROOT / "tools" / "precommit-guard.ps1", "precommit-guard.ps1"),
        (ROOT / "backend" / "precommit_message.py", "precommit_message.py"),
        (ROOT / "backend" / "commit_quality.py", "commit_quality.py"),
    ):
        shutil.copy2(source, hooks / target)
    policy = json.loads((ROOT / "deploy" / "precommit-policy.sample.json").read_text(encoding="utf-8"))
    policy["python"] = PYTHON
    policy["message_cli"] = str(hooks / "precommit_message.py")
    (hooks / "precommit-policy.json").write_text(json.dumps(policy), encoding="utf-8")
    return hooks


def run_guard(hooks: Path, data_dir: Path, message: str, files: list[dict],
              repo: str = "audit-lab", mode: str | None = None,
              policy_path: str | None = None, extra: list[str] | None = None) -> subprocess.CompletedProcess:
    args = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(hooks / "precommit-guard.ps1"), "-Evaluate",
            "-ChangedFiles", json.dumps(files, ensure_ascii=False),
            "-RepoName", repo, "-DataDir", str(data_dir)]
    args += ["-PolicyPath", policy_path or str(hooks / "precommit-policy.json")]
    if message is None:
        msg_file = data_dir / ("empty-msg-%d.txt" % len(CHECKS))
        msg_file.parent.mkdir(parents=True, exist_ok=True)
        msg_file.write_text("", encoding="utf-8")
        args += ["-MessageFile", str(msg_file)]
    else:
        args += ["-Message", message]
    if mode:
        args += ["-Mode", mode]
    if extra:
        args += extra
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120)


def audit_lines(data_dir: Path) -> list[dict]:
    path = data_dir / "logs" / "precommit-audit.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def test_policy_table() -> None:
    hooks = setup_hooks()
    data = WORK / "data-unit"
    good = "修复 GDJ206 轨道锯电机堵转误报，版本号 R1.2"
    rows = [
        ("合格消息放行", good, [], "audit-lab", "block", 0),
        ("空消息 block 拒绝", None, [], "audit-lab", "block", 1),
        ("空泛消息 block 拒绝", "提交程序", [], "audit-lab", "block", 1),
        ("纯数字 block 拒绝", "123456", [], "audit-lab", "block", 1),
        ("占位词 block 拒绝", "TODO", [], "audit-lab", "block", 1),
        ("合格消息 + 正常文件", good, [{"path": "/1.立项/需求.md", "size": 2048}],
         "audit-lab", "block", 0),
        ("禁止扩展名 block 拒绝", good, [{"path": "/logs/x.log", "size": 10}],
         "audit-lab", "block", 1),
        ("大文件 60MB block 拒绝", good, [{"path": "/bin/a.hex", "size": 60 * 1048576}],
         "26218_product", "block", 1),
        ("25MB 文件仅警告放行", good, [{"path": "/2.硬件设计/a.pdf", "size": 25 * 1048576}],
         "26218_product", "warn", 0),
        ("禁止路径 __pycache__ block 拒绝", good,
         [{"path": "/__pycache__/x.pyc", "size": 10}], "code-repo", "block", 1),
        ("代码仓禁止 /Release/", good, [{"path": "/Release/app.bin", "size": 10}],
         "code-repo", "block", 1),
        ("产品仓允许 bin/ 下的 hex", good, [{"path": "/bin/app.hex", "size": 10}],
         "26218_product", "block", 0),
        ("warn 模式空消息放行", None, [], "audit-lab", "warn", 0),
    ]
    for name, message, files, repo, mode, expected in rows:
        proc = run_guard(hooks, data, message, files, repo=repo, mode=mode)
        check("策略判定：" + name, proc.returncode == expected,
              f"exit={proc.returncode} stderr={proc.stderr[-200:]}")
    # fail-open：坏策略 → 放行 + 审计 fail-open
    bad_policy = WORK / "bad-policy.json"
    bad_policy.write_text("{ not-json", encoding="utf-8")
    proc = run_guard(hooks, data, None, [], policy_path=str(bad_policy), mode="block")
    check("坏策略 fail-open 放行", proc.returncode == 0, proc.returncode)
    events = audit_lines(data)
    actions = [item.get("action") for item in events]
    check("审计 JSONL 记录 pass/warn/block/fail-open",
          {"pass", "warn", "block", "fail-open"} <= set(actions),
          sorted(set(actions)))
    check("审计含规则与模式字段",
          any(item.get("violations") and item.get("mode") for item in events), events[-1:])


def test_real_hook() -> None:
    svnadmin = os.path.join(SVN_BIN, "svnadmin.exe")
    svn = os.path.join(SVN_BIN, "svn.exe")
    if not (os.path.exists(svnadmin) and os.path.exists(svn)):
        check("真实 SVN 钩子集成（工具缺失，SKIP）", True, "svnadmin/svn 不存在")
        return
    setup_hooks()
    data = WORK / "data-real"
    repos_root = WORK / "repos"
    repo = repos_root / "hooktest"
    repo.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([svnadmin, "create", str(repo)], check=True, capture_output=True)
    installer = ROOT / "deploy" / "install-precommit-hook.ps1"
    install = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
                              "-File", str(installer), "-ReposRoot", str(repos_root),
                              "-Repos", "hooktest", "-Mode", "block", "-DataDir", str(data),
                              "-PackageRoot", str(ROOT), "-PythonPath", PYTHON],
                             capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=180)
    check("安装器：装到测试仓并自检", install.returncode == 0,
          (install.stderr or install.stdout)[-300:])
    wrapper = repo / "hooks" / "pre-commit.cmd"
    check("安装器：生成 pre-commit.cmd wrapper",
          wrapper.exists() and "precommit-guard.ps1" in wrapper.read_text(encoding="utf-8",
                                                                          errors="replace"),
          wrapper.exists())
    url = repo.resolve().as_uri()
    wc = WORK / "wc"
    subprocess.run([svn, "checkout", "--no-auth-cache", url, str(wc)], check=True,
                   capture_output=True)
    (wc / "normal.txt").write_text("normal", encoding="utf-8")
    proc = subprocess.run([svn, "add", str(wc / "normal.txt")], capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    # 好提交通过
    proc = subprocess.run([svn, "commit", "--no-auth-cache", "-m",
                           "修复 GDJ206 轨道锯电机堵转误报，版本号 R1.2", str(wc)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    check("真实钩子：合格提交通过", proc.returncode == 0,
          (proc.stderr or proc.stdout)[-300:])
    # 过短消息被拒（空消息在 svn 客户端侧可能先被拒，策略表已覆盖空消息）
    (wc / "second.txt").write_text("second", encoding="utf-8")
    subprocess.run([svn, "add", str(wc / "second.txt")], capture_output=True)
    proc = subprocess.run([svn, "commit", "--no-auth-cache", "--encoding", "UTF-8", "-m", "a",
                           str(wc)], capture_output=True, text=True, encoding="utf-8",
                          errors="replace")
    check("真实钩子：过短消息被拦截", proc.returncode != 0,
          (proc.stderr or proc.stdout)[-300:])
    check("真实钩子：中文拦截原因可读",
          ("提交被拦截" in (proc.stderr or "")) or ("提交被拦截" in (proc.stdout or "")),
          (proc.stderr or proc.stdout)[-300:])
    # 大文件被拒（51MB）
    big = wc / "big.bin"
    big.write_bytes(b"\0" * (51 * 1048576))
    subprocess.run([svn, "add", str(big)], capture_output=True)
    proc = subprocess.run([svn, "commit", "--no-auth-cache", "-m",
                           "新增 51MB 测试二进制文件，说明用途", str(wc)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    check("真实钩子：超大文件被拦截", proc.returncode != 0,
          (proc.stderr or proc.stdout)[-300:])
    big.unlink()
    # 正常文件恢复后提交通过（去掉空/大文件 pending 状态）
    subprocess.run([svn, "revert", "--no-auth-cache", "-R", str(wc)], capture_output=True)
    (wc / "third.txt").write_text("third", encoding="utf-8")
    subprocess.run([svn, "add", str(wc / "third.txt")], capture_output=True)
    proc = subprocess.run([svn, "commit", "--no-auth-cache", "-m",
                           "新增 third.txt：验证正常文件仍可提交", str(wc)],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    check("真实钩子：正常文件通过", proc.returncode == 0,
          (proc.stderr or proc.stdout)[-300:])
    events = audit_lines(data)
    check("真实钩子：审计记录 block/warn/pass",
          {"block", "pass"} <= {item.get("action") for item in events},
          sorted({item.get("action") for item in events}))


def test_revprop_hook() -> None:
    svnadmin = os.path.join(SVN_BIN, "svnadmin.exe")
    svn = os.path.join(SVN_BIN, "svn.exe")
    installer = ROOT / "deploy" / "install-revprop-hook.ps1"
    if not (os.path.exists(svnadmin) and os.path.exists(svn)):
        check("pre-revprop-change 集成（工具缺失，SKIP）", True, "svn 工具不存在")
        return
    data = WORK / "data-revprop"
    repos_root = WORK / "revprop-repos"
    repos_root.mkdir(parents=True, exist_ok=True)
    repo = repos_root / "revproptest"
    subprocess.run([svnadmin, "create", str(repo)], check=True, capture_output=True)
    proc = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
                           "-File", str(installer), "-ReposRoot", str(repos_root),
                           "-DataDir", str(data), "-ConsoleUrl", "http://127.0.0.1:9",
                           "-AuthMode", "local", "-AdminGroup", "Users"],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    check("pre-revprop-change 安装脚本通过", proc.returncode == 0,
          (proc.stderr or proc.stdout)[-300:])
    url = repo.resolve().as_uri()
    wc = WORK / "wc-revprop"
    subprocess.run([svn, "checkout", "--no-auth-cache", url, str(wc)], check=True,
                   capture_output=True)
    (wc / "a.txt").write_text("a", encoding="utf-8")
    subprocess.run([svn, "add", str(wc / "a.txt")], capture_output=True)
    commit = subprocess.run([svn, "commit", "--no-auth-cache", "-m",
                             "第一次提交，来自26xxx仓库，版本号Rxxx", str(wc)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace")
    check("revprop 测试仓首次提交成功", commit.returncode == 0,
          (commit.stderr or commit.stdout)[-200:])
    enum = os.environ.copy()
    enum["VSVSN_REVPROP_AUDIT_LOG"] = str(data / "logs" / "revprop-audit.log")
    proc = subprocess.run([svn, "propset", "--revprop", "-r", "1",
                           "svn:log", "补写提交说明：来自 26218 仓库，版本号 R1.3",
                           url, "--no-auth-cache"],
                          capture_output=True, text=True, encoding="utf-8",
                          errors="replace", env=enum)
    check("pre-revprop-change：允许管理员改写 svn:log", proc.returncode == 0,
          (proc.stderr or proc.stdout)[-300:])
    log_path = data / "logs" / "revprop-audit.log"
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    check("pre-revprop-change：改写留审计",
          "svn:log" in text and "revproptest" in text and "svn:log" in text, text[-300:])


def main() -> int:
    try:
        test_policy_table()
        test_real_hook()
        test_revprop_hook()
    finally:
        shutil.rmtree(WORK, ignore_errors=True)
    failed = [name for name, ok, _detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS  " if ok else "FAIL  ") + name +
              (("  [" + str(detail)[:260] + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
