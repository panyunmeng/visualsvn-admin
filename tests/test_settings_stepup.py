"""系统设置二次认证回归：票据签发/校验/过期、密码验证、受限接口 403 与放行。

Run:  python tests\\test_settings_stepup.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-stepup-"))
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
import step_up  # noqa: E402
import store  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def main() -> int:
    store.init()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}

    ticket = step_up.issue("admin", "127.0.0.1", ttl=600)
    check("票据：签发后可验证", step_up.verify(ticket["token"], "admin", "127.0.0.1") is True)
    check("票据：用户名不符被拒", step_up.verify(ticket["token"], "viewer1", "127.0.0.1") is False)
    check("票据：来源 IP 不符被拒", step_up.verify(ticket["token"], "admin", "10.1.2.3") is False)
    check("票据：篡改签名被拒",
          step_up.verify(ticket["token"][:-4] + "0000", "admin", "127.0.0.1") is False)
    check("票据：过期被拒（把时钟拨到票据过期之后）", _expired_rejected(ticket))
    fresh = step_up.issue("admin", "127.0.0.1")
    check("票据：重新签发仍有效", step_up.verify(fresh["token"], "admin", "127.0.0.1") is True)

    client = app_module.app.test_client()
    denied = client.get("/admin/api/settings", headers=admin)
    payload = denied.get_json() or {}
    check("受限接口：没有票据返回 403 且 code=step_up_required",
          denied.status_code == 403 and payload.get("code") == "step_up_required", payload)
    denied_put = client.put("/admin/api/settings", headers=admin, json={"disk_warn_percent": 80})
    check("受限接口：保存同样被拦（403）", denied_put.status_code == 403, denied_put.status_code)
    denied_quality = client.get("/admin/api/system/quality-llm", headers=admin)
    check("受限接口：质量判定设置也被拦（403）", denied_quality.status_code == 403,
          denied_quality.status_code)

    original = vs.verify_password
    vs.verify_password = lambda user, password: password == "correct-pass"
    try:
        wrong = client.post("/admin/api/settings/unlock", headers=admin,
                            json={"password": "bad-pass"})
        check("解锁：密码错误 403", wrong.status_code == 403, wrong.status_code)
        empty = client.post("/admin/api/settings/unlock", headers=admin, json={})
        check("解锁：空密码 403", empty.status_code == 403, empty.status_code)
        ok = client.post("/admin/api/settings/unlock", headers=admin,
                         json={"password": "correct-pass"})
        body = ok.get_json() or {}
        check("解锁：密码正确返回短时票据", ok.status_code == 200 and bool(body.get("token"))
              and int(body.get("ttl_seconds") or 0) > 0, body)
    finally:
        vs.verify_password = original

    token = (ok.get_json() or {}).get("token", "")
    authed = dict(admin)
    authed["X-VSVN-Step-Up"] = token
    allowed = client.get("/admin/api/settings", headers=authed)
    check("受限接口：带票据可读设置", allowed.status_code == 200
          and (allowed.get_json() or {}).get("ok") is True, allowed.status_code)
    allowed_put = client.put("/admin/api/settings", headers=authed,
                             json={"disk_warn_percent": 78})
    check("受限接口：带票据可保存", allowed_put.status_code == 200,
          allowed_put.status_code)
    quality_ok = client.get("/admin/api/system/quality-llm", headers=authed)
    check("受限接口：带票据可读质量判定设置", quality_ok.status_code == 200,
          quality_ok.status_code)

    shutil.rmtree(ROOT, ignore_errors=True)
    failed = [name for name, ok_flag, _ in CHECKS if not ok_flag]
    for name, ok_flag, detail in CHECKS:
        print(("PASS  " if ok_flag else "FAIL  ") + name +
              (("  [" + str(detail)[:260] + "]") if detail and not ok_flag else ""))
    print("\n%d/%d passed" % (len(CHECKS) - len(failed), len(CHECKS)))
    return 1 if failed else 0


def _expired_rejected(ticket: dict) -> bool:
    """把 step_up 的时钟拨到票据过期之后，验证过期判定。"""
    original = step_up.time.time
    step_up.time.time = lambda: ticket["expires_at"] + 5
    try:
        return step_up.verify(ticket["token"], "admin", "127.0.0.1") is False
    finally:
        step_up.time.time = original


if __name__ == "__main__":
    sys.exit(main())
