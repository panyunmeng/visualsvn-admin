"""仓库钩子健康检查回归（rc41）。

事实：钩子已是关键依赖（作者改自己日志依赖 pre-revprop-change；提交卫生依赖 pre-commit），
批量安装只覆盖当时已有仓库，新建仓库靠 rc40 自动装。这个检查面用于发现"漏装/旧版守卫"。

覆盖：
1) 完整且守卫为当前版 → ok；
2) 缺 revprop 钩子 → missing；
3) 钩子在但守卫缺版本标记 → outdated；
4) 缺 precommit guard → outdated；
5) 汇总计数与仓库过滤（非仓库目录被跳过）；
6) app.py 已接线（静态断言）。
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import hook_health  # noqa: E402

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


CURRENT_GUARD = "# guard\nparam([string]$AllowAuthorSelf = 'true')\nfunction Get-RevisionAuthor { }\n"
OLD_GUARD = "# old guard\nparam()\n"


def make_repo(root: Path, name: str, *, precommit: bool = True, revprop: bool = True,
              guard: str | None = CURRENT_GUARD, precommit_guard: bool = True) -> Path:
    repo = root / name
    hooks = repo / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    (repo / "format").write_text("5\n", encoding="ascii")
    if precommit:
        (hooks / "pre-commit.cmd").write_text("@echo off\r\n", encoding="ascii")
    if precommit_guard:
        (hooks / "precommit-guard.ps1").write_text("# guard\n", encoding="utf-8")
    if revprop:
        (hooks / "pre-revprop-change.cmd").write_text("@echo off\r\n", encoding="ascii")
    if guard is not None:
        (hooks / "revprop-guard.ps1").write_text(guard, encoding="utf-8")
    return repo


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="hook-health-") as tmp:
        root = Path(tmp)
        make_repo(root, "repo-ok")
        make_repo(root, "repo-missing-revprop", revprop=False, guard=None)
        make_repo(root, "repo-old-guard", guard=OLD_GUARD)
        make_repo(root, "repo-no-precommit-guard", precommit_guard=False)
        # 非仓库目录（无 format）
        (root / "not-a-repo" / "hooks").mkdir(parents=True)
        (root / "not-a-repo" / "hooks" / "pre-commit.cmd").write_text("x", encoding="ascii")

        result = hook_health.scan(root)
        by_name = {item["repo"]: item for item in result["repos"]}
        check("扫描跳过非仓库目录", "not-a-repo" not in by_name, list(by_name))
        check("完整仓库判定 ok", by_name["repo-ok"]["status"] == "ok", by_name.get("repo-ok"))
        check("缺 revprop 钩子判定 missing", by_name["repo-missing-revprop"]["status"] == "missing",
              by_name.get("repo-missing-revprop"))
        check("旧版守卫判定 outdated", by_name["repo-old-guard"]["status"] == "outdated",
              by_name.get("repo-old-guard"))
        check("precommit guard 不在仓内不影响判定（guard 在数据目录）",
              by_name["repo-no-precommit-guard"]["status"] == "ok",
              by_name.get("repo-no-precommit-guard"))
        summary = result["summary"]
        check("汇总计数正确（total=4 / ok=2）", summary["total"] == 4 and summary["ok"] == 2, summary)
        check("missing/outdated 分项计入", summary["missing"] == 1 and summary["outdated"] == 1, summary)

        single = hook_health.inspect_repo(root / "repo-ok")
        check("单仓检查含 guard_current 标记", single["guard_current"] is True and single["missing"] == [], single)

    app_src = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    check("app.py 已接线钩子健康检查", "hook_health" in app_src and "/admin/api/system/hooks" in app_src)
    check("app.py 提供单仓补装入口", "/admin/api/system/hooks/install" in app_src)
    installer = (ROOT / "deploy" / "install-precommit-hook.ps1").read_text(encoding="utf-8-sig")
    check("precommit 安装器内容相同则跳过（不产生 .bak 垃圾）", "已是最新，跳过" in installer)
    check("precommit 安装器支持批量 -All", "[switch]$All" in installer)
    repo_hooks_src = (ROOT / "backend" / "repo_hooks.py").read_text(encoding="utf-8")
    check("批量补装实现存在（批量脚本 + 超时）",
          "install_all_hooks" in repo_hooks_src and "HOOK_BATCH_SCRIPTS" in repo_hooks_src)
    check("app.py 提供批量补装接口", "/admin/api/system/hooks/install-all" in app_src)

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
