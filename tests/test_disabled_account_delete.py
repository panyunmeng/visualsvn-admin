"""v84 账户删除修复的集成回归测试。

修复前的 bug：账号“停用”后已经不在 htpasswd 里，再点删除会报“账号不存在”，
停用行永远留在存档里。这里用隔离实验室（源码控制台 + 临时数据目录）验证：

1. 停用 → 删除：204/200 成功，存档里不再有该账号；
2. 正常删除（未停用）仍进入存档（可恢复），没有把普通删除改坏；
3. 恢复后再次删除仍可成功。

Run:  python tests\\test_disabled_account_delete.py
Exit: 0 = 全过，1 = 有失败，2 = 实验室起不来。
"""
from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from uxlab import Lab  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def api(lab, method: str, path: str, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(lab.base + path, data=data, method=method)
    req.add_header("X-Remote-User", lab.user)
    req.add_header("X-VSVN-Console", "1")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            body = resp.read().decode("utf-8") or "{}"
            return resp.status, json.loads(body)
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", "replace")
        try:
            return err.code, json.loads(body)
        except Exception:
            return err.code, {"raw": body[:300]}


def archived_names(lab) -> list[str]:
    status, data = api(lab, "GET", "/admin/api/accounts/archived")
    if status != 200:
        return []
    return [str(item.get("username") or "") for item in (data.get("items") or [])]


def main() -> int:
    lab = Lab("acct-del")
    try:
        try:
            lab.start()
        except Exception as exc:
            print(f"实验室启动失败：{exc}")
            return 2

        # ---- 停用后删除（修复点） ----------------------------------------
        status, data = api(lab, "POST", "/admin/api/users",
                           {"username": "ux-del-disabled", "password": "Test#123456"})
        check("创建测试账号", status == 200 and data.get("ok") is True, f"{status} {data}")
        status, data = api(lab, "POST", "/admin/api/users/ux-del-disabled/disable",
                           {"reason": "regression test"})
        check("停用测试账号", status == 200 and data.get("ok") is True, f"{status} {data}")
        check("停用后账号进入存档", "ux-del-disabled" in archived_names(lab), archived_names(lab))
        status, data = api(lab, "DELETE", "/admin/api/users/ux-del-disabled")
        check("已停用账号可以删除（不再报账号不存在）",
              status == 200 and data.get("ok") is True, f"{status} {data}")
        check("删除后存档记录被清除",
              "ux-del-disabled" not in archived_names(lab), archived_names(lab))

        # ---- 正常删除仍进存档、可恢复 ------------------------------------
        status, data = api(lab, "POST", "/admin/api/users",
                           {"username": "ux-del-normal", "password": "Test#123456"})
        check("创建第二个测试账号", status == 200, f"{status} {data}")
        status, data = api(lab, "DELETE", "/admin/api/users/ux-del-normal")
        check("未停用账号删除成功", status == 200 and data.get("ok") is True, f"{status} {data}")
        check("正常删除进入存档（可恢复）", "ux-del-normal" in archived_names(lab), archived_names(lab))
        status, data = api(lab, "POST", "/admin/api/users/ux-del-normal/restore")
        check("存档账号可以恢复", status == 200 and data.get("ok") is True, f"{status} {data}")
        status, data = api(lab, "DELETE", "/admin/api/users/ux-del-normal")
        check("恢复后的账号仍可正常删除", status == 200 and data.get("ok") is True, f"{status} {data}")
        check("再次删除后存档可查", "ux-del-normal" in archived_names(lab), archived_names(lab))
    finally:
        lab.stop()

    failed = [(name, detail) for name, ok, detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + detail + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
