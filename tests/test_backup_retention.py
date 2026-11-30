"""安装备份保留策略回归（rc44）。

事实：每次 install 在 D:\\VSAdminBackup 建一个 <yyyyMMdd-HHmmss> 目录（admin.db 副本等），
生产机上已累积 20 份；无上限时随每次安装持续增长，是 VM/生产 C: 盘的固定膨胀源。

覆盖：
1) 只处理时间戳命名的目录，其他文件/目录不动；
2) 保留最近 N 份（按目录名时间戳排序），其余清理；
3) DryRun 不动文件；
4) 清理走隔离目录（测试强制关掉回收站工具），不直接永久删除；
5) 门槛脚本引用（gate-on-vm.ps1 里能识别 prune-backups.ps1，便于维护任务复用）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRUNE = ROOT / "tools" / "prune-backups.ps1"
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


def run_prune(root: Path, keep: int, dry_run: bool = False) -> subprocess.CompletedProcess:
    cmd = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PRUNE),
        "-BackupRoot", str(root), "-Keep", str(keep),
    ]
    if dry_run:
        cmd.append("-DryRun")
    env = dict(os.environ)
    env["RECYCLE_TOOL"] = r"Z:\no-such-recycle.ps1"  # 强制走隔离目录，避免进宿主回收站
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=180, env=env, stdin=subprocess.DEVNULL)


def make_backups(base: Path) -> Path:
    root = base / "backup"
    root.mkdir(parents=True, exist_ok=True)
    for stamp in ("20260101-010101", "20260102-010101", "20260103-010101"):
        d = root / stamp
        d.mkdir()
        (d / "admin.db").write_bytes(b"x" * 2048)
    # 非备份命名：不能被处理
    (root / "notes.txt").write_text("keep me", encoding="utf-8")
    (root / "not-a-backup").mkdir()
    return root


def main() -> int:
    check("prune-backups.ps1 存在", PRUNE.is_file())
    gate = GATE.read_text(encoding="utf-8-sig") if GATE.is_file() else ""
    check("门槛脚本可复用备份保留策略（引用 prune-backups）", "prune-backups" in gate)

    with tempfile.TemporaryDirectory(prefix="prune-backups-") as tmp:
        base = Path(tmp)
        root = make_backups(base)

        proc = run_prune(root, keep=2, dry_run=True)
        dirs = sorted(p.name for p in root.iterdir() if p.is_dir())
        check("DryRun 退出码 0", proc.returncode == 0, (proc.stdout or "")[-300:])
        check("DryRun 不删除任何备份", "20260101-010101" in dirs and len(dirs) == 4, dirs)

        proc = run_prune(root, keep=2)
        dirs = sorted(p.name for p in root.iterdir() if p.is_dir())
        check("保留最近 2 份（20260102/03）", proc.returncode == 0 and "20260101-010101" not in dirs
              and "20260102-010101" in dirs and "20260103-010101" in dirs, dirs)
        check("非备份命名目录/文件不受影响",
              (root / "not-a-backup").is_dir() and (root / "notes.txt").is_file())
        check("最旧备份已移出原目录", not (root / "20260101-010101").exists())

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
