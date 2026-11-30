"""设置中心回归：阈值/保留的读写、范围与交叉校验、安装信息只读、磁盘告警口径跟随设置。

Run:  python tests\\test_settings_center.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-settings-"))
import os  # noqa: E402

os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT / "_repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
for name in ("_data", "_repos", "_templates"):
    (ROOT / name).mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import settings_center  # noqa: E402
import store  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def expect_error(fn) -> str:
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    return ""


def main() -> int:
    store.init()

    data = settings_center.read_all()
    check("默认值：磁盘 75/85、余量 1GB、备份新鲜 2 天",
          data["fields"]["disk_warn_percent"] == 75
          and data["fields"]["disk_danger_percent"] == 85
          and data["fields"]["disk_floor_gb"] == 1
          and data["fields"]["backup_fresh_days"] == 2, data["fields"])
    check("默认值：完整性 8 天、演练 45 天、通知 90 天、备份 10 份",
          data["fields"]["backup_integrity_days"] == 8
          and data["fields"]["drill_fresh_days"] == 45
          and data["fields"]["notices_keep_days"] == 90
          and data["fields"]["backup_keep_count"] == 10, data["fields"])
    install = data["install"] or {}
    check("安装信息：含数据目录/仓库根与只读原因",
          bool(install.get("data_dir")) and bool(install.get("repos_root"))
          and bool(install.get("readonly_reason")), install)

    saved = settings_center.update({"disk_warn_percent": 70, "disk_danger_percent": 90,
                                    "backup_fresh_days": 3, "notices_keep_days": 120})
    check("保存：新值写进 meta 且读回一致",
          saved["fields"]["disk_warn_percent"] == 70
          and settings_center.get_int("disk_danger_percent") == 90
          and settings_center.get_int("backup_fresh_days") == 3
          and settings_center.get_int("notices_keep_days") == 120, saved["fields"])

    unknown = expect_error(lambda: settings_center.update({"no_such_key": 1}))
    check("校验：未知设置项被拒", "未知" in unknown, unknown)
    out_of_range = expect_error(lambda: settings_center.update({"disk_warn_percent": 100}))
    check("校验：越界给出上下界", "50~99" in out_of_range, out_of_range)
    crossed = expect_error(lambda: settings_center.update(
        {"disk_warn_percent": 95, "disk_danger_percent": 90}))
    check("校验：危险线必须高于提醒线", "危险线" in crossed, crossed)
    empty = expect_error(lambda: settings_center.update({}))
    check("校验：空提交被拒", "没有" in empty, empty)

    warnings = app_module._disk_warnings([
        {"label": "D:", "percent": 72, "total": 100 * 1024 ** 3,
         "free": 28 * 1024 ** 3, "free_text": "28.0 GB"}])
    check("磁盘告警：占用 72% 在提醒线 70% 之上即提醒",
          any(item["level"] == "warn" for item in warnings), warnings)
    settings_center.update({"disk_warn_percent": 80, "disk_danger_percent": 90})
    quiet = app_module._disk_warnings([
        {"label": "D:", "percent": 72, "total": 100 * 1024 ** 3,
         "free": 28 * 1024 ** 3, "free_text": "28.0 GB"}])
    check("磁盘告警：提醒线调高到 80% 后 72% 不再告警", quiet == [], quiet)
    floor = app_module._disk_warnings([
        {"label": "D:", "percent": 10, "total": 100 * 1024 ** 3,
         "free": 512 * 1024 ** 2, "free_text": "0.5 GB"}])
    check("磁盘告警：余量低于硬下限判 danger", any(item["level"] == "danger" for item in floor), floor)

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}
    # 设置中心加了二次认证（rc95）：先按系统登录密码换短时票据，再测读写。
    original_verify = vs.verify_password
    vs.verify_password = lambda user, password: password == "test-pass"
    try:
        ticket = client.post("/admin/api/settings/unlock", headers=admin,
                             json={"password": "test-pass"}).get_json() or {}
    finally:
        vs.verify_password = original_verify
    admin = dict(admin, **{"X-VSVN-Step-Up": ticket.get("token", "")})
    locked = client.get("/admin/api/settings", headers={"X-Remote-User": "admin",
                                                        "X-VSVN-Console": "1"})
    check("API：没有票据桌面设置中心返回 403+step_up_required",
          locked.status_code == 403
          and (locked.get_json() or {}).get("code") == "step_up_required",
          (locked.status_code, locked.get_json()))
    got = client.get("/admin/api/settings", headers=admin)
    check("API：管理员可读设置中心", got.status_code == 200
          and (got.get_json() or {}).get("ok") is True, got.status_code)
    denied = client.get("/admin/api/settings", headers=viewer)
    check("API：普通账户不可读设置中心（403）", denied.status_code == 403, denied.status_code)
    put = client.put("/admin/api/settings", headers=admin,
                     json={"disk_floor_gb": 2, "backup_keep_days": 30})
    check("API：管理员可保存设置", put.status_code == 200
          and (put.get_json() or {}).get("fields", {}).get("disk_floor_gb") == 2, put.status_code)
    bad = client.put("/admin/api/settings", headers=admin, json={"disk_warn_percent": 1})
    check("API：非法值返回 400", bad.status_code == 400, bad.status_code)

    shutil.rmtree(ROOT, ignore_errors=True)
    failed = [name for name, ok, _ in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS  " if ok else "FAIL  ") + name +
              (("  [" + str(detail)[:260] + "]") if detail and not ok else ""))
    print("\n%d/%d passed" % (len(CHECKS) - len(failed), len(CHECKS)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
