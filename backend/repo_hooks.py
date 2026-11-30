"""新建仓库后自动安装钩子（pre-commit / pre-revprop-change）。

为什么要有这一步：批量钩子安装只覆盖"当时已存在"的仓库；之后通过控制台新建的仓库
没有钩子，作者本人在网页或 TortoiseSVN 里都改不了自己的日志（2026-11-26 生产实测：
新建测试仓 propset svn:log 被 E175008 拒绝，因为没有 pre-revprop-change 钩子）。

设计约束：
* 建仓是用户操作，钩子装失败不能回滚建仓，也不能让请求失败 → 失败只记 warning；
* 钩子脚本可能在非 Windows / 测试环境不存在 → 跳过缺失脚本，不报错；
* 通过参数注入 runner，便于单测不真正启动 PowerShell。
"""

from __future__ import annotations

import logging
import os
import subprocess  # noqa: S404 - 只调用仓库自带的 .ps1，参数用列表传，无 shell
from typing import Callable

POWERSHELL = "powershell.exe"

# (脚本名, 额外参数构造器)；revprop 安装器用 -Repo，precommit 安装器用 -Repos
HOOK_SCRIPTS = (
    ("install-precommit-hook.ps1", lambda repo, repos, data: ["-ReposRoot", repos, "-Repos", repo, "-DataDir", data]),
    ("install-revprop-hook.ps1", lambda repo, repos, data: ["-ReposRoot", repos, "-Repo", repo, "-DataDir", data]),
)


# (脚本名, 批量参数构造器)：revprop 安装器不带 -Repo 即处理全部仓库；precommit 需要 -All
HOOK_BATCH_SCRIPTS = (
    ("install-revprop-hook.ps1", lambda repos, data: ["-ReposRoot", repos, "-DataDir", data]),
    ("install-precommit-hook.ps1", lambda repos, data: ["-ReposRoot", repos, "-All",
                                                       "-Mode", "warn", "-DataDir", data]),
)


def install_all_hooks(
    *,
    deploy_dir: str,
    repos_root: str,
    data_dir: str,
    runner: Callable[..., "subprocess.CompletedProcess"] = subprocess.run,
    logger: logging.Logger | None = None,
    timeout: int = 900,
) -> list[dict]:
    """批量补装/升级全部仓库的钩子（幂等：安装器内容相同会跳过）。

    为什么要批量入口：健康检查会暴露"漏装/旧版守卫"，逐个仓库点补装不现实；
    批量脚本本身幂等（wrapper 相同跳过、守卫同版本跳过），失败也不影响控制台。
    """
    log = logger or logging.getLogger(__name__)
    results: list[dict] = []
    for script_name, build_args in HOOK_BATCH_SCRIPTS:
        script = os.path.join(deploy_dir, script_name)
        if not os.path.isfile(script):
            log.warning("batch hook script missing, skip: %s", script)
            results.append({"script": script_name, "skipped": True, "returncode": None})
            continue
        args = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", script, *build_args(repos_root, data_dir)]
        try:
            proc = runner(args, capture_output=True, text=True, timeout=timeout)
            rc = int(getattr(proc, "returncode", 1) or 0)
            out_tail = ((getattr(proc, "stdout", "") or "").strip()[-400:])
            if rc != 0:
                log.warning("batch hook install failed: %s rc=%s", script_name, rc)
            results.append({"script": script_name, "returncode": rc, "skipped": False,
                            "output_tail": out_tail})
        except Exception as exc:
            log.warning("batch hook install error: %s err=%s", script_name, exc)
            results.append({"script": script_name, "error": str(exc), "skipped": False})
    return results


def install_repo_hooks(
    repo: str,
    *,
    deploy_dir: str,
    repos_root: str,
    data_dir: str,
    runner: Callable[..., "subprocess.CompletedProcess"] = subprocess.run,
    logger: logging.Logger | None = None,
    timeout: int = 180,
) -> list[dict]:
    """给单个仓库装钩子，返回每个脚本的结果（供日志/测试）。"""
    log = logger or logging.getLogger(__name__)
    results: list[dict] = []
    for script_name, build_args in HOOK_SCRIPTS:
        script = os.path.join(deploy_dir, script_name)
        if not os.path.isfile(script):
            log.warning("repo hook script missing, skip: %s", script)
            results.append({"script": script_name, "skipped": True, "returncode": None})
            continue
        args = [POWERSHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", script, *build_args(repo, repos_root, data_dir)]
        try:
            proc = runner(args, capture_output=True, text=True, timeout=timeout)
            rc = int(getattr(proc, "returncode", 1) or 0)
            if rc != 0:
                stderr = (getattr(proc, "stderr", "") or "").strip()[-300:]
                log.warning("repo hook install failed: %s repo=%s rc=%s stderr=%s",
                            script_name, repo, rc, stderr)
            results.append({"script": script_name, "returncode": rc, "skipped": False})
        except Exception as exc:  # 钩子是增强项，任何异常都不能影响建仓
            log.warning("repo hook install error: %s repo=%s err=%s", script_name, repo, exc)
            results.append({"script": script_name, "error": str(exc), "skipped": False})
    return results
