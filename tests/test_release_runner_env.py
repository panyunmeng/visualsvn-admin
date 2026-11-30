"""发布门槛脚本必须自己提供 backend/vendor，不依赖外部包装的 PYTHONPATH。

背景（为什么值得一条测试）：rc30 门槛在验收机 SYSTEM 计划任务下 21/70 套件通过，
所有 import app 的测试集体报 `ModuleNotFoundError: No module named 'werkzeug'`。
根因不是产品缺陷，而是门槛脚本只把环境原样透传给子进程——子测试能找到 flask/
werkzeug 全靠 `C:\\Windows\\Temp\\run-gate-rc30.cmd` 里那行 `set PYTHONPATH`；
rc29 的门槛包装有这行，rc30 重建包装时丢了，于是 49 个套件秒失败，看起来像
大面积产品回归。

生产由 backend/run.py 把 backend/vendor 插到 sys.path 最前，门槛脚本必须同样
自足，否则「换一台机器/重建一次包装」就会把环境问题误报成产品缺陷。

Run: python tests/test_release_runner_env.py
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
VENDOR = ROOT / "backend" / "vendor"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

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


def load_runner():
    spec = importlib.util.spec_from_file_location(
        "release_checks_under_test", TESTS / "run_release_checks.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> int:
    module = load_runner()

    check("backend/vendor 随仓库存在", VENDOR.is_dir(), str(VENDOR))
    check("门槛脚本把 vendor 插到 sys.path 最前",
          sys.path and Path(sys.path[0]).resolve() == VENDOR.resolve(),
          f"sys.path[0]={sys.path[0] if sys.path else '<empty>'}")

    # 反证的核心：外部没有任何 PYTHONPATH 时，_child_env() 仍必须给出 vendor。
    saved = os.environ.pop("PYTHONPATH", None)
    try:
        env = module._child_env()
    finally:
        if saved is not None:
            os.environ["PYTHONPATH"] = saved

    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    check("无外部 PYTHONPATH 时 _child_env() 仍带 vendor",
          bool(parts) and Path(parts[0]).resolve() == VENDOR.resolve(),
          f"PYTHONPATH={env.get('PYTHONPATH')!r}")
    check("_child_env() 保持 UTF-8 子进程输出", env.get("PYTHONIOENCODING") == "utf-8")

    # 用户已有 PYTHONPATH 必须保留在后（vendor 优先，但不丢弃别人的路径）。
    os.environ["PYTHONPATH"] = r"C:\sentinel-path"
    try:
        env2 = module._child_env()
    finally:
        if saved is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = saved
    parts2 = env2.get("PYTHONPATH", "").split(os.pathsep)
    check("_child_env() 保留既有 PYTHONPATH 且排在 vendor 之后",
          parts2[-1] == r"C:\sentinel-path"
          and Path(parts2[0]).resolve() == VENDOR.resolve(),
          f"PYTHONPATH={parts2}")

    # run_one 必须真的把 _child_env() 交给子进程（而不是只定义不接线）。
    captured: dict = {}
    real_run = module.subprocess.run

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        captured["cwd"] = kwargs.get("cwd")

        class _Done:
            returncode = 0
            stdout = b"PASS fake"
            stderr = b""
        return _Done()

    module.subprocess.run = fake_run
    try:
        module.run_one("假套件", "test_config_prefix.py")
    finally:
        module.subprocess.run = real_run
    passed_env = captured.get("env") or {}
    passed_parts = [p for p in passed_env.get("PYTHONPATH", "").split(os.pathsep) if p]
    check("run_one 把 vendor 传给子进程",
          bool(passed_parts) and Path(passed_parts[0]).resolve() == VENDOR.resolve(),
          f"PYTHONPATH={passed_env.get('PYTHONPATH')!r}")
    check("run_one 子进程 cwd 是仓库根",
          Path(captured.get("cwd", "")).resolve() == ROOT.resolve(),
          f"cwd={captured.get('cwd')}")

    # 端到端：在仓库外的临时目录起一个真实的子 Python，用 _child_env() 解析依赖。
    # 断言模块文件真的来自 backend/vendor（即使这台机器另有全局安装，vendor 优先）。
    #
    # 对照必须显式清掉 PYTHONPATH：本测试自己被 run_release_checks 启动时环境里
    # 已经带着 vendor（那正是被测行为），原样继承会把「清空后找不到依赖」的对照
    # 变成假阳性——rc30 首跑就因此在验收机上误报过一条。
    with tempfile.TemporaryDirectory() as tmp:
        probe = ("import werkzeug, flask, sys;"
                 "print(werkzeug.__file__);"
                 "print(flask.__file__)")
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        proc = subprocess.run([sys.executable, "-c", probe], cwd=tmp,
                              capture_output=True, timeout=120, env=clean_env)
        lines = (proc.stdout or b"").decode("utf-8", "replace").splitlines()
        check("对照：清空 PYTHONPATH 后仓库外子进程不再从 vendor 取依赖",
              proc.returncode != 0 or not lines
              or not Path(lines[0]).resolve().is_relative_to(VENDOR.resolve()),
              f"returncode={proc.returncode} lines={lines[:2]} 说明：本机全局装了依赖，"
              "此时只能退化为「不来自 vendor」这一弱断言")

        proc = subprocess.run([sys.executable, "-c", probe], cwd=tmp,
                              capture_output=True, timeout=120, env=module._child_env())
        lines = (proc.stdout or b"").decode("utf-8", "replace").splitlines()
        ok = (proc.returncode == 0 and len(lines) >= 2
              and Path(lines[0]).resolve().is_relative_to(VENDOR.resolve())
              and Path(lines[1]).resolve().is_relative_to(VENDOR.resolve()))
        check("_child_env() 让仓库外子进程从 backend/vendor 解析 flask/werkzeug", ok,
              f"returncode={proc.returncode} lines={lines[:2]} err="
              f"{(proc.stderr or b'')[-300:]!r}")

    total = checks
    if failures:
        print(f"\n{len(failures)}/{total} FAILED: {', '.join(failures)}")
        return 1
    print(f"\n{total}/{total} passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
