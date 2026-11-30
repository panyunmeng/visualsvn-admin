r"""Recycle-bin moves must work when data and repositories are on different drives.

Production keeps repositories on D:\SVNRepo and the data directory on C:, so
os.rename() raises WinError 17. `_move_tree` falls back to copy + forced remove
(read-only SVN files included).

Run: python tests\\test_recycle_move.py
"""
from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="vsadmin-recycle-")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))
os.environ["VSVSN_ADMIN_DATA"] = os.path.join(ROOT, "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = os.path.join(ROOT, "_backup_db")
os.makedirs(os.path.join(ROOT, "_backup_db"), exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = os.path.join(ROOT, "repos")

import store  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


try:
    src = os.path.join(ROOT, "repos", "repoX")
    os.makedirs(os.path.join(src, "db", "revs", "0"))
    for rel in ("format", os.path.join("db", "format"), os.path.join("db", "revs", "0", "0")):
        path = os.path.join(src, rel)
        with open(path, "w", encoding="ascii") as fh:
            fh.write("5\n")
        os.chmod(path, stat.S_IREAD)

    dst = os.path.join(ROOT, "data", "recycle", "rid1")
    real_rename = os.rename
    try:
        def cross_device(*_args, **_kwargs):
            raise OSError(18, "The system cannot move the file to a different disk drive")

        store.os.rename = cross_device
        store._move_tree(src, dst)
    finally:
        store.os.rename = real_rename

    check("跨盘移动：目标存在", os.path.isdir(dst))
    check("跨盘移动：格式文件已复制", os.path.isfile(os.path.join(dst, "format")))
    check("跨盘移动：源目录已清理", not os.path.exists(src))
    check("跨盘移动：只读文件可读", os.path.isfile(os.path.join(dst, "db", "revs", "0", "0")))

    # Same-volume path still uses rename and also works.
    src2 = os.path.join(ROOT, "repos", "repoY")
    os.makedirs(os.path.join(src2, "db"))
    with open(os.path.join(src2, "format"), "w", encoding="ascii") as fh:
        fh.write("5\n")
    dst2 = os.path.join(ROOT, "data", "recycle", "rid2")
    store._move_tree(src2, dst2)
    check("同盘移动正常", os.path.isfile(os.path.join(dst2, "format")) and not os.path.exists(src2))

    # If source cleanup fails after a successful copy, keep the complete copy
    # (and the source) instead of deleting the only good data.
    src3 = os.path.join(ROOT, "repos", "repoZ")
    os.makedirs(os.path.join(src3, "db"))
    with open(os.path.join(src3, "format"), "w", encoding="ascii") as fh:
        fh.write("5\n")
    dst3 = os.path.join(ROOT, "data", "recycle", "rid3")
    real_rmtree = store._rmtree_force

    def failing_rmtree(path):
        if path == src3:
            raise RuntimeError("cannot delete source")
        real_rmtree(path)

    try:
        store.os.rename = cross_device
        store._rmtree_force = failing_rmtree
        store._move_tree(src3, dst3)
    finally:
        store.os.rename = real_rename
        store._rmtree_force = real_rmtree
    check("清理源失败时保留完整副本", os.path.isfile(os.path.join(dst3, "format")))
    check("清理源失败时不丢源", os.path.isdir(src3))
finally:
    for base, _dirs, files in os.walk(ROOT):
        for name in files:
            try:
                os.chmod(os.path.join(base, name), stat.S_IWRITE)
            except OSError:
                pass
    shutil.rmtree(ROOT, ignore_errors=True)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)
