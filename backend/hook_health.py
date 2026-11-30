"""仓库钩子健康检查。

事实依据（2026-11-26 生产）：钩子已从"可选增强"变成关键依赖——
作者本人改自己日志依赖 pre-revprop-change（守卫按 SVN 用户名查控制台），
提交卫生依赖 pre-commit；批量安装只覆盖当时的仓库，新建仓库靠 rc40 自动装。
因此需要一个可查询的健康面：哪些仓库缺钩子、守卫脚本是否还是旧版（不允许作者自改），
供控制台页面与巡检脚本判断"要不要补装"。

判定口径：
* ``ok``：pre-commit 与 pre-revprop-change 均存在，且 revprop-guard.ps1 含当前版本标记；
* ``outdated``：钩子文件在，但守卫是旧版（缺 ``AllowAuthorSelf`` 标记）或 precommit 守卫缺失；
* ``missing``：缺 pre-revprop-change 或 pre-commit 任一；
* 无 ``format`` 文件的目录不算仓库，跳过。
"""

from __future__ import annotations

import os
from pathlib import Path

# 当前守卫脚本必须包含的版本标记（rc34 起加入的作者自改支持）
GUARD_MARKERS = ("AllowAuthorSelf", "Get-RevisionAuthor")


def _is_repo(path: Path) -> bool:
    return (path / "format").is_file()


def _guard_current(guard_path: Path) -> bool:
    try:
        text = guard_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return all(marker in text for marker in GUARD_MARKERS)


def inspect_repo(repo_path: Path) -> dict:
    """检查单个仓库的钩子状态。

    判据（2026-11-27 生产实测校正）：
    * pre-commit 的 guard 与策略放在数据目录（D:\\VSAdminData\\hooks），仓库里只有
      ``pre-commit.cmd`` 薄 wrapper，因此**不能**要求仓内存在 precommit-guard.ps1；
    * pre-revprop-change 的 guard 是仓内 ``revprop-guard.ps1``，且旧版守卫（rc34 前）没有
      ``AllowAuthorSelf``，会导致作者本人改自己日志被拒——这个才是真正的"陈旧"。
    """
    hooks = repo_path / "hooks"
    pre_commit = hooks / "pre-commit.cmd"
    revprop_cmd = hooks / "pre-revprop-change.cmd"
    guard = hooks / "revprop-guard.ps1"
    missing: list[str] = []
    if not pre_commit.is_file():
        missing.append("pre-commit")
    if not revprop_cmd.is_file():
        missing.append("pre-revprop-change")
    if revprop_cmd.is_file() and not guard.is_file():
        missing.append("revprop-guard")
    guard_current = guard.is_file() and _guard_current(guard)
    if missing:
        status = "missing"
    elif not guard_current:
        status = "outdated"
    else:
        status = "ok"
    return {
        "repo": repo_path.name,
        "status": status,
        "guard_current": bool(guard_current),
        "missing": missing,
    }


def scan(repos_root: str | os.PathLike[str]) -> dict:
    """扫描仓库根，返回汇总与逐仓库状态。"""
    root = Path(repos_root)
    repos: list[dict] = []
    if root.is_dir():
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or not _is_repo(child):
                continue
            repos.append(inspect_repo(child))
    summary = {"total": len(repos), "ok": 0, "outdated": 0, "missing": 0}
    for item in repos:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    return {"summary": summary, "repos": repos}
