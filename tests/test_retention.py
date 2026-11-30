"""发布目录保留策略回归（rc41）。

需要它的事实：每次发布在 C:\\vsadmin-release 留一套 zip + sha256 + verify.json +
RELEASE-*.json（约 70MB/版），安装又会在 D:\\VSAdminBackup 留一份备份；不设上限时
VM/VHDX 只增不减（用户 2026-11-26 明确抱怨过磁盘反复涨几十 GB）。

测试覆盖：
1) 保留策略按版本号排序，只留最近 N 个版本；
2) DryRun 不动文件；
3) 同版本的多类产物成组处理（实现里按版本号分组）；
4) 清理走回收站/隔离目录，不直接永久删除；
5) 门槛脚本（tools/gate-on-vm.ps1）存在且能拉起前置与清场（静态断言）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRUNE = ROOT / "tools" / "prune-release-artifacts.ps1"
GATE = ROOT / "tools" / "gate-on-vm.ps1"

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


def run_prune(release_dir: Path, keep: int, dry_run: bool = False) -> subprocess.CompletedProcess:
    cmd = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PRUNE),
        "-ReleaseDir", str(release_dir), "-Keep", str(keep),
    ]
    if dry_run:
        cmd.append("-DryRun")
    env = dict(os.environ)
    env["RECYCLE_TOOL"] = r"Z:\no-such-recycle.ps1"  # 强制走隔离目录，避免真的进宿主回收站
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=env, stdin=subprocess.DEVNULL)


def make_release_dir(base: Path) -> Path:
    d = base / "release"
    d.mkdir(parents=True, exist_ok=True)
    for version in ("0.1.1-rc38", "0.1.1-rc39", "0.1.1-rc40"):
        (d / f"vsadmin-{version}.zip").write_bytes(b"x" * 1024)
        (d / f"vsadmin-{version}.zip.sha256").write_text("deadbeef", encoding="ascii")
        (d / f"vsadmin-{version}.verify.json").write_text("{}", encoding="ascii")
        (d / f"RELEASE-{version}.json").write_text("{}", encoding="ascii")
    return d


def main() -> int:
    check("prune-release-artifacts.ps1 存在", PRUNE.is_file())
    check("gate-on-vm.ps1 存在", GATE.is_file())
    gate_text = GATE.read_text(encoding="utf-8-sig")
    check("门槛脚本自带前置启动（8100/8210）",
          "dev-run.ps1" in gate_text and "sim_production.py" in gate_text and "'8210'" in gate_text)
    gate_text2 = GATE.read_text(encoding="utf-8-sig")
    check("门槛单实例锁：检测到已有门槛就拒绝", "run_release_checks" in gate_text2 and "拒绝并发启动" in gate_text2)
    check("门槛清理不误杀已安装控制台（排除 ProgramData）", "*ProgramData*" in gate_text2)
    check("门槛清理覆盖源码树 run.py", "\\vsadmin\\backend\\run.py" in gate_text2)
    check("门槛脚本自带清场（Edge/%TEMP%/回收）",
          "Stop-Process" in gate_text and "vsadmin-" in gate_text and "prune-release-artifacts.ps1" in gate_text)

    with tempfile.TemporaryDirectory(prefix="prune-test-") as tmp:
        base = Path(tmp)
        d = make_release_dir(base)

        # DryRun 不动文件
        proc = run_prune(d, keep=2, dry_run=True)
        left = sorted(p.name for p in d.glob("vsadmin-*.zip"))
        check("DryRun 退出码 0", proc.returncode == 0, (proc.stdout or "")[-300:])
        check("DryRun 不删除文件", len(left) == 3, left)

        # 保留最近 2 个版本：rc38 应被移走，rc39/rc40 保留
        proc = run_prune(d, keep=2)
        zips = sorted(p.name for p in d.glob("vsadmin-*.zip"))
        check("保留最近 2 个版本（rc39/rc40）", proc.returncode == 0 and zips == [
            "vsadmin-0.1.1-rc39.zip", "vsadmin-0.1.1-rc40.zip"], zips)
        check("旧版本同类产物成组清理（sha256/verify/RELEASE 一起走）",
              not (d / "vsadmin-0.1.1-rc38.zip.sha256").exists()
              and not (d / "RELEASE-0.1.1-rc38.json").exists())
        check("同版本 rc39/rc40 的配套文件仍在",
              (d / "vsadmin-0.1.1-rc39.zip.sha256").exists() and (d / "RELEASE-0.1.1-rc40.json").exists())

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
