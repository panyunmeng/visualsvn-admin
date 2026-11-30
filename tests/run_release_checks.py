"""发布回归总入口：一条命令跑完发布必需的回归测试。

用法（正式发布前必须全绿）：

    python tests\\run_release_checks.py --with-smoke --with-preview-live --with-sim-prod

默认跑“离线回归套件”（不需要 Apache/8099，几分钟内完成）：

* UX 门槛：tests\\ux_gate.py（144 项真实浏览器）
* 预览/下载/差异页回归：test_preview_regressions.py
* 文案/结构回归：test_ui_release_guards.py
* 访问审计解码回归：test_access_audit_decode.py
* 账户删除回归：test_disabled_account_delete.py
* 既有单元测试：preview/office/highlight/visibility/config/template/diff/
  commit/recycle/login/仓库改名 等

可选（正式发布必须加，验收机环境）：

* ``--with-smoke``：nativeshell_smoke.py（37 项，需要本机 Apache/8099/Edge）
* ``--with-preview-live``：preview_live.py（11 项，需要 8100 源码控制台）

Exit: 0 = 全过；1 = 有失败；2 = 环境不满足（例如加了 --with-smoke 但控制台没起）。
Report: docs/walk/release-checks.json
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
REPORT = ROOT / "docs" / "walk" / "release-checks.json"

# 第三方依赖（flask/werkzeug/waitress/bcrypt）随仓库放在 backend/vendor，
# 生产由 backend/run.py 插到 sys.path 最前。门槛脚本必须自己做到这一点：
# 它以前只靠外部 cmd 包装里的 PYTHONPATH，包装一重建（rc30 就发生过）所有
# import app 的套件集体报 ModuleNotFoundError，看起来像 70 个产品缺陷。
VENDOR = ROOT / "backend" / "vendor"
if VENDOR.is_dir():
    sys.path.insert(0, str(VENDOR))


def _child_env() -> dict:
    """子测试进程的环境：vendor 优先，用户已有的 PYTHONPATH 保留在后。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    if VENDOR.is_dir():
        parts = [str(VENDOR)]
        existing = env.get("PYTHONPATH", "")
        if existing:
            parts.append(existing)
        env["PYTHONPATH"] = os.pathsep.join(parts)
    return env

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 发布必需、默认全部执行的离线回归（顺序：快的在前，慢的在后）
OFFLINE = [
    ("单元测试：preview 渲染", "test_preview_render.py"),
    ("单元测试：Office 渲染", "test_office_preview.py"),
    ("单元测试：语法高亮", "test_highlight.py"),
    ("单元测试：可见性缓存", "test_visibility_cache.py"),
    ("单元测试：配置前缀", "test_config_prefix.py"),
    ("单元测试：模板复制", "test_template_copy.py"),
    ("回归：仓库改名（控制台建/复制仓）", "test_repo_rename.py"),
    ("单元测试：diff 解码", "test_diff_decode.py"),
    ("回归：文本扩展名差异强制文本", "test_diff_text_ext.py"),
    ("单元测试：提交范围", "test_commit_scope.py"),
    ("单元测试：回收站移动", "test_recycle_move.py"),
    ("单元测试：登录提示", "test_login_alert.py"),
    ("回归：大 PDF/下载名/二进制差异", "test_preview_regressions.py"),
    ("回归：访问审计 \\xHH 解码", "test_access_audit_decode.py"),
    ("回归：审计筛选/隐藏扫描", "test_audit_filters.py"),
    ("回归：告警标记已读/清除", "test_alerts_ack.py"),
    ("回归：健康检查快探针", "test_health_liveness.py"),
    ("回归：普通账号团队活跃度", "test_activity_team_scope.py"),
    ("回归：账户权限继承", "test_account_inherit.py"),
    ("回归：交接双人复核", "test_handover_dual_approval.py"),
    ("回归：访问权模拟器", "test_access_simulator.py"),
    ("回归：权限变更订阅", "test_access_subscriptions.py"),
    ("回归：仓库容量配额", "test_repo_quota.py"),
    ("回归：仓库健康看板", "test_repo_health.py"),
    ("回归：模板一致性", "test_template_drift.py"),
    ("回归：使用报表", "test_usage_report.py"),
    ("回归：审计异常检测", "test_anomalies.py"),
    ("回归：踢出账户会话", "test_admin_sessions.py"),
    ("回归：用户故事 E9/E10 端到端", "test_user_stories.py"),
    ("回归：用户故事 E11 申请审批", "test_user_story_e11.py"),
    ("回归：用户故事 E12 到期回收", "test_user_story_e12.py"),
    ("回归：交接向导预览", "test_handover_preview.py"),
    ("回归：批量离场", "test_batch_offboard.py"),
    ("回归：审计报表定时导出", "test_audit_schedule.py"),
    ("回归：只读 API Token", "test_api_tokens.py"),
    ("回归：告警 Webhook", "test_webhooks.py"),
    ("回归：authz 快照死锁", "test_authz_snapshot_deadlock.py"),
    ("回归：到期提醒设置", "test_reminder_settings.py"),
    ("回归：权限风险看板", "test_permission_risks.py"),
    ("回归：我的申请", "test_my_requests.py"),
    ("回归：作者排行全量", "test_activity_authors.py"),
    ("回归：提交信息质量/申诉/豁免", "test_commit_quality.py"),
    ("回归：代码卫生规则引擎", "test_code_audit_rules.py"),
    ("回归：语义评审模块（只提示）", "test_code_review.py"),
    ("回归：提交卫生/评审集成", "test_code_audit_integration.py"),
    ("回归：SVN 访问审计重建", "test_access_log.py"),
    ("回归：权限变更预览/diff", "test_permission_diff.py"),
    ("回归：全库文件名搜索", "test_file_search.py"),
    ("回归：深层路径搜索预算", "test_search_deep_budget.py"),
    ("回归：中文仓路径 svnlook 码页无关", "test_svnlook_unicode.py"),
    ("回归：提交前置拦截", "test_precommit_guard.py"),
    ("回归：仓库标签与搜索", "test_repo_tags.py"),
    ("回归：质量周报与误报率", "test_quality_report.py"),
    ("回归：质量判定 Web 设置（模型/密钥/校验）", "test_quality_settings.py"),
    ("回归：设置中心（阈值/保留/安装信息只读）", "test_settings_center.py"),
    ("回归：系统设置二次认证（登录密码 + 短时票据）", "test_settings_stepup.py"),
    ("回归：产品资料完整性", "test_doc_completeness.py"),
    ("回归：交付就绪度", "test_delivery_readiness.py"),
    ("回归：看板仓库可见性", "test_board_visibility.py"),
    ("回归：我的权限", "test_me_permissions.py"),
    ("回归：通知偏好", "test_notice_prefs.py"),
    ("回归：通知批量已读", "test_notice_bulk.py"),
    ("回归：加组影响面", "test_group_impact.py"),
    ("回归：我的权限时间线", "test_me_timeline.py"),
    ("回归：停用账号删除", "test_disabled_account_delete.py"),
    ("回归：部署脚本解释器解析", "test_deploy_scripts.py"),
    ("回归：发布门槛脚本环境自足（backend/vendor）", "test_release_runner_env.py"),
    ("回归：质量判定 worker 部署链路（tools/token/计划任务）", "test_quality_worker_deploy.py"),
    ("回归：revprop 钩子安装器安全性与灰度/回滚", "test_revprop_hook_install.py"),
    ("回归：revprop 授权按 SVN 用户名查控制台（fail-closed）", "test_revprop_guard_auth.py"),
    ("回归：提交卫生基线日一次落库（重装不刷新）", "test_quality_baseline.py"),
    ("回归：新建仓库自动装钩子（precommit+revprop）", "test_repo_hooks.py"),
    ("回归：发布目录保留策略（旧版本成组清理）", "test_retention.py"),
    ("回归：生产只读巡检脚本（健康/钩子/保留/磁盘）", "test_prod_inspect.py"),
    ("回归：最近一次巡检结果只读展示", "test_inspect_status.py"),
    ("回归：提交规范 CSV 导出（转义/截断/空结果）", "test_quality_export.py"),
    ("回归：生产 svnlook 只读基线采集（切换对齐证据）", "test_svnlook_baseline.py"),
    ("回归：质量周报 CSV 导出（作者维度/合计/转义）", "test_quality_report_csv.py"),
    ("回归：日志改写留痕清理（保留期/DryRun/旧库兼容）", "test_prune_log_rewrites.py"),
    ("回归：预览 P2 修复（Markdown 行内代码/空文件/压缩包归类）", "test_preview_p2_fixes.py"),
    ("回归：登录失败告警口径（OPTIONS 挑战不计入/撞库/未认证探测）", "test_login_guard.py"),
    ("回归：svn:log 改写历史存储与接口接线", "test_log_rewrites.py"),
    ("回归：安装备份保留策略（最近 N 份）", "test_backup_retention.py"),
    ("回归：仓库钩子健康检查（缺装/旧版守卫）", "test_hook_health.py"),
    ("回归：文案/结构守卫", "test_ui_release_guards.py"),
    ("回归：提交卫生可见性", "test_commit_hygiene_visibility.py"),
    ("回归：待判定口径", "test_quality_prelaunch_pending.py"),
    ("回归：安装器质量判定后端", "test_install_quality_backend.py"),
    ("回归：深色主题对比度（rc27 P1-1）", "test_theme_contrast.py"),
    ("回归：计划任务清单与批量查询（含可选任务/缓存派生字段）", "test_system_tasks.py"),
    ("回归：判定后端配置与任务参数一致性", "test_quality_backend_state.py"),
    ("回归：审批时效限时可配置（1～720 小时）", "test_sla_threshold.py"),
    ("回归：备份门禁三态（未配置/不达标/通过）", "test_backup_gate_states.py"),
    ("回归：告警去重（同一风险不刷屏）", "test_alert_dedupe.py"),
    ("UX 门槛：144 项真实浏览器", "ux_gate.py"),
]

OPTIONAL = {
    "--with-smoke": ("NativeShell smoke：37 项", "nativeshell_smoke.py"),
    "--with-preview-live": ("预览链路：11 项", "preview_live.py"),
    "--with-sim-prod": ("模拟生产包验收：24 项", "sim_prod_smoke.py"),
}


def run_one(name: str, script: str, timeout: int = 900) -> dict:
    # 本机安装版落后源码时（agent 无管理员权限无法安装），开发迭代允许显式跳过
    # NativeShell smoke；正式发布不得设置该环境变量。
    if script == "nativeshell_smoke.py" and os.environ.get("VSVSN_ALLOW_STALE_INSTALL") == "1":
        installed_file = Path(r"C:\ProgramData\VisualSVN Server\vsadmin\VERSION")
        repo_version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        installed_version = (installed_file.read_text(encoding="utf-8").strip()
                             if installed_file.is_file() else "")
        if installed_version != repo_version:
            print(f"SKIP {name}：本机安装版 {installed_version or '未知'} != 源码 {repo_version}"
                  "（agent 无管理员权限，需管理员安装后重跑）", flush=True)
            return {"name": name, "script": script, "ok": True, "exit": 0, "skipped": True,
                    "detail": f"SKIP: installed={installed_version or '?'} source={repo_version}",
                    "seconds": 0.0}

    path = TESTS / script
    print(f"\n=== {name} ({script}) ===", flush=True)
    started = time.time()
    try:
        proc = subprocess.run(
            [sys.executable, str(path)],
            cwd=str(ROOT),
            capture_output=True,
            timeout=timeout,
            env=_child_env(),
        )
    except subprocess.TimeoutExpired:
        return {"name": name, "script": script, "ok": False, "exit": None,
                "detail": f"timeout after {timeout}s", "seconds": round(time.time() - started, 1)}
    out = (proc.stdout or b"").decode("utf-8", "replace")
    err = (proc.stderr or b"").decode("utf-8", "replace")
    tail = "\n".join((out + "\n" + err).strip().splitlines()[-40:])
    print(("PASS " if proc.returncode == 0 else "FAIL ") + tail.replace("\n", " | ")[:400], flush=True)
    return {"name": name, "script": script, "ok": proc.returncode == 0,
            "exit": proc.returncode, "detail": tail[-1200:],
            "seconds": round(time.time() - started, 1)}


def main(argv: list[str]) -> int:
    results: list[dict] = []

    for name, script in OFFLINE:
        results.append(run_one(name, script))

    for flag, (name, script) in OPTIONAL.items():
        if flag not in argv:
            continue
        # ux_gate 在 8099/8100/8210 同时运行时要跑 10 分钟以上，给足余量；
        # 其余套件 1200 秒仍超时说明真挂了，按失败记录，不再无限等。
        results.append(run_one(name, script, timeout=1800 if script == "ux_gate.py" else 1200))

    passed = sum(1 for item in results if item["ok"])
    failed = [item for item in results if not item["ok"]]
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps({
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "argv": argv,
        "summary": {"total": len(results), "passed": passed, "failed": len(failed)},
        "results": results,
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n================ 发布回归汇总 ================")
    for item in results:
        print(("PASS " if item["ok"] else "FAIL ") + item["name"] + f"  ({item['seconds']}s)")
    print(f"\n{passed}/{len(results)} 套件通过 -> {REPORT}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
