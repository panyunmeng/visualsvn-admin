"""权限变更订阅回归（v0.1.1-rc8 / 迭代 #14）。

覆盖：订阅/取消/幂等、路径前缀匹配、授权变更触发站内通知、取消后不再通知、
非法仓库 404、路径归一化。

Run:  python tests\\test_access_subscriptions.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-subs-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}),
    encoding="utf-8")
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
    make_repo("alpha", "[/]\n[/src]\nalice = r\n")
    (ROOT / "groups.conf").write_text("[groups]\ngroup1 = bob\n", encoding="utf-8")
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nbob:$apr1$y\nalice:$apr1$z\nnewuser:$apr1$w\n",
                                   encoding="utf-8")
    vs._build_authz_snapshot()

    client = app_module.app.test_client()
    headers = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}

    def put(payload):
        return client.put("/admin/api/me/subscriptions", json=payload, headers=headers)

    def get():
        return client.get("/admin/api/me/subscriptions", headers=headers)

    def notices():
        items = store.list_notices("admin", 50)
        return items

    # ---- 订阅 / 列表 / 幂等 -------------------------------------------
    resp = put({"repo": "alpha", "path": "/src"})
    payload = resp.get_json() or {}
    check("订阅接口 200", resp.status_code == 200 and payload.get("ok") is True, resp.status_code)
    items = (get().get_json() or {}).get("items") or []
    check("订阅列表包含订阅", any(i["repo"] == "alpha" and i["path"] == "/src" for i in items), items)
    check("路径归一化（/src/ -> /src）",
          store.normalize_subscription_path("/src/") == "/src"
          and store.normalize_subscription_path("src") == "/src", "")
    put({"repo": "alpha", "path": "/src"})
    items = (get().get_json() or {}).get("items") or []
    check("重复订阅幂等（仍 1 条）", len(items) == 1, items)
    bad = put({"repo": "nope", "path": "/"})
    check("不存在的仓库 404", bad.status_code == 404, bad.status_code)

    # ---- 路径前缀匹配 -------------------------------------------------
    check("订阅 /src 命中 /src/x", store.access_subscribers("alpha", "/src/x") == ["admin"],
          store.access_subscribers("alpha", "/src/x"))
    check("订阅 /src 不命中 /other",
          store.access_subscribers("alpha", "/other") == [], store.access_subscribers("alpha", "/other"))

    # ---- 授权变更触发通知 ---------------------------------------------
    before = len(notices())
    app_module._apply_rule_action("alice", {"repo": "alpha", "path": "/src"},
                                  "transfer", "newuser", "test transfer", None)
    after_items = notices()
    check("授权变更触发订阅通知", len(after_items) > before, f"{before}->{len(after_items)}")
    check("通知包含仓库与变更说明",
          any("alpha" in (n.get("title") or "") and "权限变更" in (n.get("title") or "")
              for n in after_items),
          [(n.get("title"), n.get("body")) for n in after_items[:2]])

    # ---- 取消订阅后不再通知 -------------------------------------------
    put({"repo": "alpha", "path": "/src", "enabled": False})
    check("取消订阅后列表为空", not ((get().get_json() or {}).get("items") or []),
          (get().get_json() or {}).get("items"))
    count_after_unsub = len(notices())
    vs.write_authz("alpha", "[/]\n[/src]\nalice = r\n")
    vs._build_authz_snapshot()
    app_module._apply_rule_action("alice", {"repo": "alpha", "path": "/src"},
                                  "transfer", "newuser", "test again", None)
    check("取消订阅后不再产生通知", len(notices()) == count_after_unsub,
          f"{count_after_unsub}->{len(notices())}")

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
