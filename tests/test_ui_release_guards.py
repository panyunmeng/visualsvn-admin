"""v84 文案/结构类修复的静态回归测试。

有些改进是“文案与结构”层面的（术语统一、跳转链接、关键交互入口），行为测试
不容易覆盖；这里用静态检查守住它们，防止后续改动把修好的东西又改回去。

Run:  python tests\\test_ui_release_guards.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "webui" / "admin" / "static" / "app.js"
INDEX = ROOT / "webui" / "admin" / "index.html"
STYLES = ROOT / "webui" / "admin" / "static" / "styles.css"

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

APP = APP_JS.read_text(encoding="utf-8")
HTML = INDEX.read_text(encoding="utf-8")
CSS = STYLES.read_text(encoding="utf-8")

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))



def main() -> int:
    # 2026-11-26 生产实测：设置敏感级别保存后报 "viewRepo is not defined"，
    # 刷新调用写成了不存在的 viewRepo()，正确函数是 viewRepos()。
    check("低质量行提供改写记录入口（历史+diff 只读）",
          'data-act="quality-rewrite-history"' in APP and 'data-act="quality-rewrite-diff"' in APP
          and "/quality/rewrite-diff" in APP)
    # rc57：4 视角验收 P2 修复的静态守护
    html = (ROOT / "webui" / "admin" / "index.html").read_text(encoding="utf-8-sig")
    css = (ROOT / "webui" / "admin" / "static" / "styles.css").read_text(encoding="utf-8-sig")
    check("侧栏含质量周报/资料完整性/交付就绪度三页",
          all('data-nav="' + name + '"' in html for name in
              ("quality-report", "doc-completeness", "delivery-readiness")))
    check("窄屏保留页面标题（1100px 不再隐藏 topbar-crumb）",
          "@media (max-width: 1100px)" in css
          and ".topbar-crumb,\n  .topbar-divider {\n    display: none;" not in css)
    check("概览告警按事件去重（dedupeAlerts）", "function dedupeAlerts" in APP or "const dedupeAlerts" in APP)
    check("错误文案折叠重复句号", "[。.．]{2,}" in APP)
    # rc58：4 视角验收 P3 可访问性批次
    check("表头统一带 scope=\"col\"（无裸 <th>）",
          "<th>" not in APP and APP.count('scope="col"') >= 300)
    check("移动导航按钮暴露 aria-expanded 与 aria-controls",
          'data-act="nav-toggle" aria-label="打开导航" aria-expanded="false" aria-controls="sidebar"' in html
          and "aria-expanded', opened ? 'true' : 'false'" in APP)
    # rc58：4 视角验收视角 2 的 P1 修复
    check("预览复制链接/复制 SVN 地址带仓库名（不再用 window.name）",
          "function renderRepoPreview(pane, data, repoName)" in APP
          and 'data-act="repo-file-link" data-name="' + "' + esc(repoName)" in APP)
    check("文件/仓库搜索表单由 SPA 接管（提交不整页刷新）",
          "form.id === 'file-search-form' || form.id === 'repo-search-form'" in APP
          and "'#/search?q=' + encodeURIComponent(query) + '&tab='" in APP)
    # rc59：验收视角 3 的 P1/P2 修复守护
    css2 = (ROOT / "webui" / "admin" / "static" / "styles.css").read_text(encoding="utf-8-sig")
    check("行操作菜单展开时不再被表格容器裁切",
          ".table-wrap.menus-open" in css2 and "function syncActionsMenuOverflow" in APP
          and "details.actions-menu" in APP)
    check("批量授权写入前有影响面二次确认",
          "确认批量授权" in APP and "批量授权一次可能写几十个仓库" in APP)
    check("离场处置规则表形状归一化（避免 undefined 计数）",
          "function flattenRules(raw)" in APP and "flattenRules(data.rules)" in APP)
    check("首页展示最近巡检卡（只读，失败静默）",
          "loadHomeInspectCard" in APP and "/system/inspect" in APP)
    _inspect_loader = APP.split("async function loadHomeInspectCard", 1)[-1].split("async function loadHomeQualityCard", 1)[0]
    check("普通账号不请求巡检管理员接口（loadHomeInspectCard 有 isAdminPlus 守卫）",
          "isAdminPlus()" in _inspect_loader)
    check("系统健康页展示仓库钩子健康（缺装/旧版守卫）",
          "'仓库钩子'" in APP and "/system/hooks" in APP and "hook-install" in APP)
    check("不存在未定义的 viewRepo( 调用（设置敏感级别保存回归）",
          "await viewRepo(" not in APP and "viewRepos(" in APP)
    # ---- 术语统一（v84 修过：账号→账户、创建→新建、控制台角色→管理台角色） ----
    check("前端不再混用“账号”", APP.count("账号") == 0, f"app.js 账号 x{APP.count('账号')}")
    check("页面模板不再混用“账号”", HTML.count("账号") == 0, f"index.html 账号 x{HTML.count('账号')}")
    check("仓库创建动词统一为“新建”", "创建仓库" not in APP, "app.js 仍有“创建仓库”")
    check("角色名称统一为“管理台角色”", "控制台角色" not in APP, "app.js 仍有“控制台角色”")

    # ---- 可访问性结构 ----------------------------------------------------
    check("index.html 有跳到主内容的链接",
          'class="skip-link"' in HTML and 'href="#view"' in HTML)
    check("styles.css 定义了 skip-link 样式", ".skip-link" in CSS)

    # ---- v84 关键交互入口仍在 -------------------------------------------
    for marker, desc in (
        ("schedulePaletteRemoteSearch", "命令面板联机仓库搜索"),
        ("trapModalFocus", "弹窗焦点陷阱"),
        ("revealRepoPreview", "预览自动入视口"),
        ("repo-file-filter-empty", "文件筛选空状态"),
        ("repo-back-list", "返回列表保留上下文"),
        ("repo-filter-clear", "清空文件名筛选"),
        ("search-page-deep", "全部仓库路径搜索入口"),
        ("search-open-file", "搜索结果打开所在目录"),
        ("PARSE_KINDS", "大 PDF 预览类型判定"),
        ("auditActionDisplay", "访问审计动作只显示中文动词"),
        ("alerts-ack", "告警可标记已读/清除"),
        ("认证失败", "访问审计失败认证动作中文化"),
        ("校验完整性", "审计页哈希链校验入口"),
        ("标记所选已读", "通知中心批量已读"),
        ("撤销上次标记", "通知中心撤销批量已读"),
        ("commit-msg-toggle", "长提交信息可展开"),
        ("pathKindLabel", "变更路径类型中文化"),
        ("hide_scan", "审计隐藏 login-scan"),
        ("trapPaletteFocus", "命令面板 Tab 焦点陷阱"),
        ("initSkipLink", "跳过导航到主内容"),
    ):
        source = APP if marker != "PARSE_KINDS" else (ROOT / "backend" / "preview.py").read_text(encoding="utf-8")
        check(f"关键实现存在：{desc}", marker in source, marker)

    # ---- 角色路由守卫 ----------------------------------------------------
    check("管理页路由守卫存在", "adminOnlyRoutes" in APP and "superOnlyRoutes" in APP)
    check("普通账号无权限页存在", "noPermissionState" in APP)

    # ---- 窄屏文件名优先（CSS 网格/元数据隐藏） ---------------------------
    check("窄屏文件列表隐藏次要元数据",
          re.search(r"@media \(max-width: 760px\)[\s\S]*?\.file-row \.file-meta \{ display: none", CSS) is not None)

    # ---- 空状态统一（C2：图标 + 一句下一步，不再散落 <p class="empty-state">） ----
    # 目的不是美观：散落的裸段落既没有图标也没有“下一步”，用户看到空白区
    # 不知道是没数据、没权限还是没加载完。统一到 emptyState() 后三类问题能被
    # 同一个结构表达，也让 ux_gate 的视觉检查有稳定锚点。
    LEGACY_EMPTY = '<p class="empty-state">'
    check("空状态不再用裸 <p class=\"empty-state\">", APP.count(LEGACY_EMPTY) == 0,
          f"app.js 仍有 {APP.count(LEGACY_EMPTY)} 处")

    def _empty_state_calls(src: str) -> list[str]:
        """Return each emptyState({...}) call text; braces are balanced so a
        nested action button or ternary inside the object does not truncate it."""
        out: list[str] = []
        i = 0
        while True:
            i = src.find("emptyState({", i)
            if i < 0:
                return out
            depth, j = 0, i + len("emptyState(")
            while j < len(src):
                ch = src[j]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        out.append(src[i:j + 2])
                        break
                j += 1
            i = j + 1

    calls = _empty_state_calls(APP)
    missing_icon = [c for c in calls if "icon:" not in c]
    missing_hint = [c for c in calls if "desc:" not in c and "action:" not in c]
    check("每个空状态都带图标", not missing_icon and len(calls) > 0,
          f"{len(calls)} 处调用，{len(missing_icon)} 处缺 icon:")
    check("每个空状态都给出下一步提示", not missing_hint,
          f"{len(missing_hint)} 处既无 desc: 也无 action:")
    check("表格空行使用紧凑空状态", "emptyStateInline('没有符合条件的账户" in APP)
    check("紧凑空状态样式存在", ".state-inline {" in CSS)

    # ---- C9：1024/768 三张宽表卡片化（仓库/账户/审计） ----
    # 宁可静态守住“三张表仍带 cards、每个单元格仍有字段名”，因为漏一个 data-label
    # 卡片里就只剩值没有字段名，视觉上很难发现，只有窄屏用户会碰到。
    card_tables = re.findall(r'table class="data[^"]*\bcards\b', APP)
    check("仓库/账户/审计三张表启用卡片模式", len(card_tables) >= 3, f"cards 表 x{len(card_tables)}")
    check("卡片表格容器带 cards-wrap", APP.count("cards-wrap") >= 3, f"x{APP.count('cards-wrap')}")
    wide_labels = ("仓库名称", "描述", "版本", "最后修改", "最后作者", "大小",
                   "账户名", "显示名", "类型/到期", "安全", "状态", "管理台角色",
                   "时间", "操作者", "动作", "对象", "详情", "结果")
    missing_labels = [label for label in wide_labels
                      if ('data-label="' + label + '"') not in APP]
    check("卡片单元格都带字段名 data-label", not missing_labels, str(missing_labels))
    check("卡片模式在 ≤1024px 生效",
          re.search(r"@media \(max-width: 1024px\)[\s\S]*?table\.data\.cards", CSS) is not None,
          "styles.css 缺 <=1024 卡片规则")
    check("卡片字段名由 ::before 显示", "content: attr(data-label)" in CSS)
    check("卡片模式取消操作列吸附",
          re.search(r"table\.data\.cards td\.cell-actions \{ position: static", CSS) is not None)

    # ---- C5：列表行键盘可达（Enter 打开、Esc 收起详情、焦点可见） ----
    check("仓库表行可聚焦", re.search(r'class="clickable"[^>]*tabindex="0"', APP) is not None)
    check("提交行可聚焦且声明展开状态",
          re.search(r'class="commit-row"[^>]*tabindex="0"[^>]*aria-expanded="false"', APP) is not None)
    check("键盘 Enter/Space 触发整行动作", 'tr[tabindex="0"]' in APP and "focusRow.click()" in APP)
    check("提交行点击同步 aria-expanded", "detail.hidden ? 'false' : 'true'" in APP)
    check("Esc 收起已展开的提交详情",
          "commit-detail[data-for=" in APP and "commitRow.setAttribute('aria-expanded', 'false')" in APP)
    check("可聚焦行有可见焦点样式",
          re.search(r"table\.data tbody tr\[tabindex\]:focus", CSS) is not None)

    # ---- D13：提交规范（提交信息质量检测 + 公示 + 申诉） ----
    # 规则在 backend/commit_quality.py（有行为测试）；这里守住入口、口径文案和
    # 申诉/豁免链路，防止后续重构把页面或按钮悄悄删掉。
    check("侧栏有提交规范入口", 'data-nav="quality"' in HTML and "提交规范" in HTML)
    check("提交规范路由已注册",
          "quality: 'quality'" in APP and "route.name === 'quality'" in APP)
    check("提交规范页写明判定后端/基线日/占比口径",
          "判定后端" in APP and "基线日" in APP and "不按条数排名" in APP)
    check("页面明确 unknown 不等于低质量",
          "待人工复核" in APP and "宁可漏判" in APP)
    for marker, desc in (
        ("viewCommitQuality", "提交规范页面"),
        ("loadCommitQuality", "提交规范数据加载"),
        ("qualityFixText", "复制整改建议模板"),
        ("quality-copy-fix", "复制整改建议按钮"),
        ("quality-appeal", "作者申诉按钮"),
        ("quality-waive", "管理员确认豁免"),
        ("quality-reject", "管理员驳回申诉"),
        ("quality-wipe", "申请核销"),
        ("quality-banner", "判定后端提示条"),
        ("qualityJudgeBadge", "判定来源标签"),
        ("commit-quality-badge", "提交历史低信息徽标"),
        ("qualitySourcePanelHTML", "判定来源分布面板"),
        ("qualityBackendLabel", "判定后端/模型提示"),
    ):
        check(f"提交规范关键实现存在：{desc}", marker in APP, marker)
    check("整改建议模板含建议/原信息/判定来源三行",
          "修复：<具体对象/型号>" in APP and "原信息：" in APP and "判定来源：" in APP)
    check("历史页低信息徽标文案存在", "低信息" in APP and "commit-quality-badge" in CSS)
    # ---- rc19/rc20：提交卫生（规则脚本公示）+ 语义评审（只提示） ----
    check("侧栏有提交卫生入口", 'data-nav="hygiene"' in HTML and "提交卫生" in HTML)
    check("提交卫生路由已注册",
          "hygiene: 'hygiene'" in APP and "route.name === 'hygiene'" in APP)
    check("提交卫生页写明公示三阶段与只读历史",
          "公示模式" in APP and "只读展示" in APP.replace("只读展示", "只读展示"))
    for marker, desc in (
        ("viewHygiene", "提交卫生页面"),
        ("publish-mode", "公示模式切换"),
        ("audit-appeal", "规则命中申诉"),
        ("audit-waive", "误报核销"),
        ("audit-scan", "批量扫描入口"),
        ("meHygienePanelHTML", "个人中心我的提交卫生"),
        ("AI 评审意见，不作判定依据", "评审仅提示文案"),
    ):
        check(f"提交卫生关键实现存在：{desc}", marker in APP, marker)
    # ---- rc36：提交日志「怎么改」+ 网页改写 ----
    for marker, desc in (
        ("quality-fix", "怎么改展开区"),
        ("quality-problem-list", "每条不通过项的问题/怎么改"),
        ("quality-copy-suggestion", "复制建议按钮"),
        ("quality-rewrite", "改写日志入口"),
        ("quality-rewrite-input", "改写弹窗输入框"),
        ("quality-rewrite-original", "弹窗原文只读区"),
        ("quality-rewrite-count", "字数提示"),
        ("quality-rewrite-hint", "红线黄字提示"),
        ("改写日志", "改写按钮文案"),
    ):
        check(f"提交日志改写关键实现存在：{desc}", marker in APP, marker)
    check("改写按钮仅 admin 或作者本人可见",
          "isAdminPlus()" in APP and "qualityRewriteBtn" in APP
          and "item.author" in APP, "qualityRewriteBtn")
    backend_src_rc36 = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    check("改写接口已注册（rewrite-log/log/lint）",
          '/admin/api/commit-quality/rewrite-log' in backend_src_rc36
          and '/admin/api/commit-quality/log' in backend_src_rc36
          and '/admin/api/commit-quality/lint' in backend_src_rc36)
    check("改写权限：管理员与作者本人两条审计路径",
          '"revprop-rewrite"' in backend_src_rc36
          and '"revprop-rewrite-self"' in backend_src_rc36)
    quality_src_rc36 = (ROOT / "backend" / "commit_quality.py").read_text(encoding="utf-8")
    check("规则分支有可执行整改计划",
          "def improve_plan" in quality_src_rc36
          and '"problems": problems' in quality_src_rc36)


    # ---- rc27：交付就绪度 ----
    for marker, desc in (
        ("viewDeliveryReadiness", "就绪度页"),
        ("delivery-open", "首页交付卡入口"),
        ("delivery-filter-gap", "未就绪筛选"),
        ("交付就绪", "首页/页面文案"),
        ("delivery-readiness/export", "CSV 导出"),
    ):
        check(f"交付就绪度关键实现存在：{desc}", marker in APP, marker)
    check("交付就绪度关键实现存在：HEX 命名解析",
          "def parse_hex_name" in
          (ROOT / "backend" / "delivery_readiness.py").read_text(encoding="utf-8"))
    rc27_backend = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    check("交付就绪度 API 已注册",
          "/admin/api/delivery-readiness" in rc27_backend
          and "/admin/api/delivery-readiness/config" in rc27_backend)
    # ---- rc26：产品资料完整性 ----
    for marker, desc in (
        ("viewDocCompleteness", "看板页"),
        ("doc-cell", "单元格明细"),
        ("doc-recalc", "重算入口"),
        ("doc-completeness/export", "CSV 导出"),
        ("模板仓", "模板仓标识"),
        ("资料矩阵", "矩阵"),
    ):
        check(f"资料完整性关键实现存在：{desc}", marker in APP, marker)
    rc26_backend = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    check("资料完整性 API 已注册",
          "/admin/api/doc-completeness" in rc26_backend and
          "/admin/api/doc-completeness/export" in rc26_backend)
    check("资料完整性后台重算线程已注册",
          'target=_doc_completeness_loop, name="vsadmin-doc-completeness-loop"'
          in (ROOT / "backend" / "app.py").read_text(encoding="utf-8"))
    # ---- rc25：质量周报 ----
    rc25_backend_src = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    for marker, desc in (
        ("viewQualityReport", "周报页"),
        ("quality-report", "周报路由/API"),
        ("本周质量", "首页本周质量卡"),
        ("我的提交挂账", "个人中心挂账首屏"),
        ("quality-generate", "立即生成快照入口"),
        ("quality-week", "周选择器"),
    ):
        check(f"质量周报关键实现存在：{desc}", marker in APP, marker)
    for route_marker in ('"/admin/api/quality-report"', '"/admin/api/quality-report/summary"',
                         '"/admin/api/quality-report/mine"'):
        check(f"质量周报 API 存在：{route_marker}",
              route_marker in rc25_backend_src, route_marker)
    check("质量周报后台生成线程已注册",
          'target=_quality_report_loop, name="vsadmin-quality-report"' in rc25_backend_src)
    # ---- rc24：仓库标签与搜索 ----
    for marker, desc in (
        ("repoTagChipHTML", "标签 chip"),
        ("repo-tags-panel", "仓库详情标签区"),
        ("repo-tag-lock", "锁定入口"),
        ("viewRepoSearch", "仓库搜索 tab"),
        ("repo-facet-chip", "分面筛选"),
        ("待确认", "待确认视觉状态"),
    ):
        check(f"仓库标签关键实现存在：{desc}", marker in APP, marker)
    check("标签区说明重算不覆盖", "重算不覆盖" in APP)
    # ---- rc23：提交前置拦截（只读统计 + 规范入口） ----
    for marker, desc in (
        ("loadPrecommitAudit", "拦截统计只读加载"),
        ("precommit-audit-panel", "统计面板容器"),
        ("提交前置拦截", "统计标题"),
        ("docs/commit-message-guide.md", "提交说明规范入口"),
    ):
        check(f"提交前置拦截关键实现存在：{desc}", marker in APP, marker)
    check("拦截统计标注只读/默认 warn", "只读聚合" in APP and "默认 warn" in APP)
    backend_src = (ROOT / "backend" / "app.py").read_text(encoding="utf-8")
    check("提交卫生页在 SPA 路由白名单（clean URL 不 404）",
          '\n    "quality", "hygiene",' in backend_src, "backend/app.py SPA_ROUTE_ROOTS")
    check("仓库标签后台重算线程已注册",
          'target=_repo_tags_loop, name="vsadmin-repo-tags-loop"' in backend_src,
          "backend/app.py create_app")
    check("质量周报后台生成线程已注册",
          'target=_quality_report_loop, name="vsadmin-quality-report"' in backend_src,
          "backend/app.py create_app")
    check("仓库列表 /repos 在 SPA 路由白名单",
          '"repos",' in backend_src.split("SPA_ROUTE_ROOTS", 1)[1].split("}")[0],
          "backend/app.py SPA_ROUTE_ROOTS")
    # ---- rc22：全库文件名搜索 ----
    for marker, desc in (
        ("viewFileSearch", "文件搜索结果页"),
        ("file-search-form", "文件搜索表单"),
        ("file-search-open", "结果点击打开文件"),
        ("file-search-index-status", "索引时间/已索引仓库展示"),
        ("search-tab", "文件 tab 入口占位"),
    ):
        check(f"文件搜索关键实现存在：{desc}", marker in APP, marker)
    check("文件搜索 tab 有“文件”入口", "文件" in APP and "search-tab" in APP)
    # ---- rc21：权限变更预览（只读） ----
    for marker, desc in (
        ("openPermissionPreview", "权限预览入口"),
        ("perm-preview-run", "拟变更 diff 预览"),
        ("perm-preview-confirm", "保存前二次确认摘要"),
        ("user-perm-preview", "账户详情入口"),
        ("group-perm-preview", "组详情入口"),
        ("空值=继承", "生效权限口径说明"),
    ):
        check(f"权限预览关键实现存在：{desc}", marker in APP, marker)
    check("权限预览标注只读", "只读预览" in APP and "不会写入 authz" in APP)
    check("规则权重与无需整改口径存在",
          "P0=5" in APP and "无需整改" in APP)

    # ---- rc27 P1：页面标题/面包屑标签与 clean-URL 路由同源 -------------------
    # 用户可见症状：新页面进得去、页内 h1 正确，但顶栏面包屑退回“管理控制台”、
    # 浏览器标签只剩“vsadmin”。根因是 NAV_LABELS（updateNav 用它同时喂
    # 面包屑 #page-title 与 document.title）只随旧页面维护，CLEAN_PATH_ROUTES
    # 后来新增的路由没补标签；缺一个键就静默退化成兜底文案，没有报错。
    # 这里直接比对两份清单，后续再加页面时漏标签会立即失败。
    def _js_label_map(src: str, const_name: str) -> "dict[str, str]":
        """解析 app.js 里 `const NAME = { key: 'value', ... }` 的键值（只认此形状）。"""
        match = re.search(
            r"const " + re.escape(const_name) + r" = \{(.*?)\n  \};", src, re.S)
        if not match:
            return {}
        pairs = re.finditer(
            r"(?:'([^']+)'|([A-Za-z_$][\w$]*))\s*:\s*'([^']*)'", match.group(1))
        return {(found.group(1) or found.group(2)): found.group(3) for found in pairs}

    nav_labels = _js_label_map(APP, "NAV_LABELS")
    clean_routes = _js_label_map(APP, "CLEAN_PATH_ROUTES")
    check("能解析出 NAV_LABELS 与 CLEAN_PATH_ROUTES",
          len(nav_labels) >= 20 and len(clean_routes) >= 20,
          f"NAV_LABELS={len(nav_labels)} CLEAN_PATH_ROUTES={len(clean_routes)}")
    missing_nav = sorted(key for key in clean_routes if not nav_labels.get(key))
    check("每个 clean-URL 路由都有非空的页面标题/面包屑标签",
          not missing_nav, "缺标签: " + ", ".join(missing_nav))
    empty_nav = sorted(key for key, value in nav_labels.items() if not value.strip())
    check("NAV_LABELS 没有空标签", not empty_nav, "空标签: " + ", ".join(empty_nav))

    update_nav = re.search(r"function updateNav\(route\) \{(.*?)\n  \}\n", APP, re.S)
    nav_body = update_nav.group(1) if update_nav else ""
    check("updateNav 页面外壳函数存在", bool(nav_body))
    check("面包屑标签来自 NAV_LABELS",
          "let label = NAV_LABELS[route.name]" in nav_body, "updateNav 内未从 NAV_LABELS 取名")
    check("面包屑写入 #page-title（顶栏 crumb）",
          "titleElement.textContent = label" in nav_body, "updateNav 内未写 #page-title")
    check("document.title 由 NAV_LABELS 标签拼出",
          re.search(r"document\.title = \(label \? label \+ ' · ' : ''\) \+ 'vsadmin'",
                    nav_body) is not None,
          "updateNav 内未找到 document.title 拼接")

    # 侧栏文案与映射必须逐字一致：只改一处就出现“侧栏一个叫法、标签另一个叫法”。
    sidebar_names = re.findall(
        r'data-nav="([^"]+)"[^>]*>\s*(?:<svg[\s\S]*?</svg>\s*)?<span>([^<]+)</span>',
        HTML)
    sidebar_mismatch = [
        f"{key}: 侧栏 {text!r} ≠ 标签 {nav_labels.get(key)!r}"
        for key, text in sidebar_names
        if key in nav_labels and nav_labels[key] != text.strip()
    ]
    check("侧栏页面名与 NAV_LABELS 逐字一致", not sidebar_mismatch, str(sidebar_mismatch[:4]))
    sidebar_missing = sorted(key for key, _ in sidebar_names if key not in nav_labels)
    check("侧栏每个路由键都有 NAV_LABELS 标签", not sidebar_missing, str(sidebar_missing))

    # ---- rc27 P2：指标卡 hint 一律当文本，HTML 只走逐调用点白名单 -----------
    # 用户可见症状：质量周报「低质量」卡的说明把 <span class="badge"> 当文字显示。
    # 根因不是后端（trend/trendClass 都在前端算），而是调用点把 HTML 塞进了
    # metricCard 只做 esc 的 hint 槽。修法是默认转义 + 显式 hintHtml=true 白名单。
    def _js_call_args(src: str, name: str) -> "list[list[str]]":
        """返回每个 `name(...)` 调用的顶层参数（跳过字符串/嵌套括号里的逗号）。"""
        out: list[list[str]] = []
        needle = name + "("
        pos = 0
        while True:
            found = src.find(needle, pos)
            if found < 0:
                return out
            pos = found + len(needle)
            if src[max(0, found - 9):found].strip() == "function":
                continue
            depth, cursor, quote = 1, pos, ""
            while cursor < len(src):
                ch = src[cursor]
                if quote:
                    if ch == "\\":
                        cursor += 2
                        continue
                    if ch == quote:
                        quote = ""
                elif ch in ("'", '"'):
                    quote = ch
                elif ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                    if depth == 0:
                        break
                cursor += 1
            text = src[pos:cursor]
            args: list[str] = []
            buf: list[str] = []
            nesting, quote, cursor = 0, "", 0
            while cursor < len(text):
                ch = text[cursor]
                if quote:
                    buf.append(ch)
                    if ch == "\\" and cursor + 1 < len(text):
                        buf.append(text[cursor + 1])
                        cursor += 2
                        continue
                    if ch == quote:
                        quote = ""
                elif ch in ("'", '"'):
                    quote = ch
                    buf.append(ch)
                elif ch in "([{":
                    nesting += 1
                    buf.append(ch)
                elif ch in ")]}":
                    nesting -= 1
                    buf.append(ch)
                elif ch == "," and nesting == 0:
                    args.append("".join(buf).strip())
                    buf = []
                else:
                    buf.append(ch)
                cursor += 1
            args.append("".join(buf).strip())
            out.append(args)

    def _has_tag(text: str) -> bool:
        """只把 `<标签`/`</`/`<!` 当 HTML；`<10` 这类纯文本比较不算。"""
        return re.search(r"<[A-Za-z/!]", text) is not None

    metric_calls = _js_call_args(APP, "metricCard")
    html_hints = [args[3][:60] for args in metric_calls
                  if len(args) >= 4 and _has_tag(args[3])
                  and (len(args) < 5 or args[4] != "true")]
    allowed_hints = [args[3][:60] for args in metric_calls
                     if len(args) >= 5 and _has_tag(args[3]) and args[4] == "true"]
    check("能解析 metricCard 调用点", len(metric_calls) >= 30, f"x{len(metric_calls)}")
    check("指标卡 hint 默认按文本转义（HTML 需逐调用点白名单）",
          "esc(hint || '')" in APP and "hintHtml === true" in APP,
          "metricCard 未保留默认转义/白名单开关")
    check("指标卡 hint 含 HTML 的调用点都显式传 hintHtml=true",
          not html_hints, "未白名单: " + str(html_hints[:3]))
    check("质量周报的周对比徽标走白名单（而非静默丢样式）",
          len(allowed_hints) >= 1, "没有任何 hintHtml=true 调用点")

    # ---- rc27 P2：错误页自救链接必须走 SPA hash 路由 -----------------------
    # NativeShell 只把 /!/ 交给 SPA；href="/repo" 会落到 Apache 的 403 英文页，
    # 用户在最需要自救的“加载失败/无权限”页面被送进死链。
    def _fn_body(src: str, signature: str) -> str:
        match = re.search(re.escape(signature) + r" \{(.*?)\n  \}\n", src, re.S)
        return match.group(1) if match else ""

    render_error = _fn_body(APP, "function renderError(err)")
    no_access = _fn_body(APP, "function showNoAccess()")
    check("加载失败页“返回仓库列表”走 hash 路由",
          'href="#/repos"' in render_error, "renderError 里没有 href=\"#/repos\"")
    check("无权限页“返回仓库列表”走 hash 路由",
          'href="#/repos"' in no_access, "showNoAccess 里没有 href=\"#/repos\"")
    check("app.js 不再有绕过 SPA 的裸 /repo 绝对链接",
          'href="/repo' not in APP, "仍有 href=\"/repo...\"")

    # ---- rc27 P2：深层搜索 partial 提示 + 与 6 秒预算一致的文案 -------------
    # 后端 /search?deep=1 契约：partial=true 表示按扫描预算提前返回，
    # scanned/total 是已扫描/候选仓库数；不说明会被误读成“仓库里没有”。
    check("深层搜索读取 partial/scanned/total 契约",
          "data.partial !== true" in APP and "data.scanned" in APP and "data.total" in APP,
          "未按契约字段读取 partial/scanned/total")
    check("partial 缺失或 false 时不显示提示",
          "if (!data || data.partial !== true) return '';" in APP,
          "deepSearchPartialHTML 未对字段缺失做兜底")
    check("deep 结果区显示提前返回说明",
          "个仓库，为控制响应时间提前返回" in APP and "缩小关键字可更快" in APP,
          "缺少 partial 说明文案")
    check("partial 提示接到搜索面板与搜索页两个入口",
          APP.count("deepSearchPartialHTML(") >= 3,
          f"deepSearchPartialHTML 调用 x{APP.count('deepSearchPartialHTML(')}")
    check("深层搜索文案与 6 秒预算一致",
          "DEEP_SEARCH_BUDGET_LABEL" in APP and "最多约 6 秒" in APP
          and "可能需要几秒" not in APP and "（较慢）" not in APP,
          "深层搜索仍在使用模糊的“可能需要几秒/较慢”")

    # ---- rc27 P1/P2：确认弹窗横幅、仓库前缀、审计动作、高危拦住指引 ----------
    def _js_function_body(name: str, src: str = APP) -> str:
        match = re.search(
            r"function " + re.escape(name) + r"\([^)]*\) \{(.*?)\n  \}\n", src, re.S)
        return match.group(1) if match else ""

    # P1：删除账户是“进存档、可在已删除里恢复”的可逆操作，不能同时挂
    # “不可撤销”通用横幅；彻底删除/删除备份等不可逆操作必须继续显示。
    check("通用确认弹窗仅在不可逆操作显示“不可撤销”横幅",
          re.search(r"const dangerNote = \(options\.danger && !options\.reversible\)", APP)
          is not None, "横幅条件不再区分 reversible=true")
    check("删除账户确认弹窗声明可逆（不再显示“不可撤销”）",
          "reversible: true" in _js_function_body("confirmDeleteUser"),
          "confirmDeleteUser 未传 reversible: true")
    check("可回滚的批量离场/交接确认也声明可逆",
          APP.count("reversible: true") >= 3,
          f"reversible: true x{APP.count('reversible: true')}")
    check("删除备份等不可逆操作仍保留“不可撤销”横幅",
          "danger: true" in _js_function_body("confirmDeleteBackup")
          and "reversible" not in _js_function_body("confirmDeleteBackup"),
          "confirmDeleteBackup 被误标为可逆")
    check("彻底删除弹窗仍显式提示不可恢复",
          "此操作不可恢复！" in _js_function_body("openPurgeRecycleModal"),
          "彻底删除缺少不可恢复提示")

    # P2：回收站恢复弹窗的仓库地址必须按部署前缀生成。根因是 /me 的
    # repo_url_prefix 没被拷进 state，repoUrlPrefix() 回退写死 /svn，导致
    # 根部署（生产与实验室）文案都指到不存在的位置。
    check("/me 的 repo_url_prefix 被带进 state（不掉字段）",
          "repo_url_prefix: typeof me.repo_url_prefix === 'string' ? me.repo_url_prefix : ''"
          in APP, "state.me 未拷贝 repo_url_prefix")
    check("仓库前缀在字段缺失时回退为根部署而不是 /svn",
          "state.me.repo_url_prefix !== null ? state.me.repo_url_prefix : ''" in APP
          and "'/svn" not in APP and '"/svn' not in APP,
          "app.js 仍有写死的 /svn 前缀")
    check("恢复仓库弹窗用统一前缀函数拼目标地址",
          re.search(r"function confirmRestoreRecycle[\s\S]*?svnPath\(item\.name\)", APP) is not None,
          "confirmRestoreRecycle 未使用 svnPath()")

    # P2：审计动作下拉/表格统一中文展示。后端动作内部名来自 store.audit()，
    # option value 保持不变；这里要求后端出现的每个动作在前端都有中文标签。
    audit_labels = _js_label_map(APP, "AUDIT_ACTION_LABELS")
    check("能解析 AUDIT_ACTION_LABELS", len(audit_labels) >= 60, f"x{len(audit_labels)}")
    for action in ("alert-clear", "handover-apply", "handover-rollback",
                   "repo-tags", "staging-cleanup"):
        label = audit_labels.get(action, "")
        check(f"审计动作 {action} 有中文标签",
              bool(label) and re.search(r"[\u4e00-\u9fff]", label) is not None,
              f"label={label!r}")
    backend_actions = {match[1] for match in re.findall(
        r"store\.audit\(\s*[^,]+,\s*(['\"])([^'\"]+)\1",
        (ROOT / "backend" / "app.py").read_text(encoding="utf-8"))}
    unmapped_actions = sorted(a for a in backend_actions
                              if a.lower() not in audit_labels)
    check("后端每个审计动作都有中文标签（不给下拉漏英文）",
          not unmapped_actions, "未覆盖: " + ", ".join(unmapped_actions[:10]))
    pure_ascii_labels = sorted(
        key for key, value in audit_labels.items()
        if re.fullmatch(r"[A-Za-z0-9 /_.-]+", value) and key != "options")
    check("审计动作标签不出现纯英文标识（HTTP 动词名除外）",
          not pure_ascii_labels, str(pure_ascii_labels[:8]))
    check("未登记动作的中文兜底存在",
          "其他操作（" in APP and "const mapped = AUDIT_ACTION_LABELS[raw.toLowerCase()];" in APP,
          "auditActionLabel 未加中文兜底")
    result_body = _js_function_body("resultBadge")
    check("审计结果列不再裸露 deny",
          "value === 'deny' || value === 'denied'" in result_body
          and ">拒绝</span>" in result_body,
          "resultBadge 未把 deny 映射为中文")

    # P2：彻底删除被高危复核拦截时给可点入口，而不是只弹 toast。
    purge_body = _js_function_body("openPurgeRecycleModal")
    check("彻底删除被复核拦截时展示说明弹窗（非只 toast）",
          "showHighriskGateHint(item, message)" in purge_body
          and "/高危|复核/" in purge_body,
          "openPurgeRecycleModal 未接高危拦截分支")
    check("高危拦截文案明确“需管理员在『高危复核』中批准后重试”",
          "需管理员在「高危复核」中批准后重试" in APP, "缺少复核指引文案")
    check("高危拦截弹窗提供高危复核页与管理员页入口",
          'data-act="highrisk-gate-review"' in APP
          and 'data-act="highrisk-gate-admins"' in APP
          and "case 'highrisk-gate-review': closeModal(true); go('#/highrisk'); return;" in APP
          and "case 'highrisk-gate-admins': closeModal(true); go('#/admins'); return;" in APP,
          "入口按钮或跳转分支缺失")

    # ---- rc35：通用表格布局层（全部数据表可调列宽 + 列自定义） -----------
    # 用户可见症状：只有 7 张表能调列宽，其余页面的表格仍然挤在一起，且不能隐藏/
    # 排序不需要的列。这里守住统一布局层（自动覆盖 table.data）、列设置菜单、
    # 版本化存储与纯函数单测；真实浏览器验证在 VM 上跑（docs/walk/table-layout-custom-rc35.md）。
    check("通用表格布局层存在（不再逐表手写标记）",
          "function tlInitTable(table)" in APP
          and "data-col-resize=" not in APP,
          "仍有逐表 data-col-resize 标记或缺少 tlInitTable")
    collect_body = _js_function_body("tlCollectTables")
    check("所有 table.data 自动接入（#view + #drawer-root）",
          "root.querySelectorAll('table.data')" in collect_body
          and "getElementById('drawer-root')" in APP
          and "initTableLayout();" in APP,
          "tlCollectTables 未覆盖 #view/#drawer-root 或未接入 initShell")
    check("视图重绘自动接入（MutationObserver）",
          "new MutationObserver" in APP
          and "childList: true, subtree: true, attributes: true," in APP
          and "function tlHasNewTable(node)" in APP)
    check("设置存进版本化键 vsadmin.tableLayout",
          "const TL_STORAGE_KEY = 'vsadmin.tableLayout';" in APP
          and "const TL_STORE_VERSION = 1;" in APP
          and "raw.v === TL_STORE_VERSION" in APP
          and "window.localStorage.setItem(TL_STORAGE_KEY, JSON.stringify(store))" in APP)
    check("宽度/显隐/列序一起持久化（同一张表一个条目）",
          "store.tables[info.key] = {" in APP
          and "hidden: info.hidden.slice()" in APP
          and "order: info.order.slice()" in APP)
    check("列身份用表头文字（列序变化后宽度不串列）",
          "function tlColumnKeys(labels)" in APP
          and "tlResolveWidths(keys, saved && saved.widths" in APP
          and "savedWidths[key]" in APP)
    check("每张表有「列设置」工具条与菜单",
          "table-layout-bar" in APP and "table-layout-btn" in APP
          and "function tlOpenMenu(table, anchor)" in APP
          and "function tlPaintMenu(table)" in APP)
    check("菜单支持勾选显隐/上移/下移/恢复本表/重置全部",
          "data-tl-toggle" in APP and "data-tl-move" in APP
          and "data-tl-reset" in APP and "data-tl-reset-all" in APP
          and "function tlToggleColumn(table, key, visible)" in APP
          and "function tlMoveColumn(table, key, delta)" in APP
          and "function tlResetTable(table)" in APP
          and "function tlResetAllTables()" in APP)
    check("至少保留一列可见（函数与 UI 双重限制）",
          "hidden.length >= all.length" in APP
          and "至少要保留一列可见" in APP
          and "visibleCount <= 1 ? ' disabled'" in APP)
    check("菜单 Esc 可关闭并归还焦点",
          "event.key === 'Escape'" in APP
          and "tlMenuAnchor.focus()" in APP)
    check("工具条放在横向滚动容器外面（不随表格滚动）",
          "info.wrap.parentNode.insertBefore(bar, info.wrap)" in APP)
    check("列宽拖动/键盘/双击沿用并通过列身份定位",
          "setAttribute('role', 'separator')" in APP
          and "setAttribute('aria-valuemin', String(TL_MIN_WIDTH))" in APP
          and "'dblclick'" in APP and "'mousedown'" in APP
          and "event.shiftKey ? 1 : 10" in APP
          and "tlSetColumnWidth(table, key, current + delta)" in APP)
    resize_body = _js_function_body("tlStartResize")
    check("拖动事件阻止冒泡/默认行为（不触发排序或行点击）",
          "event.stopPropagation()" in resize_body and "event.preventDefault()" in resize_body,
          "tlStartResize 未 stopPropagation")
    check("表格宽度随可见列总和同步（超出容器才横向滚动）",
          "function tlSyncTableWidth(table)" in APP
          and "Math.ceil(sum) + 'px'" in APP
          and "info.widths[key] > info.widths[widest]" in APP)
    check("宽度写 th 内联样式（不用 colgroup，CSS 隐藏列不错位）",
          "document.createElement('colgroup')" not in APP
          and "column.th.style.width = width + 'px'" in APP)
    check("默认宽度取自动布局自然宽度（双击/恢复默认可回到初值）",
          "const defaults = {};" in APP
          and "th.getBoundingClientRect().width" in APP
          and "info.defaults[key] || TL_MIN_WIDTH" in APP)
    check("≤1024 卡片模式回退默认布局（teardown，无把手/工具条）",
          "window.matchMedia('(max-width: 1024px)')" in APP
          and "function tlTeardownTable(table)" in APP
          and "if (compact) {" in APP
          and "if (tlIsCompact()) return false;" in APP)
    check("列宽持久化+菜单样式：固定布局 / col-resize 光标 / 深色可读",
          re.search(r"table\.data\.col-resizable \{[^}]*table-layout: fixed", CSS) is not None
          and re.search(r"\.col-resize-handle \{[^}]*cursor: col-resize", CSS) is not None)
    colw_css = CSS.split("rc28：表头列宽可拖动", 1)
    check("布局样式不与粘性操作列冲突（操作列弹层不被裁）",
          len(colw_css) == 2
          and "position: sticky" in colw_css[1]
          and "td.cell-actions { overflow: visible; }" in colw_css[1],
          "缺少把手定位锚点或操作列 overflow 例外")
    menu_css = CSS.split("rc35：通用表格布局层", 1)
    check("列设置菜单用主题变量（深色主题下可读）",
          len(menu_css) == 2
          and "background: var(--panel);" in menu_css[1]
          and "color: var(--text);" in menu_css[1]
          and "#fff" not in menu_css[1].split(".table-layout-menu-foot", 1)[0],
          "菜单颜色硬编码，深色主题会不可读")
    check("卡片模式（≤1024）CSS 兜底隐藏把手与工具条",
          re.search(r"@media \(max-width: 1024px\)[\s\S]*?\.table-layout-bar \{ display: none",
                    CSS) is not None
          and re.search(r"@media \(max-width: 1024px\)[\s\S]*?\.col-resize-handle \{ display: none",
                        CSS) is not None,
          "styles.css 缺 ≤1024 兜底规则")

    # ---- rc35：纯函数单测式断言（node 可用时真跑；node 缺失时跳过） ------
    def _js_function_text(name: str) -> str:
        match = re.search(
            r"  function " + re.escape(name) + r"\([^)]*\) \{[\s\S]*?\n  \}\n", APP)
        return match.group(0) if match else ""

    node = shutil.which("node")
    if not node:
        check("列宽/显隐/列序纯函数单测（node 不可用，跳过）", True, "node not found")
    else:
        fn_texts = "\n".join(_js_function_text(name) for name in
                             ("tlClampWidth", "tlColumnKeys", "tlResolveOrder",
                              "tlResolveHidden", "tlResolveWidths"))
        script = (
            fn_texts + "\n"
            "var bad = [];\n"
            "var keys = tlColumnKeys(['状态', '状态', '']);\n"
            "if (JSON.stringify(keys) !== JSON.stringify(['状态', '状态#2', '@col3'])) bad.push('keys=' + JSON.stringify(keys));\n"
            "var order = tlResolveOrder(['a', 'b', 'c'], ['c', 'a']);\n"
            "if (JSON.stringify(order) !== JSON.stringify(['c', 'a', 'b'])) bad.push('order=' + JSON.stringify(order));\n"
            "var widths = tlResolveWidths(['b', 'a'], { a: 300 }, [100, 200]);\n"
            "if (widths.b !== 100 || widths.a !== 300) bad.push('widths=' + JSON.stringify(widths));\n"
            "var hidden = tlResolveHidden(['a', 'b', 'c'], ['a', 'b', 'c']);\n"
            "if (hidden.length !== 2 || hidden[0] !== 'b' || hidden[1] !== 'c')"
            " bad.push('hidden=' + JSON.stringify(hidden));\n"
            "if (bad.length) { console.log('TLJS_BAD ' + bad.join(' | ')); process.exit(1); }\n"
            "console.log('TLJS_OK');\n"
        )
        try:
            run = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30)
            out = (run.stdout or "") + (run.stderr or "")
        except Exception as err:  # noqa: BLE001
            out = "node error: %s" % err
        check("列宽/显隐/列序纯函数单测（node 真跑）",
              "TLJS_OK" in out, out[:300])



    # ---- rc35：提交规范页可看实际改动 + 只看我的 + 提交卫生权限门 ----------
    # 生产截图三处：质量页只能看文字不能跳；管理员不能只看自己；普通账户打开
    # 「提交卫生」看到两块“权限不足+重试”（根因：卫生页的 audit* 函数与审计日志
    # 页重名，被后定义的 /audit 版本覆盖，先吃 403；第二块来自管理员端点）。
    diff_link_body = _js_function_body("qualityCommitDiffLink")
    check("提交差异入口是带 href 的真链接（中键/右键可复制）",
          "<a class=\"btn btn-sm btn-ghost" in diff_link_body
          and "href=" in diff_link_body and "data-act=\"commit-diff\"" in diff_link_body,
          "qualityCommitDiffLink 不是 <a href> 或未复用 commit-diff")
    check("差异链接是 quality 深链并带 repo/rev",
          "hashFor('quality'" in diff_link_body and "rev: rev" in diff_link_body
          and "data-repo=" in diff_link_body and "data-rev=" in diff_link_body)
    diff_row_funcs = ("qualityActionsHTML", "qualityUnknownHTML", "qualityAppealsHTML")
    missing_diff_rows = [name for name in diff_row_funcs
                         if "qualityCommitDiffLink(item)" not in _js_function_body(name)]
    check("全部低质量/欠账/待复核/申诉行都有查看差异",
          not missing_diff_rows, "缺: " + ", ".join(missing_diff_rows))
    trend_body = _js_function_body("qualityTrendHTML")
    check("每日趋势行给当天提交入口（聚合行无法单条 diff）",
          "hashFor('commits'" in trend_body and "查看当日提交" in trend_body)
    check("复制评审链接复用既有 commit-review-copy",
          "data-act=\"commit-review-copy\"" in _js_function_body("qualityCommitCopyBtn"))
    check("差异深链载入后自动打开抽屉",
          "openCommitDiffDrawer(autoRepo, autoRev)" in _js_function_body("viewCommitQuality"))
    check("带 data-act 的链接左键交给动作处理器（新标签仍走 href）",
          "if (link.hasAttribute('data-act')) return;" in APP)
    # 后端 /commit-quality 的 item 没有 files/added/removed：前端不编造改动量。
    quality_rows = "".join(_js_function_body(name) for name in
                           ("qualityLowHTML", "qualityDebtsHTML", "qualityUnknownHTML"))
    check("API 未返回改动文件/增删行时不编造", "item.files" not in quality_rows,
          "质量页在展示 API 没给的 item.files")

    check("质量页 URL 接受 mine=1",
          "mine: query.get('mine') === '1'" in _js_function_body("qualityFiltersFromRoute"))
    quality_api_body = _js_function_body("qualityApiPath")
    check("只看我的=author 当前登录用户（与 days/repo 叠加）",
          "filters.mine ? mineAuthor : filters.author" in quality_api_body
          and "params.set('author', author)" in quality_api_body
          and "params.set('repo', filters.repo)" in quality_api_body)
    quality_hash_body = _js_function_body("qualityHash")
    check("mine=1 写进 hash 且与作者过滤互斥",
          "mine: filters.mine ? '1' : ''" in quality_hash_body
          and "author: filters.mine ? '' : filters.author" in quality_hash_body)
    quality_view_body = _js_function_body("viewCommitQuality")
    check("筛选区有「只看我的」开关（普通账户固定本人）",
          'id="quality-mine"' in quality_view_body and "只看我的" in quality_view_body
          and "if (viewer) qualityFilters.mine = true;" in quality_view_body)
    check("切换开关即时重载并写回 URL",
          "function qualityMineState" in APP and "function syncQualityMineControls" in APP
          and "mine: qualityMineState()" in _js_function_body("bindQualityFilters"))
    check("结果区标明当前只看我的",
          "只看我的：作者 = " in _js_function_body("qualityResultsHTML"))

    hygiene_filters_body = _js_function_body("hygieneFiltersFromRoute")
    check("提交卫生有独立筛选/URL/API 函数（不再与审计日志重名）",
          "mine: query.get('mine') === '1'" in hygiene_filters_body
          and "function hygieneApiPath(" in APP and "function hygieneHash(" in APP
          and "api(hygieneApiPath(auditFilters))" in _js_function_body("loadCommitAudit"))
    admin_routes = re.search(r"const adminOnlyRoutes = \[(.*?)\];", APP, re.S)
    check("hygiene 不在管理员专属路由清单（本人始终可见自己的数据）",
          admin_routes is not None and "'hygiene'" not in admin_routes.group(1))
    check("导航过滤函数存在并被守卫/命令面板/最近访问复用",
          "function routeVisibleForRole(" in APP
          and "if (!routeVisibleForRole(route.name))" in APP
          and "routeVisibleForRole(routeNameFromHash(item.hash))" in APP
          and "!routeVisibleForRole(name)" in _js_function_body("recordRecentPage"))
    check("普通账户侧栏可见提交卫生入口（仅 role=none 隐藏）",
          "$$('.nav-link[data-nav=\"hygiene\"]').forEach((link) => {" in APP
          and "link.hidden = !(state.me && state.me.role && state.me.role !== 'none');" in APP)
    hygiene_guard_body = _js_function_body("viewHygiene")
    check("普通账户直接访问提交卫生按 viewer 分支渲染（无管理员 early-return）",
          "if (!isAdminPlus())" not in hygiene_guard_body
          and "const viewer = !isAdminPlus();" in hygiene_guard_body)
    check("普通账户不渲染/不请求提交拦截统计（管理员区块按 viewer 隐藏）",
          "if (!viewer) await loadPrecommitAudit();" in hygiene_guard_body
          and "hygieneNoPermissionHTML" not in APP)
    check("普通账户不再请求管理员端点",
          "if (!isAdminPlus()) { box.innerHTML = ''; return; }" in _js_function_body("loadPrecommitAudit"))
    check("个人中心普通账户也可查看自己的提交卫生",
          "'查看全部' : '查看我的'" in _js_function_body("meHygienePanelHTML"))

    # rc81：审批页超时口径跟随「权限审批时效」；已到期申请要有筛选与出口。
    request_view_body = _js_function_body("viewRequests")
    check("我的申请含「已到期」筛选", "['expired', '已到期']" in request_view_body)
    check("已到期申请提供再次申请入口",
          "item.state === 'expired'" in _js_function_body("requestRowsHTML"))
    check("页头超时说明按配置显示而非写死 24 小时",
          "slaHint" in request_view_body and "可在「权限审批时效」调整" in request_view_body)
    check("统计卡片按配置的限时显示",
          "stats.sla_pending_hours" in _js_function_body("requestStatsHTML"))

    failed = [(name, detail) for name, ok, detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + detail + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
