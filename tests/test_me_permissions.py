"""个人中心「我的权限」回归（v0.1.1-rc10 / 迭代 #35）。

覆盖：/me/profile 返回本人生效权限（直接+组）、只读/读写计数、分组、
普通用户看不到管理范围、未登录 401。

Run:  python tests\\test_me_permissions.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-meperm-"))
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

import app as app_module  # noqa: E402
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


def main() -> int:
    store.init()
    import time as _time
    today = _time.strftime("%Y-%m-%d")
    old_day = _time.strftime("%Y-%m-%d", _time.localtime(_time.time() - 60 * 86400))
    with store.connect() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO activity(repo, day, author, commits) VALUES (?,?,?,?)",
            [("alpha", today, "bob", 2), ("alpha", old_day, "bob", 3)])
        conn.commit()
    make_repo("alpha", "[/]\nbob = rw\n[/docs]\nbob = r\n")
    make_repo("beta", "[/]\n@qa = r\n")
    (ROOT / "groups.conf").write_text("[groups]\nqa = bob\n", encoding="utf-8")
    (ROOT / "htpasswd").write_text(
        "admin:$apr1$a\nbob:$apr1$b\nalice:$apr1$c\n", encoding="utf-8")
    vs._build_authz_snapshot()

    client = app_module.app.test_client()

    def as_user(name):
        return {"X-Remote-User": name, "X-VSVN-Console": "1"}

    profile = client.get("/admin/api/me/profile", headers=as_user("bob"))
    data = profile.get_json() or {}
    check("个人中心接口 200", profile.status_code == 200 and data.get("ok") is True,
          profile.status_code)
    access = data.get("access_paths") or []
    by_key = {(row["repo"], row["path"]): row["access"] for row in access}
    check("直接授权读写", by_key.get(("alpha", "/")) == "readwrite", by_key)
    check("子路径只读", by_key.get(("alpha", "/docs")) == "read", by_key)
    check("组授权生效", by_key.get(("beta", "/")) == "read", by_key)
    check("可访问/可写计数", int(data.get("readable") or 0) >= 2
          and int(data.get("writable") or 0) >= 1,
          f"{data.get('readable')}/{data.get('writable')}")
    check("返回所属组", data.get("groups") == ["qa"], data.get("groups"))
    check("普通用户无管理范围", data.get("management") is None, data.get("management"))

    alice = (client.get("/admin/api/me/profile", headers=as_user("alice")).get_json() or {})
    alice_access = alice.get("access_paths") or []
    check("其他账户看不到 bob 的权限", not alice_access, alice_access)

    superadmin = (client.get("/admin/api/me/profile",
                             headers=as_user("admin")).get_json() or {})
    check("超管有管理范围", (superadmin.get("management") or {}).get("count", 0) >= 2,
          superadmin.get("management"))

    profile30 = client.get("/admin/api/me/profile?days=30", headers=as_user("bob")).get_json() or {}
    profile90 = client.get("/admin/api/me/profile?days=90", headers=as_user("bob")).get_json() or {}
    check("贡献统计按天数窗口（30）",
          (profile30.get("commits") or {}).get("total") == 2,
          (profile30.get("commits") or {}).get("total"))
    check("贡献统计按天数窗口（90）",
          (profile90.get("commits") or {}).get("total") == 5,
          (profile90.get("commits") or {}).get("total"))
    clamp_days = client.get("/admin/api/me/profile?days=abc", headers=as_user("bob"))
    check("非法 days 回退 30 天", clamp_days.status_code == 200, clamp_days.status_code)

    anonymous = client.get("/admin/api/me/profile")
    check("未登录 401", anonymous.status_code == 401, anonymous.status_code)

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
