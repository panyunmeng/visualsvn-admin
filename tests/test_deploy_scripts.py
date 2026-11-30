"""部署脚本的结构守卫：Python 解释器必须是「先解析、后调用」。

背景（为什么值得一条测试）：宿主机只有 Python 3.14，验收机/生产是 3.12。
出包与校验脚本曾把 `C:\\Program Files\\Python312\\python.exe` 直接写进调用里，
在宿主机上会把一个本来完整的包判成「Python 语法可编译」失败并以非零退出，
让人以为包坏了。这类问题不靠跑一次发现不了，因为出包与校验本来就在不同机器上跑，
所以把「必须先 Test-Path 再调用」固化成结构断言。

Run: python tests/test_deploy_scripts.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

failures: list[str] = []
checks = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global checks
    checks += 1
    if ok:
        print(f"PASS {name}")
    else:
        print(f"FAIL {name} {detail}")
        failures.append(name)


def read(name: str) -> str:
    return (DEPLOY / name).read_text(encoding="utf-8-sig")


    cfg = read_text(ROOT / "tools" / "configure-quality-llm.ps1")
    check("configure-quality-llm.ps1 自检支持 JSON 数组响应（review 不再误报）",
          "startArr" in cfg and "LastIndexOf(']')" in cfg and "-Raw" in cfg and "0 条意见" in cfg)

def main() -> int:
    for name in ("package-release.ps1", "verify-release.ps1"):
        text = read(name)
        guard = "Test-Path -LiteralPath $Python" in text or "Test-Path $Python" in text
        check(f"{name} 会先判断解释器是否存在", guard)
        has_312 = "C:\\Program Files\\Python312\\python.exe" in text
        has_314 = "C:\\Program Files\\Python314\\python.exe" in text
        check(f"{name} 的回落候选含 312 与 314", has_312 and has_314,
              f"312={has_312} 314={has_314}")
        if guard:
            first_guard = min(
                [i for i in (text.find("Test-Path -LiteralPath $Python"), text.find("Test-Path $Python")) if i >= 0]
            )
            call_sites = [i for i in (text.find("& $Python"), text.find("& $python")) if i >= 0]
            check(f"{name} 的调用点都在解析之后",
                  all(first_guard < site for site in call_sites),
                  f"guard@{first_guard} calls={call_sites}")

    # 配置脚本：必须 UTF-8 BOM、param 块可解析、含 0/2/1 三档退出码；
    # 仓库内任何 .json 若含 api_key 字段直接失败（密钥只允许存在本机数据目录）。
    cfg_script = ROOT / "tools" / "configure-quality-llm.ps1"
    check("configure-quality-llm.ps1 存在", cfg_script.is_file())
    if cfg_script.is_file():
        raw = cfg_script.read_bytes()
        check("configure-quality-llm.ps1 带 UTF-8 BOM",
              raw.startswith(b"\xef\xbb\xbf"), raw[:3])
        body = raw.decode("utf-8-sig")
        check("configure-quality-llm.ps1 有 param 块",
              body.lstrip().startswith("#") and "param(" in body and "[CmdletBinding()]" in body)
        for code in ("exit 0", "exit 2", "exit 1"):
            check(f"configure-quality-llm.ps1 含 {code}", code in body)

    # svn:log 改写钩子：BOM + param + 守卫 4 种模拟行为 + 审计日志不含密钥
    guard_script = ROOT / "deploy" / "revprop-guard.ps1"
    hook_installer = ROOT / "deploy" / "install-revprop-hook.ps1"
    for script, label in ((guard_script, "revprop-guard.ps1"),
                          (hook_installer, "install-revprop-hook.ps1")):
        check(f"{label} 存在", script.is_file())
        if not script.is_file():
            continue
        raw = script.read_bytes()
        check(f"{label} 带 UTF-8 BOM", raw.startswith(b"\xef\xbb\xbf"), raw[:3])
        body = raw.decode("utf-8-sig")
        check(f"{label} 含 param 与 exit", "param(" in body and "exit " in body)

    if guard_script.is_file():
        import subprocess as _subprocess
        import tempfile as _tempfile
        log_path = _tempfile.mktemp(suffix="-revprop-audit.log")
        env = dict(os.environ, VSVSN_REVPROP_AUDIT_LOG=log_path)
        cases = [
            (["-Simulate", "-SimulateMember", "yes", "-PropName", "svn:log"], 0,
             "合法 svn:log + 管理员放行"),
            (["-Simulate", "-SimulateMember", "no", "-PropName", "svn:log"], 1,
             "非管理员拒绝"),
            (["-Simulate", "-SimulateMember", "yes", "-PropName", "svn:author"], 1,
             "非 svn:log 拒绝"),
            (["-Simulate", "-SimulateMember", "yes", "-PropName", "svn:log",
              "-MaxNewLogBytes", "-1"], 1, "异常/超限拒绝"),
        ]
        for args, expect, label in cases:
            proc = _subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-ExecutionPolicy", "Bypass", "-File", str(guard_script)] + args,
                capture_output=True, timeout=120, env=env)
            check(f"revprop-guard：{label}", proc.returncode == expect,
                  f"exit={proc.returncode} err={(proc.stderr or b'')[:120]}")
        audit_text = ""
        try:
            audit_text = Path(log_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        check("revprop-guard 写入审计日志",
              "new_log_sha256" in audit_text and "actor" in audit_text,
              audit_text[:120])
        check("revprop 审计日志不含密钥字段", "api_key" not in audit_text)
        try:
            os.remove(log_path)
        except OSError:
            pass

    secret_hits = []
    for path in ROOT.rglob("*.json"):
        if any(part in ("node_modules", "__pycache__", ".git") for part in path.parts):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if "\"api_key\"" in text:
            secret_hits.append(str(path.relative_to(ROOT)))
    check("仓库内 JSON 不含 api_key 字段（密钥不进 git）", not secret_hits, secret_hits[:5])

    # install.ps1 跑在生产机上，生产是装机版 3.12：默认值必须保留 312，
    # 不能因为宿主机是 314 就把这里的默认值一起改掉。
    installer = read("install.ps1")
    head = "\n".join(installer.splitlines()[:40])
    check("install.ps1 默认解释器仍是 Python312", "Python312" in head)
    check("install.ps1 未被写入宿主机的 314 路径", "Python314" not in installer)

    # 硬约束 #2：Windows PowerShell 5.1 会把无 BOM 的 UTF-8 当 ANSI 读，
    # 中文注释里的引号会吞掉语法，整个脚本直接解析失败。edit 类工具重写文件
    # 时最容易丢掉 BOM，所以对每个脚本都断言一次。
    for path in sorted(list(DEPLOY.glob("*.ps1")) + list((ROOT / "tools").glob("*.ps1"))):
        raw = path.read_bytes()
        has_bom = raw.startswith(b"\xef\xbb\xbf")
        check(f"{path.name} 带 UTF-8 BOM", has_bom)
    print(f"\n{checks - len(failures)}/{checks} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
