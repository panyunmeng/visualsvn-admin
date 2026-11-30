"""authz 快照自死锁回归（v0.1.1-rc12 / 迭代 #55）。

背景：`authz_snapshot()` 持有 `_AUTHZ_SNAPSHOT_LOCK` 时调用
`_build_authz_snapshot()`，后者又调用 `set_authz_snapshot()` 获取同一把锁；
快照为空或过期时（例如进程刚启动、首个请求先于后台索引）会自死锁，
表现为个人中心/权限页请求一直挂起。

本测试在**不预热快照**的情况下直接调用 `authz_snapshot()`，并用超时保护，
确保修复后不会再挂起。

Run:  python tests\\test_authz_snapshot_deadlock.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-authzlock-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import store  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def make_repo(name: str, authz: str) -> None:
    folder = ROOT / name / "conf"
    folder.mkdir(parents=True, exist_ok=True)
    (ROOT / name / "format").write_text("5\n", encoding="ascii")
    (folder / "VisualSVN-SvnAuthz.ini").write_text(authz, encoding="utf-8")


def call_with_timeout(fn, timeout: float = 10.0):
    result = {}

    def target():
        try:
            result["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        return None, "timeout"
    return result.get("value"), result.get("error")


def main() -> int:
    store.init()
    make_repo("alpha", "[/]\nbob = rw\n")
    make_repo("beta", "[/]\n@group1 = r\n")

    # 模拟进程刚启动：快照为空
    vs._AUTHZ_SNAPSHOT = {"at": 0.0, "sections": {}}
    snap, error = call_with_timeout(vs.authz_snapshot, 10)
    check("空快照首次调用不挂起", error is None and isinstance(snap, dict), error or "timeout")
    check("快照包含仓库", bool(snap) and "alpha" in (snap.get("sections") or {}),
          (snap or {}).get("sections"))

    # 模拟快照过期
    vs._AUTHZ_SNAPSHOT = {"at": 1.0, "sections": {}}
    snap2, error2 = call_with_timeout(vs.authz_snapshot, 10)
    check("过期快照重建不挂起", error2 is None and isinstance(snap2, dict),
          error2 or "timeout")
    sections = (snap2 or {}).get("sections") or {}
    check("重建后的 authz 内容正确", sections.get("alpha", {}).get("/", {}).get("bob") == "rw",
          sections.get("alpha"))

    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + str(detail) + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    sys.exit(code)
