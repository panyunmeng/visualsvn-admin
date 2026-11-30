"""日志改写留痕清理脚本回归（rc55）。

事实：log_rewrites 会随改日志缓慢增长，清理是维护写操作（不能进只读巡检）。
覆盖：
1) 旧记录被删、保留期内记录保留；
2) DryRun 不删；
3) 表不存在（未升级库）直接成功退出；
4) 安装器已注册每周清理任务（静态）。
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "prune-log-rewrites.ps1"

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


def run_prune(data_dir: Path, dry: bool = False) -> subprocess.CompletedProcess:
    cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT),
           "-DataDir", str(data_dir), "-Python", sys.executable, "-KeepDays", "180"]
    if dry:
        cmd.append("-DryRun")
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=120, stdin=subprocess.DEVNULL)


def make_db(data_dir: Path, with_table: bool = True) -> sqlite3.Connection:
    conn = sqlite3.connect(data_dir / "admin.db")
    if with_table:
        conn.execute("""CREATE TABLE log_rewrites (
            id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, repo TEXT NOT NULL,
            revision INTEGER NOT NULL, actor TEXT NOT NULL, authz TEXT NOT NULL,
            old_log TEXT NOT NULL, new_log TEXT NOT NULL, old_sha256 TEXT, new_sha256 TEXT,
            truncated INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'hook')""")
        conn.execute("INSERT INTO log_rewrites (at,repo,revision,actor,authz,old_log,new_log) "
                     "VALUES ('2020-01-01T00:00:00','old',1,'a','admin','x','y')")
        conn.execute("INSERT INTO log_rewrites (at,repo,revision,actor,authz,old_log,new_log) "
                     "VALUES ('2999-01-01T00:00:00','new',1,'a','admin','x','y')")
        conn.commit()
    return conn


def count(conn: sqlite3.Connection) -> int:
    return conn.execute("select count(*) from log_rewrites").fetchone()[0]


def main() -> int:
    install_src = (ROOT / "deploy" / "install.ps1").read_text(encoding="utf-8-sig")
    check("安装器注册每周清理任务",
          "VisualSVN Admin Console LogRewrite Prune" in install_src
          and "prune-log-rewrites.ps1" in install_src)

    with tempfile.TemporaryDirectory(prefix="prune-lr-") as tmp:
        base = Path(tmp)

        conn = make_db(base)
        proc = run_prune(base)
        left = count(conn)
        conn.close()
        check("正常清理删除旧记录并保留新记录", proc.returncode == 0 and left == 1,
              (proc.stdout or "")[-300:])

        base2 = base / "dry"
        base2.mkdir()
        conn2 = make_db(base2)
        proc2 = run_prune(base2, dry=True)
        left2 = count(conn2)
        conn2.close()
        check("DryRun 不删除", proc2.returncode == 0 and left2 == 2 and "DRYRUN" in (proc2.stdout or ""),
              (proc2.stdout or "")[-300:])

        base3 = base / "empty"
        base3.mkdir()
        conn3 = make_db(base3, with_table=False)
        conn3.close()
        proc3 = run_prune(base3)
        check("表不存在时成功退出（兼容旧库）", proc3.returncode == 0 and "SKIP" in (proc3.stdout or ""),
              (proc3.stdout or "")[-300:])

        base4 = base / "missing"
        base4.mkdir()
        proc4 = run_prune(base4)
        check("缺 admin.db 时跳过而不报错", proc4.returncode == 0 and "SKIP" in (proc4.stdout or ""),
              (proc4.stdout or "")[-200:])

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
