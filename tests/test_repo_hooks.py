"""新建仓库自动装钩子的回归（rc40）。

生产实测（2026-11-26）：批量装过钩子之后，通过控制台新建的仓库没有
pre-revprop-change 钩子，作者本人改自己的日志被 E175008 拒绝。本测试守住：
1) 建仓后确实调用两个安装脚本（precommit + revprop），参数指向该仓库；
2) 脚本缺失/失败/异常都不抛出（建仓不能因钩子失败而回滚）；
3) 参数用列表传（无 shell 注入），timeout 有传。
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import repo_hooks  # noqa: E402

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


class FakeProc:
    def __init__(self, rc: int = 0, stderr: str = "") -> None:
        self.returncode = rc
        self.stderr = stderr
        self.stdout = ""


def main() -> int:
    import tempfile
    deploy = Path(tempfile.mkdtemp(prefix="repo-hooks-"))
    try:
        calls: list[list[str]] = []

        def fake_runner(args, **kwargs):
            calls.append(list(args))
            assert kwargs.get("timeout"), "必须设置 timeout"
            return FakeProc(0)

        (deploy / "install-precommit-hook.ps1").write_text("# stub", encoding="utf-8")
        (deploy / "install-revprop-hook.ps1").write_text("# stub", encoding="utf-8")
        results = repo_hooks.install_repo_hooks(
            "demo-repo", deploy_dir=str(deploy), repos_root=r"D:\SVNRepo",
            data_dir=r"D:\VSAdminData", runner=fake_runner)
        check("调用两个钩子安装脚本", len(calls) == 2, len(calls))
        check("precommit 用 -Repos 指定仓库",
              any("install-precommit-hook.ps1" in " ".join(c) and "demo-repo" in c for c in calls), calls)
        check("revprop 用 -Repo 指定仓库",
              any("install-revprop-hook.ps1" in " ".join(c) and "demo-repo" in c for c in calls), calls)
        check("所有调用都走 powershell -File（列表传参）",
              all(c[0].lower().endswith("powershell.exe") and "-File" in c for c in calls), calls)
        check("结果两条且都成功", len(results) == 2 and all(r.get("returncode") == 0 for r in results), results)

        # 脚本缺失：跳过而不是报错
        empty = Path(tempfile.mkdtemp(prefix="repo-hooks-empty-"))
        try:
            res = repo_hooks.install_repo_hooks("x", deploy_dir=str(empty),
                                                repos_root="r", data_dir="d", runner=fake_runner)
            check("脚本缺失时跳过且不抛异常", len(res) == 2 and all(r.get("skipped") for r in res), res)
        finally:
            import shutil
            shutil.rmtree(empty, ignore_errors=True)

        # 非零返回：记 warning 但不抛
        def failing_runner(args, **kwargs):
            return FakeProc(2, "boom")

        logs: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record):
                logs.append(record.getMessage())

        logger = logging.getLogger("repo-hooks-test")
        logger.addHandler(Capture())
        logger.setLevel(logging.WARNING)
        res = repo_hooks.install_repo_hooks("x", deploy_dir=str(deploy), repos_root="r",
                                            data_dir="d", runner=failing_runner, logger=logger)
        check("脚本失败只记 warning 不抛异常",
              len(res) == 2 and all(r.get("returncode") == 2 for r in res) and len(logs) == 2, (res, logs))

        # 异常：也不能影响建仓
        def raising_runner(args, **kwargs):
            raise OSError("powershell missing")

        res = repo_hooks.install_repo_hooks("x", deploy_dir=str(deploy), repos_root="r",
                                            data_dir="d", runner=raising_runner, logger=logger)
        check("runner 抛异常时被吞掉并存 error", len(res) == 2 and all(r.get("error") for r in res), res)

        # 静态：create_repo 流程确实调用了它
        app_src = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
        check("建仓接口调用 repo_hooks.install_repo_hooks",
              "install_repo_hooks(" in app_src and "repo_hooks" in app_src)
    finally:
        import shutil
        shutil.rmtree(deploy, ignore_errors=True)

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
