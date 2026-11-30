/* ==========================================================================
 * vsadmin · VisualSVN 管理控制台（纯前端 SPA）
 *
 * 约定：
 *   - 无框架、无构建、无外链；所有事件通过 addEventListener / data-act 委托绑定，
 *     满足 `script-src 'self'` 的严格 CSP（无内联 <script>、无 on* 属性）。
 *   - 所有服务端与用户数据渲染前必须经过 esc()。
 *   - 所有请求携带 X-VSVN-Console: 1（后端对非 GET 请求做 CSRF 校验）。
 *   - 主题通过 CSS light-dark() + <html data-theme> 实现，跟随系统并持久化。
 * ========================================================================== */
'use strict';

(function () {
  /* ======================================================================
   * 区块 1：常量
   * ==================================================================== */
  // NativeShell serves the SPA from /!/; use that as a fallback if config.js
  // failed to load, otherwise the SPA would call /admin/api (not proxied) and
  // fall back to the form-login screen after a successful Basic prompt.
  const NATIVE_SHELL_PATH = location.pathname.indexOf('/!/') === 0;
  // Under /!/ the API and assets are always the proxied ones. Do not trust a
  // stale inline config (old partial installs set HASH_MODE=false and
  // API_ROOT=/admin/api), which caused the form-login/extra-Basic loop.
  const API_ROOT = NATIVE_SHELL_PATH ? '/!/api' : (window.__VSVSN_API_ROOT__ || '/admin/api');
  const ASSET_BASE = NATIVE_SHELL_PATH ? '/!/static' : (window.__VSVSN_ASSET_BASE__ || '/admin/static');
  const HASH_MODE = NATIVE_SHELL_PATH || window.__VSVSN_HASH_MODE__ === true;
  const THEME_KEY = 'slk-console-theme';
  // Unicode letters/numbers (Chinese included), no leading dot/underscore.
  const REPO_NAME_RE = /^[\p{L}\p{N}][\p{L}\p{N}._-]{0,63}$/u;
  const PAGE_SIZES = [20, 50, 100];
  const AUDIT_PAGE_SIZE = 50;
  const HISTORY_PAGE_SIZE = 20;
  // 与 backend config.SEARCH_PATH_BUDGET_MS（默认 6000）保持同一口径：深层搜索
  // 最多跑约 6 秒，到点提前返回并置 partial。前端文案只说这个预算，不另造“较慢”。
  const DEEP_SEARCH_BUDGET_LABEL = '最多约 6 秒，超时提前返回';

  const ROLE_LABELS = { superadmin: '超级管理员', admin: '管理员', viewer: '普通账户', none: '无权限' };

  const NAV_LABELS = {
    notices: '通知中心',
    'access-review': '权限复核',
    highrisk: '高危复核',
    'access-audit': '访问审计',
    sla: '权限审批时效',
    lifecycle: '账户看板',
    'production-import': '生产导入',
    assets: '资产报表',
    backups: '备份策略',
    handovers: '交接记录',
    requests: '权限申请',
    groups: '分组',
    commits: '提交审计',
    quality: '提交规范',
    hygiene: '提交卫生',
    'quality-report': '质量周报',
    'quality-settings': '质量判定设置',
    'settings': '设置中心',
    'doc-completeness': '产品资料完整性',
    'delivery-readiness': '交付就绪度',
    starred: '收藏与最近',
    grant: '批量授权',
    me: '个人中心',
    overview: '概览',
    repos: '仓库',
    recycle: '回收站',
    audit: '审计日志',
    admins: '管理员',
    users: '账户',
    system: '系统健康',
    search: '全局搜索',
    notfound: '页面不存在',
  };

  const REPO_TABS = {
    overview: { label: '概览', icon: 'grid' },
    files: { label: '文件', icon: 'folder' },
    history: { label: '提交历史', icon: 'clock' },
    access: { label: '权限', icon: 'lock' },
    hooks: { label: '钩子', icon: 'terminal' },
    ops: { label: '运维', icon: 'archive' },
  };
  const REPO_TAB_ORDER = ['overview', 'files', 'history', 'access', 'hooks', 'ops'];
  const REPO_SORTS = { name: '名称', size: '大小', revision: '版本', changed: '最后修改' };

  const ACTION_LABELS = {
    create: ['创建', 'ok'],
    copy: ['复制', 'info'],
    rename: ['重命名', 'info'],
    delete: ['删除', 'danger'],
    'restore-backup': ['恢复备份', 'ok'],
    restore: ['恢复', 'ok'],
    purge: ['彻底删除', 'danger'],
    authz: ['授权', 'warn'],
    admin: ['管理员', 'brand'],
    user: ['账户', 'brand'],
    meta: ['描述', 'info'],
    hook: ['钩子', 'warn'],
    verify: ['校验', 'info'],
    backup: ['备份', 'brand'],
    dump: ['导出', 'info'],
    'authz-batch': ['授权（批量）', 'warn'],
    'verify-batch': ['校验（批量）', 'info'],
    'backup-restore': ['恢复备份', 'ok'],
    index: ['索引', 'info'],
    password: ['密码', 'brand'],
  };

  const HOOK_HINTS = {
    'pre-commit': '提交前触发，常用于校验提交信息或拦截不合规提交。',
    'post-commit': '提交完成后触发，常用于通知、构建或同步。',
    'start-commit': '提交开始前触发，可用于身份/路径的早期校验。',
    'pre-revprop-change': '修改版本属性前触发，未启用时禁止修改提交信息等属性。',
    'post-revprop-change': '版本属性修改后触发，常用于同步变更。',
    'pre-lock': '加锁前触发，可用于校验锁定权限。',
    'post-lock': '加锁成功后触发。',
    'pre-unlock': '解锁前触发。',
    'post-unlock': '解锁成功后触发。',
  };

  const RESULT_OPTIONS = [
    { value: '', label: '全部结果' },
    { value: 'ok', label: '成功' },
    { value: 'error', label: '失败' },
    { value: 'warn', label: '警告' },
  ];

  /* ======================================================================
   * 区块 2：状态
   * ==================================================================== */
  const state = {
    globalSearchDeep: false,
    me: null,
    users: null,
    usersAt: 0,
    templates: null,
    reposLite: null,
    theme: '',
    overview: { activityDays: 30, activity: null },
    reposList: null,
    repoDetail: null,
    repoHistory: { q: '', page: 1 },
    repoAccess: null,
    repoHooks: { name: '', items: [], selected: '' },
    auditActions: [],
    usersFilter: '',
    adminsFilter: '',
    globalSearch: { items: [], active: -1, seq: 0, open: false, query: '',
                    partial: false, scanned: 0, total: 0 },
    palette: { items: [], active: 0, lastFocus: null, remote: [], remoteSeq: 0 },
    reposListHash: '',
  };

  let routeToken = 0;
  let repoSeq = 0;
  let searchTimer = 0;
  let historyTimer = 0;
  let reposSearchTimer = 0;
  let reposIndexRetry = 0;
  let overviewIndexRetry = 0;
  let drawerSeq = 0;
  let lastModalFocus = null;
  let lastDrawerFocus = null;
  let formSeq = 0;
  let modalPreviousFocus = null;

  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  /* ======================================================================
   * 区块 3：基础工具
   * ==================================================================== */
  const ESC_MAP = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

  function esc(value) {
    return String(value === null || value === undefined ? '' : value).replace(/[&<>"']/g, (ch) => ESC_MAP[ch]);
  }

  function ico(name, cls) {
    return '<svg class="ico' + (cls ? ' ' + cls : '') + '" aria-hidden="true"><use href="#i-' + name + '"></use></svg>';
  }

  // Contextual help: a small "?" that shows a tooltip on hover/focus. Pure CSS
  // so it works under the /!/ CSP and needs no extra JS per placement.
  function helpTip(text) {
    return '<span class="help-tip" tabindex="0" role="note" aria-label="' +
      esc(text) + '" data-tip="' + esc(text) + '">?</span>';
  }

  function avatarText(name) {
    const text = String(name || '').trim();
    return text ? text.slice(0, 1).toUpperCase() : '?';
  }

  function serviceStateLabel(state) {
    const value = String(state || '');
    const upper = value.toUpperCase();
    if (upper === 'RUNNING') return '运行中';
    if (upper === 'STOPPED') return '已停止';
    if (!value) return '未知';
    if (upper.indexOf('UNKNOWN') === 0) return '未知';
    return value;
  }

  function roleLabel(role) {
    return ROLE_LABELS[role] || role || '未知';
  }

  function can(permission) {
    return Boolean(state.me && state.me.can && state.me.can[permission]);
  }

  /* Apache 访问日志里的 %U 是百分号编码的；旧库可能仍存着编码后的仓库/路径。
     后端已解码并回填，这里再做一次兜底，且绝不因非法编码抛错。 */
  function decodeUrlText(value) {
    let text = String(value == null ? '' : value);
    for (let round = 0; round < 2; round += 1) {
      if (!/%[0-9a-fA-F]{2}/.test(text)) break;
      try {
        const next = decodeURIComponent(text);
        if (next === text) break;
        text = next;
      } catch (err) {
        break;
      }
    }
    return text;
  }

  const AUDIT_ACTION_LABELS = {
    'checkout-or-export': '检出/导出',
    'update': '更新',
    'commit': '提交',
    'list': '列目录',
    'get-file': '读取文件',
    'get-dir': '读取目录',
    'get-props': '读属性',
    'propfind': '属性查询',
    'get-locks': '读锁',
    'lock': '加锁',
    'unlock': '解锁',
    'create-lock': '加锁',
    'delete': '删除',
    '-': '认证失败',
    // console/audit rows (not SVN HTTP verbs)
    'login': '登录',
    'login-failed': '登录失败',
    'account-attr': '账户属性',
    'highrisk-approve': '高危审批',
    'user': '账户',
    'admin': '管理员',
    'repo': '仓库',
    'meta': '仓库描述',
    'authz': '权限',
    'authz-batch': '批量授权',
    'create': '创建',
    'copy': '复制',
    'rename': '重命名',
    'restore': '恢复',
    'purge': '彻底删除',
    'backup': '备份',
    'dump': '导出',
    'verify': '校验',
    'index': '索引',
    'password': '密码',
    'hook': '钩子',
  'hook-install': '钩子补装',
  'hook-install-all': '钩子批量补装',
  'quality-export': '提交规范导出',
  'quality-report-export': '质量周报导出',
    'offboard': '离场处置',
    'transfer': '移交',
    'sensitivity': '敏感级别',
    'state': '仓库状态',
    'profile': '资料',
    'grant': '授权',
    'role': '角色',
    'import': '批量导入',
    'disable': '停用',
    'enable': '恢复',
    'batch-disable': '批量停用',
    'password-reset': '重置密码',
    'login-scan': '登录扫描',
    'status': '状态查询',
    'switch': '切换版本',
    'log': '读日志',
    'report': 'REPORT 请求',
    'options': 'OPTIONS',
    'mkcol': '建目录',
    'copy': '复制',
    'move': '移动',
    'put': '写文件',
    'post': '提交请求',
    'account-owner': '账户负责人',
    'asset-report': '资产报表',
    'backup-integrity': '备份完整性',
    'denied': '拒绝',
    'export': '导出',
    'group': '分组',
    'highrisk-request': '高危申请',
    'logout': '退出登录',
    'login-success': '登录成功',
    'offboard': '离场处置',
    'purge': '彻底删除',
    'restore-backup': '恢复备份',
    'backup-restore': '恢复备份',
    // rc27 P2：后端 store.audit() 的全部动作内部名都补中文展示名。下拉/表格只显示
    // 中文，option value 仍是内部名（筛选接口不变）；漏一个动作就会让管理员在
    // 「动作」下拉里看到 alert-clear、handover-apply 这类内部标识符。
    'access-retention': '访问审计保留期',
    'access-review': '权限复核',
    'account-batch': '批量账户操作',
    'account-expire': '账户到期',
    'account-renew': '账户续期',
    'alert-ack': '告警已读',
    'alert-clear': '清除告警',
    'api-token': 'API 令牌',
    'audit-appeal': '卫生申诉',
    'audit-publish-mode': '卫生公示模式',
    'audit-waive': '卫生核销',
    'backup-drill': '备份演练',
    'backup-policy': '备份策略',
    'batch-offboard': '批量离场',
    'commit-quality-appeal': '提交质量申诉',
    'commit-quality-verdict': '提交质量判定',
  'commit-quality-retry': '重判判定失败条目',
  'sla-settings': '审批时效限时设置',
  'commit-quality-adjudicate': '提交质量人工复核',
    'commit-quality-waive': '提交质量豁免',
    'commit-quality-wipe': '提交质量核销',
    'commit-review': '提交语义评审',
    'delivery-readiness': '交付就绪度',
    'doc-completeness': '资料完整性',
    'file-index': '文件索引',
    'group-repair': '分组修复',
    'handover-apply': '执行交接',
    'handover-inherit': '权限继承交接',
    'handover-inherit-approve': '批准继承交接',
    'handover-inherit-reject': '拒绝继承交接',
    'handover-inherit-request': '申请继承交接',
    'handover-rollback': '回滚交接',
    'highrisk-cancel': '取消高危复核',
    'highrisk-config': '高危复核配置',
    'highrisk-download': '高危导出下载',
    'highrisk-expire': '高危复核过期',
    'highrisk-reject': '拒绝高危复核',
    'login-blocked': '登录阻断',
    'maintenance-prune': '维护清理',
    'notice-prefs': '通知偏好',
    'notify-config': '通知配置',
    'production-import': '生产导入',
    'prune-audit': '审计清理',
    'quality-report': '质量周报',
    'quality-settings': '质量判定设置',
    'settings': '设置中心',
    'reminder-settings': '提醒设置',
    'repo-quota': '容量配额',
    'repo-sensitivity': '敏感级别',
    'repo-state': '仓库状态',
    'repo-tags': '仓库标签重算',
    'repo-transfer': '仓库迁移',
    'report-schedule': '报表计划',
    'report-schedule-run': '报表计划执行',
    'request-apply': '权限申请',
    'request-approve': '批准权限申请',
    'request-batch-approve': '批量批准申请',
    'request-batch-reject': '批量驳回申请',
    'request-expire': '申请过期',
    'request-expiring': '申请临期提醒',
    'request-overdue': '申请超时',
    'request-reject': '驳回权限申请',
    'request-remind': '催促审批',
    'request-renew': '申请续期',
    'request-revoke': '撤销申请',
    'request-transfer': '转移申请',
    'revprop-change': '提交日志修改',
    'session-revoke': '会话失效',
    'staging-cleanup': '清理暂存',
    'user-block': '临时封禁账户',
    'user-unblock': '解除临时封禁',
    'verify-batch': '批量校验',
    'webhook': '回调通知配置',
    'webhook-test': '回调通知测试',
  };

  function auditActionLabel(action) {
    const raw = String(action || '').trim();
    if (!raw) return '—';
    // 访问审计里失败认证的 SVN-ACTION 可能是 '-'，不应直接显示横线
    if (raw === '-') return '认证失败';
    const mapped = AUDIT_ACTION_LABELS[raw.toLowerCase()];
    if (mapped) return mapped;
    // 未登记的新动作也不把英文内部标识直接扔给用户：保留原值便于排查，但加
    // 中文前缀，保证下拉/表格不出现纯英文标识（option value 仍是内部名）。
    return '其他操作（' + raw + '）';
  }

  // SVN-ACTION 是 "update /4.软件设计/trunk r116" 这种「动词 + 路径」格式：
  // 表格里只显示中文动词，完整内容放 title；否则一格塞满整条路径。
  function auditActionParts(action) {
    const raw = String(action || '').trim();
    if (!raw) return { verb: '', detail: '' };
    const space = raw.indexOf(' ');
    if (space < 0) return { verb: raw, detail: '' };
    return { verb: raw.slice(0, space), detail: raw.slice(space + 1).trim() };
  }

  function auditActionDisplay(action) {
    const parts = auditActionParts(action);
    return auditActionLabel(parts.verb || action);
  }

  const AUDIT_ACTION_OPTIONS = [
    ['', '全部动作'],
    ['checkout-or-export', '检出/导出'],
    ['update', '更新'],
    ['commit', '提交'],
    ['list', '列目录'],
    ['get-file', '读取文件'],
    ['get-dir', '读取目录'],
    ['get-props', '读属性'],
    ['get-locks', '读锁'],
    ['lock', '加锁'],
    ['unlock', '解锁'],
    ['status', '状态查询'],
    ['switch', '切换版本'],
    ['log', '读日志'],
    ['report', 'REPORT 请求'],
    ['options', 'OPTIONS'],
    ['mkcol', '建目录'],
    ['copy', '复制'],
    ['move', '移动'],
    ['delete', '删除'],
    ['propfind', '属性查询'],
    ['-', '认证失败'],
  ];

  function auditActionOptionsHTML(current) {
    const value = String(current || '').toLowerCase();
    const known = AUDIT_ACTION_OPTIONS.some(function (item) { return item[0] === value; });
    const options = AUDIT_ACTION_OPTIONS.map(function (item) {
      return '<option value="' + esc(item[0]) + '"' + (item[0] === value ? ' selected' : '') + '>' + esc(item[1]) + '</option>';
    });
    if (value && !known) {
      options.push('<option value="' + esc(current) + '" selected>' + esc(auditActionLabel(current)) + '（' + esc(current) + '）</option>');
    }
    return options.join('');
  }

  function isSuperadmin() {
    return Boolean(state.me && state.me.role === 'superadmin');
  }

  function isAdminPlus() {
    return Boolean(state.me && (state.me.role === 'admin' || state.me.role === 'superadmin'));
  }

  // 路由权限单一来源：页内守卫、侧栏、命令面板、最近访问共用一份清单，避免
  // “页面 403、入口还在”的两套判断。
  // hygiene 不在此列：公示三阶段里**本人始终可见自己的数据**（self 阶段仅本人+管理员），
  // 页内把管理员专属区块（公示模式切换、扫描、待处理申诉、提交拦截统计）按 data.viewer 隐藏。
  const adminOnlyRoutes = ['recycle', 'audit', 'system', 'users', 'grant',
    'access-review', 'access-audit', 'sla', 'assets', 'lifecycle'];
  const superOnlyRoutes = ['admins', 'groups', 'highrisk', 'backups',
    'handovers'];

  function routeVisibleForRole(name) {
    const routeName = String(name || '');
    if (adminOnlyRoutes.indexOf(routeName) !== -1 && !isAdminPlus()) return false;
    if (superOnlyRoutes.indexOf(routeName) !== -1 && !isSuperadmin()) return false;
    return true;
  }

  function routeNameFromHash(hash) {
    const raw = String(hash || '').replace(/^#\/?/, '').split(/[?/]/)[0];
    return raw || 'overview';
  }

  function clampInt(value, min, max, fallback) {
    const number = parseInt(value, 10);
    if (!Number.isFinite(number)) return fallback;
    return Math.max(min, Math.min(max, number));
  }

  function humanSize(bytes) {
    let value = Number(bytes) || 0;
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) {
      value /= 1024;
      unit += 1;
    }
    return unit === 0 ? Math.round(value) + ' B' : value.toFixed(1) + ' ' + units[unit];
  }

  function cleanServerTime(value) {
    const text = String(value || '').trim();
    if (!text) return '—';
    return text.replace(/\s+[+-]\d{4}$/, '');
  }

  function fmtDateTime(value, fallback) {
    const text = String(value || '').trim();
    if (!text) return fallback || '—';
    const date = new Date(text);
    if (Number.isNaN(date.getTime())) return text;
    const pad = (n) => String(n).padStart(2, '0');
    return (
      date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' + pad(date.getDate()) + ' ' +
      pad(date.getHours()) + ':' + pad(date.getMinutes()) + ':' + pad(date.getSeconds())
    );
  }

  function fmtDuration(totalSeconds) {
    const seconds = Math.max(0, Math.floor(Number(totalSeconds) || 0));
    const days = Math.floor(seconds / 86400);
    const hours = Math.floor((seconds % 86400) / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    const rest = seconds % 60;
    if (days) return days + ' 天 ' + hours + ' 小时';
    if (hours) return hours + ' 小时 ' + minutes + ' 分';
    if (minutes) return minutes + ' 分 ' + rest + ' 秒';
    return rest + ' 秒';
  }

  function niceCeil(value) {
    const target = Math.max(1, Math.ceil(Number(value) || 1));
    const power = Math.pow(10, Math.floor(Math.log10(target)));
    const ratio = target / power;
    const multiplier = ratio <= 1 ? 1 : ratio <= 2 ? 2 : ratio <= 5 ? 5 : 10;
    return Math.max(1, multiplier * power);
  }

  function percent(part, total) {
    const whole = Number(total) || 0;
    if (!whole) return 0;
    return Math.max(0, Math.min(100, (Number(part) || 0) / whole * 100));
  }

  function percentText(part, total) {
    const value = percent(part, total);
    return value >= 10 ? value.toFixed(0) : value.toFixed(1);
  }

  function roleBadge(role) {
    return '<span class="role-badge role-' + esc(role || 'none') + '">' + esc(roleLabel(role)) + '</span>';
  }

  function actionBadge(action) {
    const entry = ACTION_LABELS[action] ||
    [auditActionLabel(action) || action || '—', /fail|error|deny|reject/i.test(String(action || '')) ? 'danger' : 'info'];
    return '<span class="badge badge-' + entry[1] + '">' + esc(entry[0]) + '</span>';
  }

  function resultBadge(result) {
    const value = String(result || '').toLowerCase();
    if (value === 'ok') return '<span class="badge badge-ok">成功</span>';
    if (value === 'error') return '<span class="badge badge-danger">失败</span>';
    if (value === 'warn') return '<span class="badge badge-warn">警告</span>';
    // 权限拒绝的审计 result 是 "deny"（backend 审计写入值），中文页面上不能
    // 单独露出一格英文；仅做展示映射，查询参数仍用内部值。
    if (value === 'deny' || value === 'denied') return '<span class="badge badge-danger">拒绝</span>';
    return '<span class="badge badge-muted">' + esc(result || '—') + '</span>';
  }

  function accessLabel(value) {
    const level = String(value === null || value === undefined ? '' : value).toLowerCase();
    if (level === 'rw' || level === 'readwrite') return '读写';
    if (level === 'r' || level === 'read') return '只读';
    if (level === 'w' || level === 'write') return '可写';
    if (level === 'none') return '无权限';
    if (level === 'inherit' || level === '') return '继承';
    return String(value);
  }

  function accessBadge(value) {
    const level = String(value === null || value === undefined ? '' : value).toLowerCase();
    const label = esc(accessLabel(value));
    if (level === 'rw' || level === 'readwrite') return '<span class="badge badge-ok">' + label + ' rw</span>';
    if (level === 'r' || level === 'read') return '<span class="badge badge-info">' + label + ' r</span>';
    if (level === 'w' || level === 'write') return '<span class="badge badge-warn">' + label + ' w</span>';
    if (level === 'none') return '<span class="badge badge-danger">' + label + '</span>';
    if (level === 'inherit' || level === '') return '<span class="badge badge-muted">' + label + '</span>';
    return '<span class="badge badge-brand">' + label + '</span>';
  }

  function pathKindLabel(kind) {
    const value = String(kind || '').toLowerCase();
    if (value === 'dir' || value === 'directory') return '目录';
    if (value === 'file') return '文件';
    if (value === 'prop' || value === 'property') return '属性';
    return kind || '—';
  }

  function changeBadge(action) {
    const value = String(action || '').toUpperCase();
    if (value === 'A') return '<span class="change change-add" title="新增">新增</span>';
    if (value === 'M') return '<span class="change change-mod" title="修改">修改</span>';
    if (value === 'D') return '<span class="change change-del" title="删除">删除</span>';
    if (value === 'R') return '<span class="change change-rep" title="替换">替换</span>';
    return '<span class="change change-other" title="变更">' + esc(value || '?') + '</span>';
  }

  /* 复制给 SVN 客户端/检出命令用的绝对地址。
     不能用 new URL(...).href：它会把中文仓库名转成 %E4%BB%BF...，TortoiseSVN
     拿这个 URL 检出时会把百分号编码原样当成目录名（本地目录变成乱码）。
     SVN/TortoiseSVN 接受未编码的 UTF-8 地址，检出后的本地目录才是中文。 */
  function absoluteUrl(path) {
    const raw = String(path === null || path === undefined ? '' : path);
    if (!raw) return raw;
    if (/^[a-z][a-z0-9+.-]*:\/\//i.test(raw)) return raw;
    const origin = location.origin && location.origin !== 'null'
      ? location.origin
      : location.protocol + '//' + location.host;
    return origin + (raw.charAt(0) === '/' ? raw : '/' + raw);
  }

  // 仓库 URL 前缀（根部署为空串，/svn 部署则是 /svn）由后端从 Apache 的
  // SVNParentPath Location 推导后经 /me 下发；前端不许再写死 /svn，否则
  // 根部署（生产与实验室都是根部署）会把“恢复到 /svn/名称”写错位置。
  function repoUrlPrefix() {
    const value = String(state.me && state.me.repo_url_prefix !== undefined &&
      state.me.repo_url_prefix !== null ? state.me.repo_url_prefix : '').replace(/\/+$/, '');
    return value === '/' ? '' : value;
  }

  function svnPath(repo, path) {
    const repoName = String(repo || '');
    const prefix = repoUrlPrefix();
    let sub = String(path === null || path === undefined ? '/' : path);
    if (!sub.startsWith('/')) sub = '/' + sub;
    if (sub === '/') return prefix + '/' + repoName;
    return prefix + '/' + repoName + sub;
  }

  function highlight(text, query) {
    const raw = String(text === null || text === undefined ? '' : text);
    const needle = String(query || '');
    if (!needle) return esc(raw);
    const lower = raw.toLowerCase();
    const lowerNeedle = needle.toLowerCase();
    let out = '';
    let from = 0;
    let index = lower.indexOf(lowerNeedle);
    while (index !== -1) {
      out += esc(raw.slice(from, index));
      out += '<mark>' + esc(raw.slice(index, index + needle.length)) + '</mark>';
      from = index + needle.length;
      index = lower.indexOf(lowerNeedle, from);
    }
    return out + esc(raw.slice(from));
  }

  function sortAudit(rows) {
    return rows.slice().sort((a, b) => {
      const byTime = String(b.ts || '').localeCompare(String(a.ts || ''));
      if (byTime !== 0) return byTime;
      return (Number(b.id) || 0) - (Number(a.id) || 0);
    });
  }

  function failMessage(err) {
    const raw = err && err.message ? String(err.message) : '操作失败，请稍后重试';
    // 后端与兜底文案可能都带句号，历史 bug 曾出现「重试。。」；统一折叠成单个。
    return raw.replace(/[。.．]{2,}/g, '。').trim();
  }

  /* ======================================================================
   * 区块 4：主题（深色模式）
   * ==================================================================== */
  const darkQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  function storedTheme() {
    try {
      const value = window.localStorage.getItem(THEME_KEY);
      return value === 'light' || value === 'dark' ? value : '';
    } catch (err) {
      return '';
    }
  }

  function systemTheme() {
    return darkQuery && darkQuery.matches ? 'dark' : 'light';
  }

  function effectiveTheme() {
    return storedTheme() || systemTheme();
  }

  function updateThemeButton() {
    const button = document.getElementById('theme-btn');
    if (!button) return;
    const dark = effectiveTheme() === 'dark';
    button.setAttribute('aria-label', dark ? '切换到浅色模式' : '切换到深色模式');
    button.setAttribute('aria-pressed', dark ? 'true' : 'false');
    button.title = (dark ? '当前为深色模式，点击切换到浅色' : '当前为浅色模式，点击切换到深色') + '（也可在命令面板中选择跟随系统）';
  }

  function applyTheme() {
    document.documentElement.dataset.theme = storedTheme() || systemTheme();
    updateThemeButton();
  }

  function setTheme(theme) {
    let value = '';
    try {
      if (theme === 'light' || theme === 'dark') {
        window.localStorage.setItem(THEME_KEY, theme);
        value = theme;
      } else {
        window.localStorage.removeItem(THEME_KEY);
      }
    } catch (err) {
      /* 隐私模式等场景下 localStorage 不可用，仅本次生效 */
    }
    applyTheme();
    const label = value ? (value === 'dark' ? '深色模式' : '浅色模式') : '跟随系统';
    toast('外观已切换为' + label, 'info', 2200);
  }

  function toggleTheme() {
    setTheme(effectiveTheme() === 'dark' ? 'light' : 'dark');
  }

  function initTheme() {
    applyTheme();
    if (darkQuery) {
      const handler = () => {
        if (!storedTheme()) {
          applyTheme();
          const active = state.overview.activityDays;
          if (active) reRenderIfOverview();
        }
      };
      if (darkQuery.addEventListener) darkQuery.addEventListener('change', handler);
      else if (darkQuery.addListener) darkQuery.addListener(handler);
    }
  }

  function reRenderIfOverview() {
    if (parseRoute().name === 'overview' && state.me) onRoute();
  }

  /* ======================================================================
   * 区块 5：API 层
   * ==================================================================== */
  class ApiError extends Error {
    constructor(message, status, code) {
      super(message);
      this.name = 'ApiError';
      this.status = status || 0;
      this.code = code || '';
    }
  }

  // 系统设置的二次认证票据：只放内存，过期或不符就重新验证登录密码。
  const stepUpState = { token: '', expiresAt: 0 };
  let stepUpCancel = null;

  function stepUpRequired(err) {
    return Boolean(err && err.status === 403 && err.code === 'step_up_required');
  }

  async function ensureStepUp() {
    if (stepUpState.token && Date.now() < stepUpState.expiresAt) return true;
    return new Promise(function (resolve) {
      let settled = false;
      stepUpCancel = function () { if (!settled) { settled = true; resolve(false); } };
      openFormModal({
        title: '验证登录密码',
        subtitle: '系统设置能改模型、阈值与保留策略，需要再用当前账户的系统登录密码确认一次（10 分钟内有效）。',
        submitText: '验证并进入',
        body: '<div class="field"><label class="field-label" for="stepup-password">登录密码</label>' +
          '<input id="stepup-password" class="input" type="password" autocomplete="current-password" placeholder="当前账户的系统登录密码"></div>',
        onSubmit: async function (ctx) {
          const password = String((ctx.form.querySelector('#stepup-password') || {}).value || '');
          if (!password) throw new Error('请输入登录密码');
          const res = await api('/settings/unlock', { method: 'POST', body: { password: password } });
          stepUpState.token = res.token || '';
          stepUpState.expiresAt = Date.now() + Math.max(60, Number(res.ttl_seconds || 600)) * 1000;
          stepUpCancel = null;
          if (!settled) { settled = true; resolve(true); }
          closeModal(true);
        },
      });
    });
  }

  async function withStepUp(run) {
    try {
      return await run();
    } catch (err) {
      if (!stepUpRequired(err)) throw err;
      const ok = await ensureStepUp();
      if (!ok) throw new Error('已取消密码验证，设置未打开');
      return await run();
    }
  }

  async function api(path, options) {
    const opts = options || {};
    const method = opts.method || 'GET';
    const headers = { Accept: 'application/json', 'X-VSVN-Console': '1' };
    if (stepUpState.token && Date.now() < stepUpState.expiresAt) {
      headers['X-VSVN-Step-Up'] = stepUpState.token;
    }
    const init = { method: method, headers: headers, credentials: 'same-origin', cache: 'no-store' };
    if (opts.signal) init.signal = opts.signal;
    if (opts.body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    let response;
    try {
      response = await fetch(API_ROOT + path, init);
    } catch (err) {
      if (err && err.name === 'AbortError') throw new ApiError('请求已取消', 0);
      throw new ApiError('网络请求失败，请确认管理服务正在运行。', 0);
    }
    const text = await response.text();
    let data = null;
    if (text) {
      try {
        data = JSON.parse(text);
      } catch (err) {
        if (response.status === 401) {
          throw new ApiError('登录已过期或凭据无效，请刷新页面重新登录。', 401);
        }
        if (response.status === 403) {
          throw new ApiError('没有权限执行该操作（HTTP 403）。', 403);
        }
        throw new ApiError('服务器返回了无法解析的响应（HTTP ' + response.status + '）。', response.status);
      }
    }
    if (!response.ok || (data && data.ok === false)) {
      let message = (data && (data.error || data.message)) || '请求失败（HTTP ' + response.status + '）。';
      if (response.status === 401) message = '登录已过期或凭据无效，请刷新页面重新登录。';
      if (response.status === 503) message = '控制台服务暂不可用，请稍后重试或检查服务状态。';
      throw new ApiError(String(message), response.status, (data && data.code) || '');
    }
    return data && typeof data === 'object' ? data : {};
  }

  function settle(promise) {
    return promise.then(
      (data) => ({ ok: true, data: data }),
      (err) => ({ ok: false, error: err })
    );
  }

  function invalidateRepoCache() {
    state.reposLite = null;
    state.usersAt = 0;
  }

  async function ensureUsers(force) {
    if (state.users && !force && Date.now() - state.usersAt < 60000) return state.users;
    const data = await api('/users');
    state.users = Array.isArray(data.items) ? data.items : [];
    state.usersAt = Date.now();
    fillUsersDatalist();
    return state.users;
  }

  function fillUsersDatalist() {
    const list = document.getElementById('users-dl');
    if (!list) return;
    list.innerHTML = (state.users || []).map((name) => '<option value="' + esc(name) + '"></option>').join('');
  }

  /* 授权规则接受「账户」或「@组」：下拉必须把组也列出来，否则用户根本不知道
     有哪些组可用（只有账户列表时输入 @group1 只能靠记忆）。 */
  async function ensureGroupsData(force) {
    if (state.groupsData && !force && Date.now() - (state.groupsAt || 0) < 60000) return state.groupsData;
    const data = await api('/groups');
    state.groupsData = Array.isArray(data.items) ? data.items : [];
    state.groupsAt = Date.now();
    return state.groupsData;
  }

  function fillAccountsGroupsDatalist() {
    const list = document.getElementById('accounts-groups-dl');
    if (!list) return;
    const accounts = (state.users || []).map((name) => '<option value="' + esc(name) + '"></option>');
    const groups = (state.groupsData || []).map((group) =>
      '<option value="' + esc('@' + (group.name || '')) + '">' + esc('@' + (group.name || '')) + ' · 组</option>');
    list.innerHTML = accounts.concat(groups).join('');
  }

  async function ensureGrantAccountOptions() {
    try {
      await Promise.all([
        ensureUsers().catch(() => []),
        can('create') ? ensureGroupsData().catch(() => []) : Promise.resolve([]),
      ]);
    } catch (err) { /* 下拉失败不影响手填 */ }
    fillAccountsGroupsDatalist();
  }

  async function ensureTemplates(force) {
    if (state.templates && !force) return state.templates;
    const data = await api('/templates');
    state.templates = Array.isArray(data.items) ? data.items : [];
    return state.templates;
  }

  async function ensureReposLite(force) {
    if (state.reposLite && !force && Date.now() - (state.reposLiteAt || 0) < 60000) return state.reposLite;
    const data = await api('/repos?page=1&size=200&sort=name&order=asc');
    state.reposLite = Array.isArray(data.items) ? data.items : [];
    state.reposLiteAt = Date.now();
    return state.reposLite;
  }

  /* ======================================================================
   * 区块 6：通知、剪贴板与忙碌态
   * ==================================================================== */
  function toast(message, type, ttl) {
    const root = document.getElementById('toast-root');
    if (!root) return;
    const kind = type || 'info';
    const element = document.createElement('div');
    element.className = 'toast toast-' + kind;
    const iconName = kind === 'success' ? 'check' : kind === 'error' ? 'alert' : 'info';
    element.innerHTML = ico(iconName) + '<div class="toast-msg"></div>' +
      '<button type="button" class="toast-x" aria-label="关闭通知">' + ico('x') + '</button>';
    element.querySelector('.toast-msg').textContent = String(message === null || message === undefined ? '' : message);
    root.appendChild(element);
    let timer = 0;
    const dismiss = () => {
      window.clearTimeout(timer);
      element.classList.remove('show');
      window.setTimeout(() => element.remove(), 220);
    };
    element.querySelector('.toast-x').addEventListener('click', dismiss);
    window.requestAnimationFrame(() => window.requestAnimationFrame(() => element.classList.add('show')));
    timer = window.setTimeout(dismiss, ttl || 4500);
  }

  async function copyText(text) {
    const value = String(text === null || text === undefined ? '' : text);
    if (!value) return false;
    // 测试/自动化验收用：允许注入一个“必定成功”的剪贴板实现（不改变真实浏览器行为）
    if (typeof window.__VSVSN_TEST_CLIPBOARD__ === 'function') {
      try { await window.__VSVSN_TEST_CLIPBOARD__(value); return true; } catch (err) { /* fall through */ }
    }
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
        return true;
      }
    } catch (err) {
      /* 降级到 execCommand */
    }
    try {
      const area = document.createElement('textarea');
      area.value = value;
      area.setAttribute('readonly', '');
      area.style.position = 'fixed';
      area.style.top = '-1000px';
      area.style.opacity = '0';
      document.body.appendChild(area);
      area.select();
      area.setSelectionRange(0, value.length);
      const ok = document.execCommand('copy');
      area.remove();
      return ok;
    } catch (err) {
      return false;
    }
  }

  async function copyAndToast(text, label, node) {
    const value = String(text === null || text === undefined ? '' : text);
    const ok = await copyText(value);
    if (ok) {
      toast((label || '已复制到剪贴板') + '：' + value, 'success', 3200);
      if (node && node.tagName === 'BUTTON') {
        const original = node.dataset.copyOriginal || node.innerHTML;
        node.dataset.copyOriginal = original;
        node.textContent = '已复制';
        node.classList.add('is-copied');
        window.setTimeout(function () {
          if (!node.isConnected) return;
          node.innerHTML = original;
          node.classList.remove('is-copied');
        }, 1500);
      }
      return;
    }
    // 字段名按内容类型显示（仓库地址/文件路径/SVN 路径/检出命令），不再一律写“SVN 地址”
    const fieldLabel = String(label || '内容').replace(/^已复制/, '').replace(/到剪贴板$/, '').trim() || '内容';
    const insecure = !window.isSecureContext;
    const hint = insecure
      ? '<p class="hint hint-warn" id="manual-copy-insecure">当前是 HTTP（非安全上下文），浏览器禁止网页自动写剪贴板；' +
        '已自动选中文本，请按 Ctrl+C 复制。建议给控制台启用 HTTPS 以恢复一键复制。</p>'
      : '<p class="hint">已自动选中，按 Ctrl+C 复制。</p>';
    openFormModal({
      title: '无法自动复制，请手动复制',
      subtitle: insecure ? 'HTTP 页面需要手动复制（文本已选中）' : '浏览器未授予剪贴板权限（文本已选中）',
      submitText: '关闭',
      body: '<div class="field"><label class="field-label" for="manual-copy-text">' + esc(fieldLabel) +
        '</label><textarea id="manual-copy-text" class="input mono" rows="2" readonly>' +
        esc(value) + '</textarea></div>' + hint,
      async onSubmit() { closeModal(true); },
    });
    const input = document.getElementById('manual-copy-text');
    if (input) { input.focus(); input.select(); }
  }

  function setBusy(button, busy, label) {
    if (!button) return;
    if (busy) {
      if (!button.dataset.originalHtml) button.dataset.originalHtml = button.innerHTML;
      button.disabled = true;
      button.innerHTML = '<span class="spinner"></span><span>' + esc(label || '处理中…') + '</span>';
    } else {
      button.disabled = false;
      if (button.dataset.originalHtml) {
        button.innerHTML = button.dataset.originalHtml;
        delete button.dataset.originalHtml;
      }
    }
  }

  /* ======================================================================
   * 区块 7：模态框与抽屉
   * ==================================================================== */
  function openModal(options) {
    const root = document.getElementById('modal-root');
    if (!root) return null;
    if (!root.hidden) closeModal(true);
    lastModalFocus = document.activeElement;
    const subtitle = options.subtitle ? '<p class="modal-sub">' + esc(options.subtitle) + '</p>' : '';
    const footer = options.footer ? '<footer class="modal-foot">' + options.footer + '</footer>' : '';
    const sizeClass = options.xl ? ' xl' : options.wide ? ' wide' : '';
    root.hidden = false;
    root.innerHTML =
      '<div class="modal-overlay" data-act="modal-close"></div>' +
      '<div class="modal-wrap' + sizeClass + '">' +
        '<section class="modal' + (options.danger ? ' modal-danger' : '') + '" role="dialog" aria-modal="true" aria-labelledby="modal-title">' +
          '<header class="modal-head">' +
            '<div><h2 class="modal-title" id="modal-title">' + esc(options.title) + '</h2>' + subtitle + '</div>' +
            '<button type="button" class="icon-btn" data-act="modal-close" aria-label="关闭对话框">' + ico('x') + '</button>' +
          '</header>' +
          '<div class="modal-body">' + (options.body || '') + '</div>' +
          footer +
        '</section>' +
      '</div>';
    modalPreviousFocus = document.activeElement;
    document.body.classList.add('modal-open');
    const appRoot = document.getElementById('app');
    if (appRoot) appRoot.inert = true;
    root.addEventListener('keydown', trapModalFocus);
    if (typeof options.onMount === 'function') options.onMount(root);
    const focusTarget =
      root.querySelector('.modal-body input:not([type="hidden"]):not(:disabled), ' +
        '.modal-body select:not(:disabled), .modal-body textarea:not(:disabled)') ||
      root.querySelector('.modal-foot .btn-primary, .modal-foot .btn-danger-solid') ||
      root.querySelector('.modal-head .icon-btn');
    if (focusTarget) window.setTimeout(() => { try { focusTarget.focus(); } catch (err) { /* ignore */ } }, 30);
    return root;
  }

  function modalFocusables(root) {
    return $$('.modal button:not([disabled]), .modal a[href], .modal input:not([disabled]):not([type="hidden"]), ' +
      '.modal select:not([disabled]), .modal textarea:not([disabled])', root).filter(function (el) {
      return !el.hidden && el.offsetParent !== null;
    });
  }

  // The palette already traps Tab; modal dialogs relied on aria-modal alone and
  // let keyboard focus escape to the dimmed page behind the overlay.
  function trapModalFocus(event) {
    if (event.key !== 'Tab') return;
    const root = document.getElementById('modal-root');
    const dialog = root && root.querySelector('.modal');
    if (!dialog) return;
    const focusables = modalFocusables(root);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (event.shiftKey) {
      if (active === first || !dialog.contains(active)) {
        event.preventDefault();
        try { last.focus(); } catch (err) { /* ignore */ }
      }
    } else if (active === last || !dialog.contains(active)) {
      event.preventDefault();
      try { first.focus(); } catch (err) { /* ignore */ }
    }
  }

  function closeModal(silent) {
    const root = document.getElementById('modal-root');
    if (!root) return;
    if (stepUpCancel) {
      const cancel = stepUpCancel;
      stepUpCancel = null;
      if (!silent) cancel();
    }
    const appRoot = document.getElementById('app');
    if (appRoot) appRoot.inert = false;
    if (root.hidden) {
      document.body.classList.remove('modal-open');
      return;
    }
    root.hidden = true;
    const restoreFocus = modalPreviousFocus;
    modalPreviousFocus = null;
    if (restoreFocus && document.contains(restoreFocus)) {
      window.setTimeout(function () { try { restoreFocus.focus(); } catch (err) { /* ignore */ } }, 10);
    }
    root.innerHTML = '';
    document.body.classList.remove('modal-open');
    if (!silent && lastModalFocus && document.body.contains(lastModalFocus)) {
      try { lastModalFocus.focus(); } catch (err) { /* ignore */ }
    }
    lastModalFocus = null;
  }

  function openFormModal(options) {
    formSeq += 1;
    const formId = 'console-form-' + formSeq;
    const submitClass = options.submitDanger ? 'btn-danger-solid' : 'btn-primary';
    return openModal({
      title: options.title,
      subtitle: options.subtitle,
      wide: options.wide,
      xl: options.xl,
      danger: options.submitDanger,
      body:
        '<form id="' + formId + '" class="modal-form" novalidate>' +
          (options.body || '') +
          '<p class="form-error" role="alert" aria-live="assertive" id="' + formId + '-error" hidden></p>' +
          '<div class="modal-foot">' +
            '<button type="button" class="btn btn-subtle" data-act="modal-close">取消</button>' +
            '<button type="submit" class="btn ' + submitClass + '">' + esc(options.submitText || '保存') + '</button>' +
          '</div>' +
        '</form>',
      onMount(root) {
        const form = root.querySelector('form');
        const errorBox = form.querySelector('.form-error');
        const submitBtn = form.querySelector('button[type="submit"]');
        const clearInvalid = () => {
          form.querySelectorAll('[aria-invalid="true"]').forEach(function (input) {
            input.removeAttribute('aria-invalid');
            if (input.dataset.formDescribedby === '1') {
              input.removeAttribute('aria-describedby');
              delete input.dataset.formDescribedby;
            }
          });
        };
        const showError = (message) => {
          errorBox.textContent = String(message || '操作失败');
          errorBox.hidden = false;
          clearInvalid();
          let invalid = Array.from(form.querySelectorAll('input, select, textarea'))
            .filter(function (input) { return !input.disabled && input.willValidate && !input.validity.valid; });
          if (!invalid.length) {
            // 自定义校验（novalidate）没有原生 invalid 时，用第一个空输入框作为提示目标
            invalid = Array.from(form.querySelectorAll('input, select, textarea'))
              .filter(function (input) {
                return !input.disabled && String(input.type || '') !== 'hidden' &&
                  !String(input.value || '').trim();
              }).slice(0, 1);
          }
          const marked = invalid;
          marked.forEach(function (input) {
            input.setAttribute('aria-invalid', 'true');
            input.setAttribute('aria-describedby', errorBox.id);
            input.dataset.formDescribedby = '1';
          });
          const target = marked[0] || errorBox;
          if (target === errorBox) errorBox.setAttribute('tabindex', '-1');
          try { target.focus({ preventScroll: false }); } catch (err) { /* ignore */ }
        };
        form.addEventListener('submit', async (event) => {
          event.preventDefault();
          if (submitBtn.disabled) return;
          errorBox.hidden = true;
          clearInvalid();
          setBusy(submitBtn, true, '正在处理…');
          try {
            await options.onSubmit({ form: form, showError: showError, submitBtn: submitBtn, root: root });
            // 保存类表单成功后默认关闭；只有需要在弹窗里继续展示逐条结果
            // （批量批准/拒绝、批量停用/导入）或自行接管关闭流程时才传 keepOpen。
            if (!options.keepOpen) closeModal(true);
          } catch (err) {
            showError(failMessage(err));
          } finally {
            setBusy(submitBtn, false);
          }
        });
        if (typeof options.onMount === 'function') {
          options.onMount({ form: form, root: root, showError: showError, submitBtn: submitBtn });
        }
      },
    });
  }

  function openConfirmModal(options) {
    const dangerNote = (options.danger && !options.reversible)
      ? '<div class="callout callout-danger"><strong>不可撤销</strong>：' +
        '此操作会立即生效且不能通过页面撤销，请确认影响面（可在审计日志追溯）。</div>'
      : '';
    openModal({
      title: options.title,
      danger: options.danger,
      body: dangerNote + '<div class="confirm-body">' + (options.message || '') + '</div>',
      footer:
        '<button type="button" class="btn btn-subtle" data-act="modal-close">取消</button>' +
        '<button type="button" class="btn ' + (options.danger ? 'btn-danger-solid' : 'btn-primary') + '" id="confirm-action">' +
          esc(options.confirmText || '确认') + '</button>',
      onMount(root) {
        const button = root.querySelector('#confirm-action');
        button.addEventListener('click', async () => {
          if (button.disabled) return;
          setBusy(button, true, '正在处理…');
          try {
            await options.onConfirm();
            closeModal(true);
          } catch (err) {
            toast(failMessage(err), 'error');
            setBusy(button, false);
          }
        });
      },
    });
  }

  function openDrawer(options) {
    const root = document.getElementById('drawer-root');
    if (!root) return null;
    lastDrawerFocus = document.activeElement;
    const subtitle = options.subtitle ? '<p class="drawer-sub">' + esc(options.subtitle) + '</p>' : '';
    root.hidden = false;
    root.innerHTML =
      '<div class="drawer-overlay" data-act="drawer-close"></div>' +
      '<aside class="drawer" role="dialog" aria-modal="true" aria-labelledby="drawer-title" tabindex="-1">' +
        '<header class="drawer-head">' +
          '<div><h2 class="drawer-title" id="drawer-title">' + ico(options.icon || 'repo') + ' ' + esc(options.title) + '</h2>' + subtitle + '</div>' +
          '<button type="button" class="icon-btn" data-act="drawer-close" aria-label="关闭详情">' + ico('x') + '</button>' +
        '</header>' +
        '<div class="drawer-body">' + (options.body || '') + '</div>' +
      '</aside>';
    document.body.classList.add('drawer-open');
    const panel = root.querySelector('.drawer');
    if (panel) window.setTimeout(() => { try { panel.focus(); } catch (err) { /* ignore */ } }, 20);
    return root;
  }

  function closeDrawer(updateHash) {
    const root = document.getElementById('drawer-root');
    if (!root || root.hidden) return;
    drawerSeq += 1;
    root.hidden = true;
    root.innerHTML = '';
    document.body.classList.remove('drawer-open');
    if (updateHash && /^#\/repos\/[^/?]+/.test(location.hash)) {
      try { history.replaceState(null, '', '/repo'); } catch (err) { /* ignore */ }
    }
    if (lastDrawerFocus && document.body.contains(lastDrawerFocus)) {
      try { lastDrawerFocus.focus(); } catch (err) { /* ignore */ }
    }
    lastDrawerFocus = null;
  }

  function drawerBody() {
    const root = document.getElementById('drawer-root');
    return root ? root.querySelector('.drawer-body') : null;
  }

  function closeOverlays() {
    closeModal(true);
    closeDrawer(false);
    closeSearchPanel();
    closePalette(false);
  }

  /* ======================================================================
   * 区块 8：通用视图片段
   * ==================================================================== */
  function setView(html) {
    const view = document.getElementById('view');
    if (view) view.innerHTML = html;
  }

  /* ======================================================================
   * 区块 8.5：通用表格布局层（列宽拖动 + 列自定义）
   *
   * 控制台里所有数据表（#view 与 #drawer-root 内的 table.data）都由这一层统一
   * 接管，不再逐表手写标记：
   *   - 表头右缘拖动把手改列宽（60～800px），双击复位本列，←/→ 微调 10px、
   *     Shift+←/→ 微调 1px；把手 role="separator"、可用 Tab 聚焦；
   *   - 每张表一个「列设置」工具条按钮：勾选显隐（至少保留一列）、上移/下移列序、
   *     恢复本表默认、重置全部表；菜单 Esc 关闭、点外部关闭，深色主题沿用主题变量；
   *   - 设置按「页面路由 + 表格定位 + 表头指纹」存 localStorage 的一个版本化键，
   *     刷新/切页/重新登录保持；列身份用表头文字而不是列序号，改列序后宽度不串列；
   *   - ≤1024px 是卡片布局（thead 被隐藏）：整表回退默认布局，不出现把手和工具条。
   * 表格会被各视图的 innerHTML 反复重绘，因此用 MutationObserver 自动接入，并在
   * 视口变化、<details> 展开时重新测量。
   * ==================================================================== */
  const TL_STORAGE_KEY = 'vsadmin.tableLayout';
  const TL_STORE_VERSION = 1;
  const TL_MIN_WIDTH = 60;
  const TL_MAX_WIDTH = 800;
  // 与 styles.css 卡片模式断点保持同一口径：两边任何一边改了，拖动开关都会对不上。
  const TL_CARD_QUERY = window.matchMedia ? window.matchMedia('(max-width: 1024px)') : null;
  let tlApplyTimer = 0;
  let tlApplyForce = false;
  let tlDrag = null;
  let tlMenu = null;
  let tlMenuTable = null;
  let tlMenuAnchor = null;
  let tlMenuOutside = null;
  let tlMenuKeyHandler = null;

  function tlIsCompact() {
    return !!(TL_CARD_QUERY && TL_CARD_QUERY.matches);
  }

  /* ---- 纯函数：列身份 / 顺序 / 宽度（tests 会抽出来做单测式断言） ---- */
  function tlClampWidth(value) {
    const width = Number(value);
    if (!isFinite(width) || width <= 0) return 60;
    return Math.max(60, Math.min(800, Math.round(width)));
  }

  // 列身份 = 表头文字：排序箭头、helpTip 的「?」先清掉；重复表头按出现次序加 #n；
  // 空表头（复选框列/操作列）用位置兜底 @colN。宽度和显隐都按这个身份存，
  // 因此调整列序后设置不会串到别的列。
  function tlColumnKeys(labels) {
    const seen = {};
    return (Array.isArray(labels) ? labels : []).map(function (label, index) {
      const base = String(label == null ? '' : label).trim() || ('@col' + (index + 1));
      const count = (seen[base] || 0) + 1;
      seen[base] = count;
      return count === 1 ? base : base + '#' + count;
    });
  }

  // 存储的列序只作为“优先顺序”：新出现的列按当前 DOM 顺序补到末尾。
  function tlResolveOrder(keys, savedOrder) {
    const all = Array.isArray(keys) ? keys : [];
    const result = [];
    const seen = {};
    (Array.isArray(savedOrder) ? savedOrder : []).forEach(function (key) {
      if (all.indexOf(key) !== -1 && !seen[key]) {
        result.push(key);
        seen[key] = true;
      }
    });
    all.forEach(function (key) {
      if (!seen[key]) {
        result.push(key);
        seen[key] = true;
      }
    });
    return result;
  }

  // 显隐至少保留一列：存进去的 hidden 全命中时放回第一列。
  function tlResolveHidden(menuKeys, savedHidden) {
    const all = Array.isArray(menuKeys) ? menuKeys : [];
    const hidden = [];
    (Array.isArray(savedHidden) ? savedHidden : []).forEach(function (key) {
      if (all.indexOf(key) !== -1 && hidden.indexOf(key) === -1) hidden.push(key);
    });
    if (all.length && hidden.length >= all.length) hidden.shift();
    return hidden;
  }

  // 宽度按列身份取：存的宽度只作用于同名那一列，不会按列序号串到别的列。
  function tlResolveWidths(keys, savedWidths, defaultWidths) {
    const all = Array.isArray(keys) ? keys : [];
    const out = {};
    all.forEach(function (key, index) {
      const saved = savedWidths && typeof savedWidths === 'object' ? Number(savedWidths[key]) : 0;
      const fallback = Array.isArray(defaultWidths) ? Number(defaultWidths[index]) : 0;
      const width = saved > 0 ? tlClampWidth(saved) : (fallback > 0 ? tlClampWidth(fallback) : 0);
      if (width > 0) out[key] = width;
    });
    return out;
  }

  function tlHashText(text) {
    let hash = 5381;
    const value = String(text || '');
    for (let index = 0; index < value.length; index += 1) {
      hash = ((hash * 33) ^ value.charCodeAt(index)) | 0;
    }
    return (hash >>> 0).toString(36);
  }

  function tlSignature(keys) {
    return tlHashText((Array.isArray(keys) ? keys.slice().sort() : []).join('\u0001'));
  }

  function tlTextLabel(element) {
    if (!element) return '';
    let text = String(element.textContent || '')
      .replace(/[\u25b2\u25bc\u2195]/g, ' ')
      .replace(/\s+/g, ' ')
      .replace(/[?？]\s*$/, '')
      .trim();
    // 复选框列/纯图标操作列没有文字：用可读的兜底名，菜单里不至于显示空行。
    if (!text && element.querySelector) {
      const input = element.querySelector('input[aria-label]');
      if (input) text = String(input.getAttribute('aria-label') || '');
      else if (element.querySelector('.actions-menu, button')) text = '操作';
      else if (element.classList && element.classList.contains('cell-check')) text = '选择';
    }
    return text;
  }

  /* ---- 持久化：一个版本化键，存宽度/显隐/列序 ---- */
  function tlReadStore() {
    try {
      const raw = JSON.parse(window.localStorage.getItem(TL_STORAGE_KEY) || 'null');
      if (raw && raw.v === TL_STORE_VERSION && raw.tables && typeof raw.tables === 'object') {
        return { v: TL_STORE_VERSION, tables: raw.tables };
      }
    } catch (err) {
      /* 键损坏 / 隐私模式：按空设置处理，不阻断页面 */
    }
    return { v: TL_STORE_VERSION, tables: {} };
  }

  function tlWriteStore(store) {
    try {
      window.localStorage.setItem(TL_STORAGE_KEY, JSON.stringify(store));
    } catch (err) {
      /* 隐私模式 / 配额满：本次生效即可 */
    }
  }

  function tlSaveTable(table) {
    const info = table && table.__tl;
    if (!info) return;
    const widths = {};
    info.keys.forEach(function (key) {
      if (info.widths[key] > 0) widths[key] = Math.round(info.widths[key]);
    });
    const store = tlReadStore();
    store.tables[info.key] = {
      widths: widths,
      hidden: info.hidden.slice(),
      order: info.order.slice(),
    };
    tlWriteStore(store);
  }

  /* ---- 表格定位与初始化 ---- */
  // 表 key 由「路由 + 稳定定位 + 表头指纹」组成：列序/显隐变化不影响指纹，
  // 同一页面里同构的两张表用最近的带 id 容器或 panel 标题区分。
  function tlTableLocator(table) {
    let node = table.parentElement;
    let depth = 0;
    // #app/#view 这类全站容器里的“第几张表”会随异步渲染顺序变化，不能当 key；
    // 只认更近的局部容器 id（如 #repos-results），否则退回 panel 标题。
    const genericIds = ['app', 'view', 'drawer-root', 'main', 'content', 'page'];
    while (node && depth < 12) {
      if (node.id && genericIds.indexOf(node.id) === -1) {
        const tables = Array.from(node.querySelectorAll('table.data'));
        const index = tables.indexOf(table);
        return '#' + node.id + ':' + (index < 0 ? 0 : index);
      }
      node = node.parentElement;
      depth += 1;
    }
    const panel = table.closest ? table.closest('.panel') : null;
    const titleEl = panel ? panel.querySelector('.panel-title') : null;
    const scope = panel || table.parentElement;
    let ordinal = 0;
    if (scope && scope.querySelectorAll) {
      ordinal = Array.from(scope.querySelectorAll('table.data')).indexOf(table);
      if (ordinal < 0) ordinal = 0;
    }
    return 'panel:' + tlTextLabel(titleEl) + ':' + ordinal;
  }

  function tlCellColumns(table, ths) {
    const rows = Array.from(table.querySelectorAll('tbody > tr'));
    const rowCells = [];
    const spanRows = [];
    rows.forEach(function (row) {
      const cells = Array.from(row.children).filter(function (cell) {
        return cell.tagName === 'TD' || cell.tagName === 'TH';
      });
      if (cells.length === ths.length) {
        rowCells.push({ row: row, cells: cells });
      } else if (cells.length === 1 && (Number(cells[0].getAttribute('colspan')) || 0) > 1) {
        spanRows.push({ cell: cells[0], colspan: Number(cells[0].getAttribute('colspan')) || 0 });
      }
    });
    return { rowCells: rowCells, spanRows: spanRows };
  }

  function tlInitTable(table) {
    if (!table || table.dataset.tlReady === '1') return false;
    if (tlIsCompact()) return false;
    if (!table.classList || !table.classList.contains('data')) return false;
    if (table.closest && (table.closest('.office') || table.closest('.doc-view') || table.closest('.md-body'))) {
      return false; // 文档/预览里的排版表格不是数据表
    }
    const headerRows = table.querySelectorAll('thead > tr');
    if (headerRows.length !== 1) return false; // 多行表头无法安全重排，跳过
    const ths = Array.from(table.querySelectorAll('thead > tr:first-child > th'));
    if (ths.length < 2) return false;
    // 折叠容器（<details>）里量不到宽度：先跳过，toggle 后再接入。
    if (!table.offsetWidth) return false;
    const labels = ths.map(tlTextLabel);
    const keys = tlColumnKeys(labels);
    const defaults = {};
    ths.forEach(function (th, index) {
      const width = th.getBoundingClientRect().width;
      if (width > 0) defaults[keys[index]] = Math.round(width);
    });
    // CSS 自己隐藏的列（如 ≤1200 隐藏的仓库描述列）不参与本层的宽度/显隐/把手。
    const menuKeys = keys.filter(function (key) { return (defaults[key] || 0) > 0; });
    if (menuKeys.length < 2) return false;

    const route = parseRoute();
    const storeKey = (route.name || 'unknown') + '>' + tlTableLocator(table) + '>' + tlSignature(keys);
    const saved = tlReadStore().tables[storeKey] || null;
    const order = tlResolveOrder(keys, saved && saved.order);
    const hidden = tlResolveHidden(menuKeys, saved && saved.hidden);
    // 当前视口被 CSS 隐藏的列（如 ≤1200 的仓库描述列）不在菜单里，但它之前被用户
    // 隐藏过时要保留在存储里，否则缩窗口再拖别的列会把它“忘掉”。
    (saved && Array.isArray(saved.hidden) ? saved.hidden : []).forEach(function (key) {
      if (keys.indexOf(key) !== -1 && menuKeys.indexOf(key) === -1 && hidden.indexOf(key) === -1) {
        hidden.push(key);
      }
    });
    const widths = tlResolveWidths(keys, saved && saved.widths,
      keys.map(function (key) { return defaults[key] || 0; }));
    const cells = tlCellColumns(table, ths);
    const columnByKey = {};
    keys.forEach(function (key, index) { columnByKey[key] = { key: key, th: ths[index] }; });
    const rowCells = cells.rowCells.map(function (entry) {
      const byKey = {};
      entry.cells.forEach(function (cell, index) {
        if (!byKey[keys[index]]) byKey[keys[index]] = cell;
      });
      return { row: entry.row, byKey: byKey };
    });
    table.__tl = {
      key: storeKey,
      table: table,
      keys: keys,
      order: order,
      hidden: hidden,
      widths: widths,
      defaults: defaults,
      menuKeys: menuKeys,
      columnByKey: columnByKey,
      rowCells: rowCells,
      spanRows: cells.spanRows,
      defaultsOrder: keys.slice(),
      wrap: table.closest ? table.closest('.table-wrap') : null,
      bar: null,
      button: null,
    };
    tlApplyOrderAndVisibility(table);
    tlMountTableTools(table);
    table.classList.add('col-resizable');
    table.dataset.tlReady = '1';
    tlSyncTableWidth(table);
    return true;
  }

  function tlApplyOrderAndVisibility(table) {
    const info = table && table.__tl;
    if (!info) return;
    const headerRow = table.querySelector('thead > tr');
    if (headerRow) {
      info.order.forEach(function (key) {
        const column = info.columnByKey[key];
        if (column) headerRow.appendChild(column.th);
      });
    }
    info.rowCells.forEach(function (entry) {
      info.order.forEach(function (key) {
        const cell = entry.byKey[key];
        if (cell) entry.row.appendChild(cell);
      });
    });
    info.menuKeys.forEach(function (key) {
      const column = info.columnByKey[key];
      if (!column) return;
      const display = info.hidden.indexOf(key) !== -1 ? 'none' : '';
      column.th.style.display = display;
      info.rowCells.forEach(function (entry) {
        if (entry.byKey[key]) entry.byKey[key].style.display = display;
      });
    });
    info.keys.forEach(function (key) {
      const column = info.columnByKey[key];
      const width = info.widths[key];
      if (!column) return;
      if ((info.defaults[key] || 0) > 0 && width > 0) column.th.style.width = width + 'px';
      else column.th.style.width = '';
    });
    const visibleCount = Math.max(1, info.menuKeys.length - info.hidden.length);
    (info.spanRows || []).forEach(function (entry) {
      if (entry.colspan >= info.menuKeys.length) entry.cell.setAttribute('colspan', String(visibleCount));
    });
  }

  function tlMountTableTools(table) {
    const info = table && table.__tl;
    if (!info) return;
    const bar = document.createElement('div');
    bar.className = 'table-layout-bar';
    const button = document.createElement('button');
    button.type = 'button';
    button.className = 'btn btn-sm btn-ghost table-layout-btn';
    button.setAttribute('aria-haspopup', 'dialog');
    button.setAttribute('aria-expanded', 'false');
    button.innerHTML = ico('grid') + ' 列设置';
    button.addEventListener('click', function (event) {
      event.preventDefault();
      event.stopPropagation();
      if (tlMenu && tlMenuTable === table) tlCloseMenu();
      else tlOpenMenu(table, button);
    });
    bar.appendChild(button);
    bar.__tlTable = table;
    if (info.wrap && info.wrap.parentNode) info.wrap.parentNode.insertBefore(bar, info.wrap);
    else if (table.parentNode) table.parentNode.insertBefore(bar, table);
    info.bar = bar;
    info.button = button;
    tlMountHandles(table);
  }

  function tlMountHandles(table) {
    const info = table && table.__tl;
    if (!info) return;
    Array.from(table.querySelectorAll('.col-resize-handle')).forEach(function (node) { node.remove(); });
    info.menuKeys.forEach(function (key) {
      if (info.hidden.indexOf(key) !== -1) return;
      const column = info.columnByKey[key];
      if (!column) return;
      const width = info.widths[key] || info.defaults[key] || TL_MIN_WIDTH;
      const handle = document.createElement('span');
      handle.className = 'col-resize-handle';
      handle.setAttribute('role', 'separator');
      handle.setAttribute('aria-orientation', 'vertical');
      handle.setAttribute('tabindex', '0');
      handle.setAttribute('aria-label', '调整「' + key + '」列宽（双击恢复默认，回车打开列设置）');
      handle.setAttribute('aria-valuemin', String(TL_MIN_WIDTH));
      handle.setAttribute('aria-valuemax', String(TL_MAX_WIDTH));
      handle.setAttribute('aria-valuenow', String(Math.round(width)));
      handle.title = '拖动调整列宽；双击恢复默认';
      handle.dataset.colKey = key;
      tlBindHandle(table, handle, key);
      column.th.appendChild(handle);
    });
  }

  function tlBindHandle(table, handle, key) {
    handle.addEventListener('mousedown', function (event) {
      if (event.button !== 0) return;
      tlStartResize(event, table, handle, key);
    });
    handle.addEventListener('dblclick', function (event) {
      event.preventDefault();
      event.stopPropagation();
      tlResetColumn(table, key);
    });
    handle.addEventListener('keydown', function (event) {
      const step = event.shiftKey ? 1 : 10;
      let delta = 0;
      if (event.key === 'ArrowLeft') delta = -step;
      else if (event.key === 'ArrowRight') delta = step;
      else if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        event.stopPropagation();
        const info = table.__tl;
        if (info && info.button) tlOpenMenu(table, info.button);
        return;
      } else {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      const info = table.__tl;
      if (!info) return;
      const current = info.widths[key] || info.defaults[key] || TL_MIN_WIDTH;
      tlSetColumnWidth(table, key, current + delta);
      tlSaveTable(table);
    });
  }

  function tlSetColumnWidth(table, key, width) {
    const info = table && table.__tl;
    if (!info || !info.columnByKey[key]) return TL_MIN_WIDTH;
    const value = tlClampWidth(width);
    info.widths[key] = value;
    info.columnByKey[key].th.style.width = value + 'px';
    tlSyncTableWidth(table);
    const handle = info.columnByKey[key].th.querySelector('.col-resize-handle');
    if (handle) handle.setAttribute('aria-valuenow', String(value));
    return value;
  }

  // 固定布局下 table 的 width 若仍是 auto/100%，浏览器会把“列宽总和超过容器”的部分
  // 均摊回各列，拖动的列只长一点点且不出横向滚动条（实测加 130px 只加 35px）。
  // 因此按“可见列宽总和与容器宽度的较大值”显式给表格宽度。
  function tlSyncTableWidth(table) {
    const info = table && table.__tl;
    if (!info) return;
    let sum = 0;
    info.menuKeys.forEach(function (key) {
      if (info.hidden.indexOf(key) !== -1) return;
      sum += info.widths[key] || 0;
    });
    const wrap = info.wrap;
    const available = wrap ? wrap.clientWidth : 0;
    const overflow = sum - available;
    if (overflow > 0 && overflow <= 3) {
      // 取整误差造成的 1~2px 溢出会把整表顶出一条假横向滚动条，从最宽列扣掉差值。
      let widest = '';
      info.menuKeys.forEach(function (key) {
        if (info.hidden.indexOf(key) !== -1) return;
        if (!widest || info.widths[key] > info.widths[widest]) widest = key;
      });
      if (widest) {
        info.widths[widest] = Math.max(TL_MIN_WIDTH, info.widths[widest] - overflow);
        info.columnByKey[widest].th.style.width = info.widths[widest] + 'px';
        const handle = info.columnByKey[widest].th.querySelector('.col-resize-handle');
        if (handle) handle.setAttribute('aria-valuenow', String(info.widths[widest]));
      }
      table.style.width = '100%';
      return;
    }
    table.style.width = overflow <= 0 ? '100%' : Math.ceil(sum) + 'px';
  }

  function tlResetColumn(table, key) {
    const info = table && table.__tl;
    if (!info) return;
    tlSetColumnWidth(table, key, info.defaults[key] || TL_MIN_WIDTH);
    tlSaveTable(table);
  }

  function tlStartResize(event, table, handle, key) {
    if (tlIsCompact()) return;
    event.preventDefault();
    event.stopPropagation();
    const info = table.__tl;
    if (!info) return;
    tlDrag = {
      table: table, handle: handle, key: key,
      startX: event.clientX,
      startWidth: info.widths[key] || info.defaults[key] || TL_MIN_WIDTH,
    };
    handle.classList.add('is-active');
    document.body.classList.add('col-resizing');
    document.addEventListener('mousemove', tlOnResizeMove);
    document.addEventListener('mouseup', tlOnResizeEnd);
  }

  function tlOnResizeMove(event) {
    if (!tlDrag) return;
    event.preventDefault();
    tlSetColumnWidth(tlDrag.table, tlDrag.key, tlDrag.startWidth + (event.clientX - tlDrag.startX));
  }

  function tlOnResizeEnd() {
    if (!tlDrag) return;
    const drag = tlDrag;
    tlDrag = null;
    document.removeEventListener('mousemove', tlOnResizeMove);
    document.removeEventListener('mouseup', tlOnResizeEnd);
    drag.handle.classList.remove('is-active');
    document.body.classList.remove('col-resizing');
    tlSaveTable(drag.table);
  }

  /* ---- 列设置菜单 ---- */
  function tlNeighborMenuKey(info, key, delta) {
    const position = info.order.indexOf(key);
    if (position < 0) return '';
    for (let index = position + delta; index >= 0 && index < info.order.length; index += delta) {
      const candidate = info.order[index];
      if (candidate !== key && info.menuKeys.indexOf(candidate) !== -1) return candidate;
    }
    return '';
  }

  function tlMenuRowsHTML(table) {
    const info = table.__tl;
    const visibleCount = info.menuKeys.length - info.hidden.length;
    return info.menuKeys.slice().sort(function (left, right) {
      return info.order.indexOf(left) - info.order.indexOf(right);
    }).map(function (key) {
      const hidden = info.hidden.indexOf(key) !== -1;
      const previous = tlNeighborMenuKey(info, key, -1);
      const next = tlNeighborMenuKey(info, key, 1);
      return '<li class="table-layout-col" data-col-key="' + esc(key) + '">' +
        '<label class="table-layout-check"><input type="checkbox" data-tl-toggle="1"' +
          (hidden ? '' : ' checked') + (!hidden && visibleCount <= 1 ? ' disabled' : '') +
          ' aria-label="显示列 ' + esc(key) + '"><span>' + esc(key) + '</span></label>' +
        '<span class="table-layout-move">' +
          '<button type="button" class="table-layout-move-btn" data-tl-move="-1" aria-label="上移 ' +
            esc(key) + '"' + (previous ? '' : ' disabled') + '>▲</button>' +
          '<button type="button" class="table-layout-move-btn" data-tl-move="1" aria-label="下移 ' +
            esc(key) + '"' + (next ? '' : ' disabled') + '>▼</button>' +
        '</span></li>';
    }).join('');
  }

  function tlPaintMenu(table) {
    const info = table && table.__tl;
    if (!tlMenu || !info) return;
    tlMenu.innerHTML =
      '<div class="table-layout-menu-head"><span>列设置</span>' +
        '<button type="button" class="table-layout-menu-close" data-tl-close="1" aria-label="关闭列设置">' +
          ico('x') + '</button></div>' +
      '<p class="table-layout-menu-tip">拖动表头右缘调列宽；这里控制显隐与顺序（至少保留一列）</p>' +
      '<ul class="table-layout-cols">' + tlMenuRowsHTML(table) + '</ul>' +
      '<div class="table-layout-menu-foot">' +
        '<button type="button" class="btn btn-sm btn-subtle" data-tl-reset="1">恢复本表默认</button>' +
        '<button type="button" class="btn btn-sm btn-ghost" data-tl-reset-all="1">重置全部表</button>' +
      '</div>';
    if (info.button) {
      tlMenuAnchor = info.button;
      info.button.setAttribute('aria-expanded', 'true');
    }
    tlPositionMenu(tlMenu, info.button || tlMenuAnchor);
  }

  function tlPositionMenu(menu, anchor) {
    if (!menu || !anchor || !anchor.getBoundingClientRect) return;
    const rect = anchor.getBoundingClientRect();
    const width = menu.offsetWidth || 300;
    const height = menu.offsetHeight || 320;
    let left = rect.right - width;
    left = Math.max(8, Math.min(left, window.innerWidth - width - 8));
    let top = rect.bottom + 6;
    if (top + height > window.innerHeight - 8) top = Math.max(8, rect.top - height - 6);
    menu.style.left = Math.round(left) + 'px';
    menu.style.top = Math.round(top) + 'px';
  }

  function tlOpenMenu(table, anchor) {
    const info = table && table.__tl;
    if (!info || !anchor) return;
    tlCloseMenu();
    const menu = document.createElement('div');
    menu.className = 'table-layout-menu';
    menu.setAttribute('role', 'dialog');
    menu.setAttribute('aria-label', '列设置');
    menu.addEventListener('click', tlOnMenuClick);
    menu.addEventListener('change', tlOnMenuChange);
    document.body.appendChild(menu);
    tlMenu = menu;
    tlMenuTable = table;
    tlMenuAnchor = anchor;
    anchor.setAttribute('aria-expanded', 'true');
    tlPaintMenu(table);
    const focusable = menu.querySelector('input, button');
    if (focusable) {
      try { focusable.focus(); } catch (err) { /* ignore */ }
    }
    tlMenuOutside = function (event) {
      if (!tlMenu) return;
      if (tlMenu.contains(event.target)) return;
      if (tlMenuAnchor && (event.target === tlMenuAnchor || tlMenuAnchor.contains(event.target))) return;
      tlCloseMenu();
    };
    tlMenuKeyHandler = function (event) {
      if (!tlMenu) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        tlCloseMenu();
        if (tlMenuAnchor) {
          try { tlMenuAnchor.focus(); } catch (err) { /* ignore */ }
        }
      }
    };
    document.addEventListener('mousedown', tlMenuOutside, true);
    document.addEventListener('keydown', tlMenuKeyHandler, true);
    window.addEventListener('resize', tlCloseMenu);
  }

  function tlCloseMenu() {
    if (!tlMenu) return;
    if (tlMenuAnchor) tlMenuAnchor.setAttribute('aria-expanded', 'false');
    if (tlMenuOutside) document.removeEventListener('mousedown', tlMenuOutside, true);
    if (tlMenuKeyHandler) document.removeEventListener('keydown', tlMenuKeyHandler, true);
    window.removeEventListener('resize', tlCloseMenu);
    tlMenu.remove();
    tlMenu = null;
    tlMenuTable = null;
    tlMenuAnchor = null;
    tlMenuOutside = null;
    tlMenuKeyHandler = null;
  }

  function tlMenuColumnFromEvent(event) {
    const li = event.target && event.target.closest ? event.target.closest('[data-col-key]') : null;
    return li ? li.getAttribute('data-col-key') : '';
  }

  function tlOnMenuClick(event) {
    const target = event.target;
    if (!target || !target.closest) return;
    if (target.closest('[data-tl-close]')) {
      event.preventDefault();
      tlCloseMenu();
      return;
    }
    if (target.closest('[data-tl-reset-all]')) {
      event.preventDefault();
      tlResetAllTables();
      return;
    }
    if (target.closest('[data-tl-reset]')) {
      event.preventDefault();
      if (tlMenuTable) tlResetTable(tlMenuTable);
      return;
    }
    const moveButton = target.closest('[data-tl-move]');
    if (moveButton && tlMenuTable) {
      event.preventDefault();
      tlMoveColumn(tlMenuTable, tlMenuColumnFromEvent(event), Number(moveButton.getAttribute('data-tl-move')) || 0);
    }
  }

  function tlOnMenuChange(event) {
    const input = event.target;
    if (!input || !input.dataset || input.dataset.tlToggle !== '1' || !tlMenuTable) return;
    tlToggleColumn(tlMenuTable, tlMenuColumnFromEvent(event), !!input.checked);
  }

  function tlToggleColumn(table, key, visible) {
    const info = table && table.__tl;
    if (!info || info.menuKeys.indexOf(key) === -1) return;
    const visibleCount = info.menuKeys.length - info.hidden.length;
    if (!visible && visibleCount <= 1) {
      toast('至少要保留一列可见', 'warn');
      return;
    }
    const index = info.hidden.indexOf(key);
    if (visible && index !== -1) info.hidden.splice(index, 1);
    if (!visible && index === -1) info.hidden.push(key);
    tlSaveTable(table);
    tlRefreshTable(table);
    tlPaintMenu(table);
  }

  function tlMoveColumn(table, key, delta) {
    const info = table && table.__tl;
    if (!info || !delta || info.menuKeys.indexOf(key) === -1) return;
    const neighbor = tlNeighborMenuKey(info, key, delta > 0 ? 1 : -1);
    if (!neighbor) return;
    const from = info.order.indexOf(key);
    const to = info.order.indexOf(neighbor);
    if (from < 0 || to < 0) return;
    info.order[from] = neighbor;
    info.order[to] = key;
    tlSaveTable(table);
    tlRefreshTable(table);
    tlPaintMenu(table);
  }

  function tlResetTable(table) {
    const info = table && table.__tl;
    if (!info) return;
    const store = tlReadStore();
    delete store.tables[info.key];
    tlWriteStore(store);
    tlRefreshTable(table);
    if (tlMenuTable === table) tlPaintMenu(table);
    toast('已恢复本表默认列设置', 'ok');
  }

  function tlResetAllTables() {
    tlWriteStore({ v: TL_STORE_VERSION, tables: {} });
    tlApplyAllTables(true);
    tlCloseMenu();
    toast('已重置全部表格的列设置', 'ok');
  }

  /* ---- 生命周期：收集、刷新、teardown ---- */
  function tlRefreshTable(table) {
    if (!table) return;
    tlTeardownTable(table);
    if (table.isConnected) tlInitTable(table);
  }

  function tlTeardownTable(table) {
    const info = table && table.__tl;
    if (!info) return;
    if (tlDrag && tlDrag.table === table) tlOnResizeEnd();
    const headerRow = table.querySelector('thead > tr');
    if (headerRow) {
      info.defaultsOrder.forEach(function (key) {
        const column = info.columnByKey[key];
        if (column) headerRow.appendChild(column.th);
      });
    }
    info.rowCells.forEach(function (entry) {
      info.defaultsOrder.forEach(function (key) {
        const cell = entry.byKey[key];
        if (!cell) return;
        entry.row.appendChild(cell);
        cell.style.display = '';
      });
    });
    info.keys.forEach(function (key) {
      const column = info.columnByKey[key];
      if (!column) return;
      column.th.style.width = '';
      column.th.style.display = '';
      const handle = column.th.querySelector('.col-resize-handle');
      if (handle) handle.remove();
    });
    (info.spanRows || []).forEach(function (entry) {
      if (entry.colspan) entry.cell.setAttribute('colspan', String(entry.colspan));
    });
    if (info.bar && info.bar.parentNode) info.bar.remove();
    table.classList.remove('col-resizable');
    table.style.width = '';
    delete table.dataset.tlReady;
    table.__tl = null;
  }

  function tlTableRoots() {
    return [document.getElementById('view'), document.getElementById('drawer-root')].filter(Boolean);
  }

  function tlCollectTables() {
    const tables = [];
    tlTableRoots().forEach(function (root) {
      Array.from(root.querySelectorAll('table.data')).forEach(function (table) {
        if (table.closest && (table.closest('.office') || table.closest('.doc-view') || table.closest('.md-body'))) return;
        tables.push(table);
      });
    });
    return tables;
  }

  function tlApplyAllTables(force) {
    if (tlDrag && !document.contains(tlDrag.table)) tlOnResizeEnd();
    if (tlMenu && tlMenuTable && !document.contains(tlMenuTable)) tlCloseMenu();
    // 视图切走后残留的工具条
    Array.from(document.querySelectorAll('.table-layout-bar')).forEach(function (bar) {
      const table = bar.__tlTable;
      if (!table || !document.contains(table)) bar.remove();
    });
    const compact = tlIsCompact();
    tlCollectTables().forEach(function (table) {
      if (compact) {
        tlTeardownTable(table);
        return;
      }
      if (force) tlTeardownTable(table);
      tlInitTable(table);
    });
  }

  function tlSchedule(force) {
    if (force) tlApplyForce = true;
    if (tlApplyTimer) return;
    tlApplyTimer = window.setTimeout(function () {
      tlApplyTimer = 0;
      const needForce = tlApplyForce;
      tlApplyForce = false;
      tlApplyAllTables(needForce);
    }, 0);
  }

  function tlHasNewTable(node) {
    if (!node || node.nodeType !== 1) return false;
    if (node.matches && node.matches('table.data')) return true;
    if (node.querySelector && node.querySelector('table.data')) return true;
    return false;
  }

  function initTableLayout() {
    if (window.MutationObserver) {
      const observer = new MutationObserver(function (mutations) {
        for (let index = 0; index < mutations.length; index += 1) {
          const target = mutations[index].target;
          if (target && target.closest &&
              (target.closest('table[data-tl-ready]') || target.closest('.table-layout-menu'))) {
            continue; // 本层自己的 DOM/显隐改动，不触发重新扫描
          }
          const added = mutations[index].addedNodes;
          for (let cursor = 0; cursor < added.length; cursor += 1) {
            if (tlHasNewTable(added[cursor])) {
              tlSchedule();
              return;
            }
          }
        }
      });
      tlTableRoots().forEach(function (root) {
        // class/hidden 变化用于“切 tab / 展开面板后表格才可见”的场景；自身布局
        // 写入的 style 不在监听范围，避免拖动时自触发。
        observer.observe(root, {
          childList: true, subtree: true, attributes: true,
          attributeFilter: ['class', 'hidden'],
        });
      });
    }
    window.addEventListener('resize', function () { tlSchedule(true); });
    if (TL_CARD_QUERY && TL_CARD_QUERY.addEventListener) {
      TL_CARD_QUERY.addEventListener('change', function () { tlSchedule(true); });
    }
    // <details> 展开后表格才可测量：toggle 不冒泡到普通监听，用捕获阶段接住。
    document.addEventListener('toggle', function () { tlSchedule(); }, true);
    tlSchedule();
  }

  function pageHead(title, descHtml, actionsHtml) {
    const desc = descHtml ? '<p class="page-desc">' + descHtml + '</p>' : '';
    const actions = actionsHtml ? '<div class="page-actions">' + actionsHtml + '</div>' : '';
    return '<div class="page-head"><div class="page-head-main"><h1 class="page-title">' + esc(title) + '</h1>' + desc + '</div>' + actions + '</div>';
  }

  function panelHead(title, subHtml, toolsHtml) {
    return '<div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">' + esc(title) + '</h2>' +
      (subHtml ? '<span class="panel-sub">' + subHtml + '</span>' : '') + '</div>' +
      (toolsHtml ? '<div class="panel-tools">' + toolsHtml + '</div>' : '') + '</div>';
  }

  function refreshButton(label) {
    return '<button type="button" class="btn btn-subtle" data-act="refresh">' + ico('refresh') + ' ' + esc(label || '刷新') + '</button>';
  }

  function newRepoButton() {
    return '<button type="button" class="btn btn-primary" data-act="new-repo">' + ico('plus') + ' 新建仓库</button>';
  }

  function emptyState(opts) {
    const action = opts.action ? '<div class="state-actions">' + opts.action + '</div>' : '';
    return '<div class="state-block"><div class="state-icon">' + ico(opts.icon || 'info') + '</div>' +
      '<h2 class="state-title">' + esc(opts.title || '暂无数据') + '</h2>' +
      (opts.desc ? '<p class="state-desc">' + esc(opts.desc) + '</p>' : '') + action + '</div>';
  }

  // Compact variant for table cells and tight slots: same icon vocabulary as
  // emptyState() so "nothing here" reads the same everywhere without a 44px block.
  function emptyStateInline(text, icon) {
    return '<div class="state-inline">' + ico(icon || 'info') + '<span>' + esc(text) + '</span></div>';
  }

  function skeletonCards(count) {
    return '<div class="stat-grid">' + Array.from({ length: count || 6 }, () =>
      '<div class="stat-card skeleton-card"><span class="skeleton sk-icon"></span>' +
      '<span class="skeleton sk-40"></span><span class="skeleton sk-60" style="height:20px"></span>' +
      '<span class="skeleton sk-30"></span></div>'
    ).join('') + '</div>';
  }

  function skeletonTable(rows) {
    const rowHtml = Array.from({ length: rows || 5 }, () =>
      '<div class="skeleton-row"><span class="skeleton"></span><span class="skeleton sk-60"></span>' +
      '<span class="skeleton"></span><span class="skeleton sk-40"></span><span class="skeleton sk-30"></span></div>'
    ).join('');
    return '<div class="skeleton-table">' + rowHtml + '</div>';
  }

  function loadingView(label, opts) {
    const options = opts || {};
    const cards = options.cards === false ? '' : skeletonCards(6);
    return '<div class="loading-head"><span class="spinner"></span><span>' + esc(label) + '</span></div>' +
      cards + '<div class="panel"><div class="panel-head"><span class="skeleton sk-title"></span></div>' +
      '<div class="skeleton-table">' + Array.from({ length: 5 }, () =>
        '<div class="skeleton-row"><span class="skeleton"></span><span class="skeleton sk-60"></span>' +
        '<span class="skeleton"></span><span class="skeleton sk-40"></span><span class="skeleton sk-30"></span></div>'
      ).join('') + '</div></div>';
  }

  function drawerLoading(label) {
    return '<div class="loading-head"><span class="spinner"></span><span>' + esc(label) + '</span></div>' +
      '<div class="skeleton-table" style="padding:0">' + Array.from({ length: 6 }, () =>
        '<div class="skeleton-row"><span class="skeleton"></span><span class="skeleton sk-60"></span>' +
        '<span class="skeleton"></span><span class="skeleton sk-40"></span><span class="skeleton sk-30"></span></div>'
      ).join('') + '</div>';
  }

  function inlineError(err, retryLabel) {
    const message = failMessage(err);
    return '<div class="state-block state-error state-error-inline">' +
      '<div class="state-icon">' + ico('alert') + '</div>' +
      '<p class="state-desc">' + esc(message) + '</p>' +
      '<div class="state-actions"><button type="button" class="btn btn-sm" data-act="refresh">' + ico('refresh') + ' ' + esc(retryLabel || '重试') + '</button></div></div>';
  }

  function renderError(err) {
    const message = failMessage(err);
    const status = err && err.status ? 'HTTP ' + err.status : '';
    setView(
      '<div class="state-block state-error">' +
        '<div class="state-icon">' + ico('alert') + '</div>' +
        '<h2 class="state-title">加载失败</h2>' +
        '<p class="state-desc">' + esc(message) + '</p>' +
        (status ? '<p class="state-code">' + esc(status) + '</p>' : '') +
        '<div class="state-actions">' +
          '<button type="button" class="btn btn-primary" data-act="refresh">' + ico('refresh') + ' 重试</button>' +
          '<a class="btn btn-subtle" href="#/repos">返回仓库列表</a>' +
        '</div>' +
      '</div>'
    );
  }

  function noPermissionState(action) {
    return '<div class="state-block">' +
      '<div class="state-icon">' + ico('lock') + '</div>' +
      '<h2 class="state-title">没有访问权限</h2>' +
      '<p class="state-desc">当前角色「' + esc(roleLabel(state.me && state.me.role)) + '」无法' + esc(action || '访问此页面') + '。请联系超级管理员调整角色。</p>' +
      '<div class="state-actions"><a class="btn btn-subtle" href="#/overview">返回概览</a></div>' +
      '</div>';
  }

  function notFoundBlock(title, desc) {
    return '<div class="state-block">' +
      '<div class="state-icon">' + ico('alert') + '</div>' +
      '<h2 class="state-title">' + esc(title || '页面不存在') + '</h2>' +
      '<p class="state-desc">' + esc(desc || '该地址没有对应的管理页面，可能链接已失效。') + '</p>' +
      '<div class="state-actions"><a class="btn btn-primary" href="#/overview">返回概览</a></div>' +
      '</div>';
  }

  /* ======================================================================
   * 区块 9：命令面板（Ctrl+K / Cmd+K）
   * ==================================================================== */
  function paletteCommands() {
    const items = [];
    const page = (label, hint, icon, hash) => ({
      group: '页面', label: label, hint: hint, icon: icon, hash: hash,
      keywords: label + ' ' + hint,
      run: () => go(hash),
    });
    items.push(page('概览', '仪表盘、活跃度与系统健康', 'grid', '#/overview'));
    items.push(page('仓库', '仓库列表、排序与搜索', 'repo', '#/repos'));
    items.push(page('回收站', '恢复或彻底删除已删除仓库', 'recycle', '#/recycle'));
    items.push(page('审计日志', '操作记录与 CSV 导出', 'audit', '#/audit'));
    items.push(page('系统健康', '磁盘、服务与路径信息', 'monitor', '#/system'));
    if (isAdminPlus()) {
      items.push(page('账户', 'VisualSVN 账户与密码', 'users', '#/users'));
      items.push(page('管理员', '管理台角色成员', 'shield', '#/admins'));
    }
    items.push({
      group: '页面', label: '全局搜索', hint: '搜索仓库名称或仓库内路径', icon: 'search',
      keywords: '搜索 search', run: () => { const input = document.getElementById('global-search'); if (input) input.focus(); },
    });

    if (can('create')) {
      items.push({ group: '操作', label: '新建仓库', hint: '创建 Subversion 仓库并设置初始授权', icon: 'plus', keywords: '新建 创建 仓库 repo create', run: () => openCreateRepoModal() });
    }
    if (can('manage_users')) {
      items.push({ group: '操作', label: '新建账户', hint: '在 htpasswd 中创建 VisualSVN 账户', icon: 'users', keywords: '新建 账户 用户 user create', run: () => openCreateUserModal() });
    }
    if (can('manage_admins')) {
      items.push({ group: '操作', label: '添加管理员', hint: '为账户授予管理管理台角色', icon: 'shield', keywords: '新增 管理员 admin', run: () => openAddAdminModal() });
    }
    items.push({ group: '操作', label: '刷新当前页面', hint: '重新加载当前视图数据', icon: 'refresh', keywords: '刷新 reload refresh', run: () => { onRoute(); } });
    items.push({ group: '操作', label: '切换到深色模式', hint: '本地保存外观偏好', icon: 'moon', keywords: '深色 dark 夜间 主题', run: () => setTheme('dark') });
    items.push({ group: '操作', label: '切换到浅色模式', hint: '本地保存外观偏好', icon: 'sun', keywords: '浅色 light 日间 主题', run: () => setTheme('light') });
    items.push({ group: '操作', label: '外观跟随系统', hint: '使用操作系统的深色 / 浅色设置', icon: 'monitor', keywords: '系统 主题 auto system', run: () => setTheme('') });

    // 最近访问：放在页面分组之后、操作之前
    try {
      const recent = JSON.parse(localStorage.getItem('vsadmin.recentPages') || '[]');
      if (Array.isArray(recent)) {
        const seen = new Set();
        recent.slice(0, 5).forEach(function (name) {
          if (seen.has(name) || !NAV_LABELS[name]) return;
          seen.add(name);
          items.push({
            group: '最近访问', label: NAV_LABELS[name], hint: '最近打开的页面',
            icon: 'clock', keywords: '最近 访问 ' + NAV_LABELS[name],
            hash: '#/' + name, run: function () { go('#/' + name); },
          });
        });
      }
    } catch (err) { /* ignore */ }

    // 侧栏页面命令放在“操作/仓库”之前，避免分组顺序变成 页面→操作→仓库→页面
    const pageHashes = new Set(items.filter((item) => item.group === '页面' && item.hash)
      .map((item) => item.hash));
    $$('.nav-link[data-nav]').forEach((link) => {
      if (link.hidden) return;
      const hash = link.getAttribute('href') || '';
      if (!hash || hash.charAt(0) !== '#' || pageHashes.has(hash)) return;
      const label = String(link.textContent || '')
        .replace(/\s+/g, ' ')
        .replace(/\s*\d+$/, '')
        .trim();
      if (!label) return;
      pageHashes.add(hash);
      items.push({
        group: '页面', label: label, hint: '页面', icon: 'grid', hash: hash,
        keywords: label + ' 页面', run: () => go(hash),
      });
    });

    (state.reposLite || []).forEach((repo) => {
      const name = String(repo.name || '');
      const desc = String(repo.description || '');
      items.push({
        group: '仓库', label: name, hint: desc || '仓库详情与权限', icon: 'repo',
        hash: '#/repos/' + encodeURIComponent(name),
        keywords: name + ' ' + desc + ' 仓库 repo',
        run: () => go('#/repos/' + encodeURIComponent(name)),
      });
    });

    // 普通账户看不到管理页，命令面板/最近访问也不能列出来（点了只会撞守卫）。
    // 页面条目统一按同一个 routeVisibleForRole() 过滤。
    return items.filter(function (item) {
      if (!item.hash) return true;
      return routeVisibleForRole(routeNameFromHash(item.hash));
    });
  }

  function paletteEntries(query) {
    const needle = String(query || '').trim().toLowerCase();
    const all = paletteCommands();
    if (!needle) return all;
    const matched = all.filter((item) => (item.label + ' ' + (item.keywords || '')).toLowerCase().indexOf(needle) !== -1);
    // Server-side repository search fills the gap for 1000+ repository
    // installations, where the local `reposLite` list only holds one page.
    const seen = new Set(matched.map((item) => item.label + '|' + (item.hash || '')));
    (state.palette.remote || []).forEach((item) => {
      const key = item.label + '|' + (item.hash || '');
      // 本地缓存条目是仓库短名、联机结果同名：按 label 去重，避免同仓库出现两行
      if (!seen.has(key) && !matched.some(function (hit) { return hit.label === item.label; })) {
        seen.add(key);
        matched.push(item);
      }
    });
    return matched;
  }

  let paletteRemoteTimer = 0;

  function schedulePaletteRemoteSearch(query) {
    state.palette.remoteSeq = (state.palette.remoteSeq || 0) + 1;
    const seq = state.palette.remoteSeq;
    state.palette.remote = [];
    window.clearTimeout(paletteRemoteTimer);
    if (!query || query.length < 2) return;
    paletteRemoteTimer = window.setTimeout(async function () {
      try {
        const data = await api('/repos?page=1&size=8&sort=name&order=asc&q=' + encodeURIComponent(query));
        if (seq !== state.palette.remoteSeq) return;
        state.palette.remote = (Array.isArray(data.items) ? data.items : []).map(function (repo) {
          const name = String(repo.name || '');
          return {
            group: '仓库', label: name,
            hint: String(repo.description || '') || '仓库详情与权限',
            icon: 'repo', hash: '#/repos/' + encodeURIComponent(name),
            run: () => go('#/repos/' + encodeURIComponent(name)),
          };
        });
        renderPaletteItems();
      } catch (err) { /* 搜索失败时保留本地命令 */ }
    }, 220);
  }

  function paletteFocusables(root) {
    return $$('button:not([disabled]), input:not([disabled]), a[href]', root)
      .filter(function (el) { return !el.hidden && el.offsetParent !== null; });
  }

  function trapPaletteFocus(event) {
    if (event.key !== 'Tab') return;
    const root = document.getElementById('palette-root');
    if (!root || root.hidden) return;
    const focusables = paletteFocusables(root);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (event.shiftKey) {
      if (active === first || !root.contains(active)) {
        event.preventDefault();
        try { last.focus(); } catch (err) { /* ignore */ }
      }
    } else if (active === last || !root.contains(active)) {
      event.preventDefault();
      try { first.focus(); } catch (err) { /* ignore */ }
    }
  }

  function openPalette() {
    const root = document.getElementById('palette-root');
    if (!root || !root.hidden) return;
    state.palette.lastFocus = document.activeElement;
    state.palette.active = 0;
    ensureReposLite().then(() => {
      if (root.hidden) return;
      renderPaletteItems();
    }).catch(() => { /* 仓库加载失败时仍可使用页面与操作命令 */ });
    root.hidden = false;
    document.body.classList.add('palette-open');
    root.addEventListener('keydown', trapPaletteFocus);
    root.innerHTML =
      '<div class="palette-overlay" data-act="palette-close"></div>' +
      '<div class="palette" role="dialog" aria-modal="true" aria-labelledby="palette-title">' +
        '<h2 class="sr-only" id="palette-title">命令面板</h2>' +
        '<div class="palette-search">' + ico('command') +
          '<input id="palette-input" class="palette-input" type="text" placeholder="输入页面、仓库或操作…" ' +
            'aria-label="搜索命令" role="combobox" aria-expanded="true" aria-controls="palette-list" ' +
            'aria-autocomplete="list" autocomplete="off" spellcheck="false">' +
          '<kbd class="palette-esc">Esc</kbd>' +
        '</div>' +
        '<div id="palette-list" class="palette-list" role="listbox" aria-label="命令列表"></div>' +
        '<footer class="palette-foot">' +
          '<span><kbd>↑</kbd><kbd>↓</kbd> 选择</span>' +
          '<span><kbd>↵</kbd> 执行</span>' +
          '<span><kbd>Esc</kbd> 关闭</span>' +
          '<span class="palette-foot-brand">ACME 控制台</span>' +
        '</footer>' +
      '</div>';
    renderPaletteItems();
    const input = document.getElementById('palette-input');
    if (input) {
      input.addEventListener('input', function () {
        state.palette.active = 0;
        schedulePaletteRemoteSearch(input.value.trim());
        renderPaletteItems();
      });
      window.setTimeout(() => { try { input.focus(); } catch (err) { /* ignore */ } }, 20);
    }
  }

  function closePalette(restoreFocus) {
    const root = document.getElementById('palette-root');
    if (!root || root.hidden) return;
    root.hidden = true;
    root.innerHTML = '';
    document.body.classList.remove('palette-open');
    state.palette.items = [];
    state.palette.active = 0;
    state.palette.remote = [];
    state.palette.remoteSeq = (state.palette.remoteSeq || 0) + 1;
    window.clearTimeout(paletteRemoteTimer);
    if (restoreFocus !== false && state.palette.lastFocus && document.body.contains(state.palette.lastFocus)) {
      try { state.palette.lastFocus.focus(); } catch (err) { /* ignore */ }
    }
    state.palette.lastFocus = null;
  }

  function renderPaletteItems() {
    const list = document.getElementById('palette-list');
    if (!list) return;
    const input = document.getElementById('palette-input');
    const query = input ? input.value.trim() : '';
    const entries = paletteEntries(query);
    state.palette.items = entries;
    if (state.palette.active >= entries.length) state.palette.active = Math.max(0, entries.length - 1);
    if (!entries.length) {
      list.innerHTML = '<div class="palette-empty">' + ico('search') + ' 没有匹配的命令或仓库</div>';
      updatePaletteActive();
      return;
    }
    let html = '';
    let group = '';
    entries.forEach((entry, index) => {
      if (entry.group !== group) {
        group = entry.group;
        html += '<div class="palette-group" role="presentation">' + esc(group) + '</div>';
      }
      const active = index === state.palette.active;
      html += '<button type="button" class="palette-item' + (active ? ' is-active' : '') + '" role="option" ' +
        'id="palette-item-' + index + '" aria-selected="' + active + '" data-act="palette-pick" data-index="' + index + '">' +
        ico(entry.icon || 'chevron-right', 'palette-item-icon') +
        '<span class="palette-item-main">' +
          '<span class="palette-item-label">' + highlight(entry.label, query) + '</span>' +
          (entry.hint ? '<span class="palette-item-hint">' + esc(entry.hint) + '</span>' : '') +
        '</span>' +
        '<span class="palette-item-arrow" aria-hidden="true">' + ico('chevron-right') + '</span>' +
      '</button>';
    });
    list.innerHTML = html;
    updatePaletteActive();
  }

  function updatePaletteActive(scroll) {
    const list = document.getElementById('palette-list');
    if (!list) return;
    const items = $$('.palette-item', list);
    items.forEach((element, index) => {
      const active = index === state.palette.active;
      element.classList.toggle('is-active', active);
      element.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    const activeElement = items[state.palette.active];
    const input = document.getElementById('palette-input');
    if (input) {
      if (activeElement && activeElement.id) input.setAttribute('aria-activedescendant', activeElement.id);
      else input.removeAttribute('aria-activedescendant');
    }
    if (activeElement && scroll !== false) {
      try { activeElement.scrollIntoView({ block: 'nearest' }); } catch (err) { /* ignore */ }
    }
  }

  function movePalette(delta) {
    const total = state.palette.items.length;
    if (!total) return;
    state.palette.active = (state.palette.active + delta + total) % total;
    updatePaletteActive();
  }

  function activatePalette(index) {
    const entry = state.palette.items[index];
    if (!entry) return;
    closePalette();
    try {
      entry.run();
    } catch (err) {
      toast(failMessage(err), 'error');
    }
  }

  /* ======================================================================
   * 区块 10：顶栏全局搜索下拉
   * ==================================================================== */
  function searchPanelRows() {
    return $$('#search-panel .search-panel-row');
  }

  const RECENT_SEARCH_KEY = 'vsadmin.recentSearches';

  function recentSearchQueries() {
    try {
      const list = JSON.parse(localStorage.getItem(RECENT_SEARCH_KEY) || '[]');
      return Array.isArray(list) ? list.slice(0, 6) : [];
    } catch (err) { return []; }
  }

  function rememberSearch(query) {
    const value = String(query || '').trim();
    if (!value) return;
    try {
      let list = recentSearchQueries().filter(function (item) { return item !== value; });
      list.unshift(value);
      localStorage.setItem(RECENT_SEARCH_KEY, JSON.stringify(list.slice(0, 6)));
    } catch (err) { /* ignore */ }
  }

  function renderRecentSearches() {
    const panel = document.getElementById('search-panel');
    const recent = recentSearchQueries();
    if (!panel) return;
    if (!recent.length) {
      panel.innerHTML = '<div class="search-panel-state">' + ico('search') +
        '<span>输入仓库名、描述或路径进行搜索；Ctrl+K 打开命令面板</span></div>';
      openSearchPanel();
      return;
    }
    panel.innerHTML = '<div class="search-panel-head">最近搜索</div>' +
      recent.map(function (query) {
        return '<button type="button" class="search-panel-all" data-act="search-recent" data-q="' +
          esc(query) + '">' + ico('clock') + esc(query) + '</button>';
      }).join('');
    openSearchPanel();
  }

  function openSearchPanel() {
    const panel = document.getElementById('search-panel');
    const input = document.getElementById('global-search');
    if (!panel) return;
    panel.hidden = false;
    state.globalSearch.open = true;
    if (input) input.setAttribute('aria-expanded', 'true');
  }

  function closeSearchPanel(clear) {
    const panel = document.getElementById('search-panel');
    const input = document.getElementById('global-search');
    if (!panel) return;
    panel.hidden = true;
    panel.innerHTML = '';
    state.globalSearch.open = false;
    state.globalSearch.active = -1;
    if (input) {
      input.setAttribute('aria-expanded', 'false');
      input.removeAttribute('aria-activedescendant');
      if (clear) input.value = '';
    }
  }

  function scheduleGlobalSearch() {
    window.clearTimeout(searchTimer);
    const input = document.getElementById('global-search');
    const query = input ? input.value.trim() : '';
    if (!query) {
      closeSearchPanel(false);
      return;
    }
    searchTimer = window.setTimeout(() => runGlobalSearch(query), 220);
  }

  async function runGlobalSearch(query, deep) {
    const token = ++state.globalSearch.seq;
    const wantDeep = !!deep;
    openSearchPanel();
    const panel = document.getElementById('search-panel');
    if (panel) panel.innerHTML = '<div class="search-panel-state"><span class="spinner"></span><span>正在搜索「' + esc(query) + '」' +
      (wantDeep ? '（含全部路径，' + DEEP_SEARCH_BUDGET_LABEL + '）' : '') + '…</span></div>';
    try {
      const data = await api('/search?q=' + encodeURIComponent(query) + (wantDeep ? '&deep=1' : ''));
      if (token !== state.globalSearch.seq) return;
      state.globalSearch.items = Array.isArray(data.items) ? data.items : [];
      state.globalSearch.query = query;
      state.globalSearchDeep = wantDeep;
      state.globalSearch.partial = data.partial === true;
      state.globalSearch.scanned = Number(data.scanned) || 0;
      state.globalSearch.total = Number(data.total) || 0;
      state.globalSearch.active = -1;
      renderSearchPanel();
    } catch (err) {
      if (token !== state.globalSearch.seq) return;
      if (panel) panel.innerHTML = '<div class="search-panel-state search-panel-error">' + ico('alert') + '<span>' + esc(failMessage(err)) + '</span></div>';
    }
  }

  // /search?deep=1 的契约字段 partial/scanned/total：后端按扫描预算（默认 6 秒）
  // 或命中上限提前返回时 partial=true，只扫了 scanned/total 个仓库；不说明就会被
  // 误读成“仓库里确实没有”。partial=false 或字段缺失（浅层搜索）不显示。
  function deepSearchPartialHTML(data) {
    if (!data || data.partial !== true) return '';
    const scanned = Number(data.scanned) || 0;
    const total = Number(data.total) || 0;
    return '<p class="muted small deep-partial-note" id="deep-partial-note">已扫描 ' +
      esc(scanned) + '/' + esc(total) + ' 个仓库，为控制响应时间提前返回；缩小关键字可更快。</p>';
  }

  function renderSearchPanel() {
    const panel = document.getElementById('search-panel');
    if (!panel) return;
    const query = state.globalSearch.query;
    const items = state.globalSearch.items;
    const repos = items.filter((item) => item.kind === 'repo');
    const paths = items.filter((item) => item.kind !== 'repo');
    const partialNote = deepSearchPartialHTML(state.globalSearch);
    openSearchPanel();
    if (!items.length) {
      panel.innerHTML = '<div class="search-panel-state">' + ico('search') + '<span>没有找到与「' + esc(query) + '」匹配的仓库、描述或提交路径</span></div>' +
        '<div class="search-panel-state muted small">建议：换更短的关键字、检查拼写，或按 Ctrl+K 用命令面板直接跳转页面</div>' +
        partialNote +
        '<div class="search-panel-foot">' +
          (state.globalSearchDeep ? '<span>已搜索提交历史中的路径；可换更短的关键字</span>' :
            '<button type="button" class="search-panel-all" data-act="search-deep">在全部仓库中搜索路径（' + DEEP_SEARCH_BUDGET_LABEL + '）' + ico('chevron-right') + '</button>') +
        '</div>';
      return;
    }
    let index = 0;
    let html = '';
    if (repos.length) {
      html += '<div class="search-panel-group">' + ico('repo') + '<span>仓库</span><span class="search-panel-count">' + repos.length + '</span></div>';
      repos.slice(0, 5).forEach((item) => {
        html += searchPanelRow(item, query, index, '打开仓库');
        index += 1;
      });
    }
    if (paths.length) {
      html += '<div class="search-panel-group">' + ico('folder') + '<span>路径</span><span class="search-panel-count">' + paths.length + '</span></div>';
      paths.slice(0, 6).forEach((item) => {
        html += searchPanelRow(item, query, index, '复制路径');
        index += 1;
      });
    }
    html += partialNote + '<div class="search-panel-foot"><span>结果来自仓库名/描述与提交历史路径；点击路径复制 SVN 地址</span>' +
      (state.globalSearchDeep ? '' : '<button type="button" class="search-panel-link" data-act="search-deep">搜索全部路径（' + DEEP_SEARCH_BUDGET_LABEL + '）</button>') +
      '<button type="button" class="search-panel-all" data-act="search-all">查看全部 ' + items.length + ' 项 ' + ico('chevron-right') + '</button></div>';
    panel.innerHTML = html;
    updateSearchActive();
  }

  function searchPanelRow(item, query, index, actionLabel) {
    const repo = String(item.repo || '');
    const path = String(item.path === null || item.path === undefined ? '/' : item.path);
    const isRepo = item.kind === 'repo';
    return '<button type="button" class="search-panel-row" role="option" aria-selected="false" ' +
      'data-act="search-panel-pick" data-kind="' + (isRepo ? 'repo' : 'path') + '" data-index="' + index + '" ' +
      'data-repo="' + esc(repo) + '" data-path="' + esc(path) + '">' +
      '<span class="kind-chip' + (isRepo ? '' : ' path') + '">' + (isRepo ? '仓库' : '路径') + '</span>' +
      '<span class="search-panel-main">' +
        '<span class="search-panel-repo">' + highlight(repo, query) + '</span>' +
        '<span class="search-panel-path">' + highlight(isRepo ? '/（仓库根）' : path, query) + '</span>' +
      '</span>' +
      '<span class="search-panel-hint">' + esc(actionLabel) + '</span>' +
    '</button>';
  }

  function updateSearchActive() {
    const rows = searchPanelRows();
    rows.forEach((row, index) => {
      const active = index === state.globalSearch.active;
      row.classList.toggle('is-active', active);
      row.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    const input = document.getElementById('global-search');
    const activeRow = rows[state.globalSearch.active];
    if (!input) return;
    if (activeRow) {
      input.setAttribute('aria-activedescendant', 'search-hit-' + state.globalSearch.active);
      activeRow.id = 'search-hit-' + state.globalSearch.active;
      try { activeRow.scrollIntoView({ block: 'nearest' }); } catch (err) { /* ignore */ }
    } else {
      input.removeAttribute('aria-activedescendant');
    }
  }

  function moveSearchActive(delta) {
    const rows = searchPanelRows();
    if (!rows.length) return;
    if (state.globalSearch.active < 0) state.globalSearch.active = delta > 0 ? 0 : rows.length - 1;
    else state.globalSearch.active = (state.globalSearch.active + delta + rows.length) % rows.length;
    updateSearchActive();
  }

  async function pickSearchRow(row) {
    if (!row) return;
    const repo = row.dataset.repo || '';
    const path = row.dataset.path || '/';
    if (row.dataset.kind === 'repo') {
      closeSearchPanel(true);
      go('#/repos/' + encodeURIComponent(repo));
      return;
    }
    closeSearchPanel(true);
    await copyAndToast(svnPath(repo, path), '已复制 SVN 路径');
  }

  /* ======================================================================
   * 区块 11：路由与外壳
   * ==================================================================== */

  /* ---- clean URL routing: /info, /repo, /repo/<name>, no #/admin ---------- */
  const CLEAN_PATH_ROUTES = {
    overview: 'info', repos: 'repo', recycle: 'recycle', audit: 'audit',
    admins: 'admins', users: 'users', system: 'system', search: 'search',
    me: 'me', grant: 'grant', starred: 'starred', commits: 'commits',
    groups: 'groups', requests: 'requests', handovers: 'handovers',
    backups: 'backups', assets: 'assets', 'production-import': 'production-import',
    lifecycle: 'lifecycle', sla: 'sla', 'access-audit': 'access-audit',
    'access-review': 'access-review', highrisk: 'highrisk', notfound: 'notfound', notices: 'notices',
  };
  const PATH_TO_ROUTE = {};
  Object.keys(CLEAN_PATH_ROUTES).forEach(function (name) {
    PATH_TO_ROUTE[CLEAN_PATH_ROUTES[name]] = name;
  });

  function decodePathSegment(seg) {
    try { return decodeURIComponent(seg); } catch (err) { return seg; }
  }

  function cleanPathFromHash(hash) {
    const raw = String(hash || '').replace(/^#/, '');
    if (raw.charAt(0) !== '/') return '';
    const qIndex = raw.indexOf('?');
    const pathPart = qIndex >= 0 ? raw.slice(0, qIndex) : raw;
    const qs = qIndex >= 0 ? raw.slice(qIndex + 1) : '';
    const segs = pathPart.split('/').filter(Boolean).map(decodePathSegment);
    const name = segs[0] || 'overview';
    let path = '/' + (CLEAN_PATH_ROUTES[name] || name);
    if (name === 'repos' && segs[1]) {
      path = '/repo/' + encodeURIComponent(segs[1]);
    }
    return path + (qs ? '?' + qs : '');
  }

  function hashFromPath(pathname, search) {
    const segs = String(pathname || '/').split('/').filter(Boolean);
    const first = segs[0] || '';
    let name;
    let rest = '';
    if (first === 'repo') {
      name = 'repos';
      if (segs[1]) rest = '/' + encodeURIComponent(decodePathSegment(segs[1]));
    } else if (!first || first === 'login' || first === 'admin') {
      // entry/legacy paths boot into the dashboard instead of a 404
      name = 'overview';
    } else {
      name = PATH_TO_ROUTE[first] || 'notfound';
    }
    return '#/' + name + rest + (search || '');
  }

  function locationRouteHash() {
    if (HASH_MODE) {
      return location.hash && location.hash.indexOf('#/') === 0 ? location.hash : '#/overview';
    }
    if (location.hash && location.hash.indexOf('#/') === 0) return location.hash;
    return hashFromPath(location.pathname, location.search);
  }

  function syncCleanUrl(hash) {
    if (HASH_MODE) return;
    const path = cleanPathFromHash(hash);
    if (!path) return;
    if (location.pathname + location.search === path) return;
    try { history.replaceState(null, '', path); } catch (err) { /* ignore */ }
  }

  function parseRoute() {
    const hash = locationRouteHash();
    syncCleanUrl(hash);
    const raw = hash.slice(1);
    const qIndex = raw.indexOf('?');
    const pathPart = qIndex >= 0 ? raw.slice(0, qIndex) : raw;
    const queryPart = qIndex >= 0 ? raw.slice(qIndex + 1) : '';
    let query = new URLSearchParams();
    try { query = new URLSearchParams(queryPart); } catch (err) { /* ignore */ }
    const segs = pathPart.split('/').filter(Boolean).map((seg) => {
      try { return decodeURIComponent(seg); } catch (err) { return seg; }
    });
    if (HASH_MODE && (segs[0] === 'info' || segs[0] === 'login' || !segs[0])) segs[0] = 'overview';
    const known = ['overview', 'repos', 'recycle', 'audit', 'admins', 'users', 'system', 'search', 'me', 'grant', 'starred', 'commits', 'groups', 'requests', 'handovers', 'backups', 'assets', 'lifecycle', 'sla', 'access-audit', 'highrisk', 'access-review', 'notices', 'production-import'];
    const name = known.indexOf(segs[0] || 'overview') >= 0 ? (segs[0] || 'overview') : 'notfound';
    let repoName = '';
    let repoPath = '';
    let tab = 'overview';
    if (name === 'repos' && segs[1]) {
      repoName = segs[1];
      const requested = String(query.get('tab') || '');
      tab = REPO_TABS[requested] ? requested : 'overview';
      repoPath = String(query.get('path') || '');
      if (repoPath && repoPath.charAt(0) !== '/') repoPath = '/' + repoPath;
    }
    let filePath = String(query.get('file') || '').trim();
    if (filePath && filePath.charAt(0) !== '/') filePath = '/' + filePath;
    return { name: name, segs: segs, query: query, repoName: repoName, tab: tab,
             repoPath: repoPath, filePath: filePath };
  }

  function hashFor(path, params) {
    const search = new URLSearchParams();
    if (params) {
      Object.keys(params).forEach((key) => {
        const value = params[key];
        if (value === undefined || value === null || value === '') return;
        search.set(key, String(value));
      });
    }
    const qs = search.toString();
    return '#/' + path + (qs ? '?' + qs : '');
  }

  // 生成可分享的控制台绝对链接（NativeShell hash 模式 / 干净 URL 模式都适用）
  function consoleLink(hash) {
    if (HASH_MODE) return location.origin + location.pathname + hash;
    const path = cleanPathFromHash(hash);
    return location.origin + (path || '/');
  }

  function repoFileLink(repo, path) {
    const dir = String(path || '/').replace(/\/[^/]*$/, '') || '/';
    const params = { tab: 'files' };
    if (dir && dir !== '/') params.path = dir;
    if (path && path !== '/' && path !== dir) params.file = path;
    return consoleLink(hashFor('repos/' + encodeURIComponent(repo), params));
  }

  function replaceHash(hash) {
    if (HASH_MODE) {
      // NativeShell serves the SPA only at /!/; rewriting to a "clean" path
      // would move the document to /repo/<name> (404 on refresh) and clear the
      // hash, which also made the next tab click parse an empty route.
      if (location.hash === hash) return false;
      try { history.replaceState(null, '', hash); } catch (err) { location.hash = hash; }
      return true;
    }
    const path = cleanPathFromHash(hash);
    if (!path) return false;
    if (location.pathname + location.search === path) return false;
    try { history.replaceState(null, '', path); } catch (err) { /* ignore */ }
    return true;
  }

  function recordRecentPage(name) {
    if (!name || name === 'notfound' || name === 'search') return;
    if (!NAV_LABELS[name] || !routeVisibleForRole(name)) return;
    try {
      const key = 'vsadmin.recentPages';
      let list = JSON.parse(localStorage.getItem(key) || '[]');
      if (!Array.isArray(list)) list = [];
      list = list.filter(function (item) { return item !== name; });
      list.unshift(name);
      localStorage.setItem(key, JSON.stringify(list.slice(0, 6)));
    } catch (err) { /* localStorage 被禁用时忽略 */ }
  }

  // 侧栏分组折叠：标签点击切换，状态存 localStorage；键盘 Enter/Space 同样可用
  function initNavGroups() {
    const labels = Array.from(document.querySelectorAll('.nav-group-label'));
    if (!labels.length) return;
    let collapsed = [];
    try { collapsed = JSON.parse(localStorage.getItem('vsadmin.navCollapsed') || '[]'); } catch (err) { collapsed = []; }
    if (!Array.isArray(collapsed)) collapsed = [];
    const saved = [];
    const groupLinks = function (label) {
      const links = [];
      let node = label.nextElementSibling;
      while (node && !node.classList.contains('nav-group-label')) {
        if (node.classList.contains('nav-link')) links.push(node);
        node = node.nextElementSibling;
      }
      return links;
    };
    const apply = function () {
      labels.forEach(function (label) {
        const name = String(label.textContent || '').trim();
        const isCollapsed = saved.indexOf(name) >= 0;
        groupLinks(label).forEach(function (link) {
          link.classList.toggle('nav-collapsed', isCollapsed);
        });
        label.classList.toggle('is-collapsed', isCollapsed);
        label.setAttribute('role', 'button');
        label.setAttribute('tabindex', '0');
        label.setAttribute('aria-expanded', String(!isCollapsed));
      });
      try { localStorage.setItem('vsadmin.navCollapsed', JSON.stringify(saved)); } catch (err) { /* ignore */ }
    };
    labels.forEach(function (label) {
      const toggle = function () {
        const name = String(label.textContent || '').trim();
        const index = saved.indexOf(name);
        if (index >= 0) saved.splice(index, 1); else saved.push(name);
        apply();
      };
      label.addEventListener('click', toggle);
      label.addEventListener('keydown', function (event) {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          toggle();
        }
      });
    });
    apply();
  }

  function updateNav(route) {
    recordRecentPage(route.name);
    let label = NAV_LABELS[route.name] || '';
    if (route.name === 'repos' && route.repoName) label = '仓库 · ' + route.repoName;
    const titleElement = document.getElementById('page-title');
    if (titleElement) titleElement.textContent = label || '管理控制台';
    document.title = (label ? label + ' · ' : '') + 'vsadmin';
    const activeName = route.name;
    let activeLink = null;
    $$('.nav-link[data-nav]').forEach((link) => {
      const active = link.dataset.nav === activeName;
      link.classList.toggle('is-active', active);
      if (active) { link.setAttribute('aria-current', 'page'); activeLink = link; }
      else link.removeAttribute('aria-current');
    });
    // The sidebar is taller than the viewport on 1440×900; keep the current
    // page visible instead of letting the highlight sit below the fold.
    if (activeLink) {
      try { activeLink.scrollIntoView({ block: 'center' }); } catch (err) { /* ignore */ }
    }
  }

  function go(hash) {
    if (HASH_MODE) {
      if (location.hash === hash) { onRoute(); return; }
      location.hash = hash;
      return;
    }
    const path = cleanPathFromHash(hash);
    if (!path) {
      if (location.hash === hash) onRoute();
      else location.hash = hash;
      return;
    }
    if (location.pathname + location.search === path) { onRoute(); return; }
    try {
      history.pushState(null, '', path);
      onRoute();
    } catch (err) {
      location.hash = hash;
    }
  }

  function initSkipLink() {
    // href="#view" 会被 SPA 的 hash 路由当成未知路由跳回概览；这里拦截，
    // 只把焦点放到主内容区（#view 自带 tabindex="-1"）。
    document.addEventListener('click', function (event) {
      const link = event.target && event.target.closest ? event.target.closest('.skip-link') : null;
      if (!link) return;
      event.preventDefault();
      const view = document.getElementById('view');
      if (!view) return;
      try { view.focus({ preventScroll: false }); } catch (err) { try { view.focus(); } catch (err2) { /* ignore */ } }
      try { view.scrollIntoView({ block: 'start' }); } catch (err) { /* ignore */ }
    });
  }

  function initShell() {
    initSkipLink();
    const me = state.me;
    document.getElementById('app').hidden = false;
    document.getElementById('boot-screen').hidden = true;

    const roleText = roleLabel(me.role);
    const initials = avatarText(me.user);
    document.getElementById('top-avatar').textContent = initials;
    document.getElementById('top-user').textContent = me.user;
    document.getElementById('side-avatar').textContent = initials;
    document.getElementById('side-user').textContent = me.user;
    document.getElementById('side-role').textContent = roleText;
    const topRole = document.getElementById('top-role');
    topRole.textContent = roleText;
    topRole.className = 'role-badge role-' + me.role;

    const adminVisible = isAdminPlus();
    $$('[data-admin-only]').forEach((link) => { link.hidden = !adminVisible; });
    $$('[data-superadmin-only]').forEach((link) => { link.hidden = !isSuperadmin(); });
    const adminGroup = document.getElementById('nav-group-admin');
    if (adminGroup) adminGroup.hidden = !adminVisible;
    // 角色分配只属于超级管理员，普通管理员看不到「管理员」页
    $$('.nav-link[data-nav="admins"]').forEach((link) => { link.hidden = !isSuperadmin(); });
    $$('.nav-link[data-nav="handovers"]').forEach((link) => { link.hidden = !isSuperadmin(); });
    $$('.nav-link[data-nav="backups"]').forEach((link) => { link.hidden = !isSuperadmin(); });
    $$('.nav-link[data-nav="assets"]').forEach((link) => { link.hidden = !can('manage_users'); });
    $$('.nav-link[data-nav="production-import"]').forEach((link) => { link.hidden = !isSuperadmin(); });
    $$('.nav-link[data-nav="lifecycle"]').forEach((link) => { link.hidden = !can('manage_users'); });
    $$('.nav-link[data-nav="sla"]').forEach((link) => { link.hidden = !can('manage_users'); });
    $$('.nav-link[data-nav="access-audit"]').forEach((link) => { link.hidden = !can('manage_users'); });
    $$('.nav-link[data-nav="highrisk"]').forEach((link) => { link.hidden = !isSuperadmin(); });
    $$('.nav-link[data-nav="access-review"]').forEach((link) => { link.hidden = !can('manage_users'); });
    // 提交卫生对普通账户开放（本人可见自己的数据）；页面内部的管理员区块由 data.viewer 隐藏。
    $$('.nav-link[data-nav="hygiene"]').forEach((link) => {
      link.hidden = !(state.me && state.me.role && state.me.role !== 'none');
    });

    const searchForm = document.getElementById('search-form');
    const searchInput = document.getElementById('global-search');
    if (searchForm && searchInput) {
      searchInput.addEventListener('input', scheduleGlobalSearch);
      searchInput.addEventListener('click', () => {
        if (!searchInput.value.trim()) renderRecentSearches();
      });
      searchInput.addEventListener('focus', () => {
        const value = searchInput.value.trim();
        if (!value) { renderRecentSearches(); return; }
        if (state.globalSearch.items.length && state.globalSearch.query === value) renderSearchPanel();
        else scheduleGlobalSearch();
      });
      searchForm.addEventListener('submit', (event) => {
        event.preventDefault();
        rememberSearch(searchInput.value.trim());
        const query = searchInput.value.trim();
        if (!query) { searchInput.focus(); return; }
        closeSearchPanel(false);
        go('#/search?q=' + encodeURIComponent(query));
      });
    }

    $$('.nav-link').forEach((link) => {
      link.addEventListener('click', () => document.body.classList.remove('nav-open'));
    });
    const brand = document.querySelector('.topbar-brand');
    if (brand) brand.addEventListener('click', () => document.body.classList.remove('nav-open'));

    if (adminVisible) ensureUsers().catch(() => { /* 预取失败不影响页面 */ });

    initTableLayout();
    updateNav(parseRoute());
  }

  function showLoginScreen() {
  const boot = document.getElementById('boot-screen');
  const login = document.getElementById('login-screen');
  const app = document.getElementById('app');
  if (boot) boot.hidden = true;
  if (app) app.hidden = true;
  if (login) {
    login.hidden = false;
    const input = document.getElementById('login-user');
    if (input) input.focus();
  }
}

function bindLoginForm() {
  const form = document.getElementById('login-form');
  if (!form || form.dataset.bound === '1') return;
  form.dataset.bound = '1';
  form.addEventListener('submit', async function (event) {
    event.preventDefault();
    const error = document.getElementById('login-error');
    const button = form.querySelector('button[type="submit"]');
    if (error) error.hidden = true;
    if (button) { button.disabled = true; button.textContent = '登录中…'; }
    try {
      await api('/login', {
        method: 'POST',
        body: {
          username: String((document.getElementById('login-user') || {}).value || '').trim(),
          password: String((document.getElementById('login-pass') || {}).value || ''),
        },
      });
      try { history.replaceState(null, '', '/info'); } catch (err) { /* ignore */ }
      location.reload();
    } catch (err) {
      if (error) { error.textContent = err.message || '登录失败'; error.hidden = false; }
      const pass = document.getElementById('login-pass');
      if (pass) pass.select();
    } finally {
      if (button) { button.disabled = false; button.textContent = '登 录'; }
    }
  });
}

async function boot() {
    initTheme();
    initNavGroups();
    document.addEventListener('click', function (event) {
      const link = event.target && event.target.closest ? event.target.closest('a[href^="#/"]') : null;
      if (!link) return;
      event.preventDefault();
      // 带 data-act 的链接交给各自的动作处理器（例如「查看差异」只开抽屉、不改
      // 地址）；新标签/右键复制仍解析 href 深链，两种打开方式共用同一个链接。
      if (link.hasAttribute('data-act')) return;
      go(link.getAttribute('href'));
    }, true);
    document.addEventListener('click', onDocumentClick);
    window.addEventListener('popstate', function () { onRoute(); });
    document.addEventListener('keydown', onDocumentKeydown);
    document.addEventListener('submit', onDocumentSubmit);
    document.addEventListener('change', onDocumentChange);
    window.addEventListener('hashchange', onRoute);
    try {
      const me = await api('/me');
      state.me = {
        user: String(me.user || ''),
        role: String(me.role || 'none'),
        display_name: String(me.display_name || ''),
        unread_notices: Number(me.unread_notices || 0),
        // 必须随 /me 带进 state：repoUrlPrefix() 依赖它拼仓库地址；漏拷会把
        // 所有部署都拖回旧版写死的 /svn 前缀（根部署文案直接指错路径）。
        repo_url_prefix: typeof me.repo_url_prefix === 'string' ? me.repo_url_prefix : '',
        groups: Array.isArray(me.groups) ? me.groups : [],
        can: me.can || {},
      };
      if (state.me.role === 'none' || !state.me.can.view) {
        showNoAccess();
        return;
      }
      initShell();
      try { updateNoticeBadge(); } catch (err) { /* ignore */ }
      if (HASH_MODE) {
        if (!location.hash || location.hash.indexOf('#/') !== 0) {
          try { history.replaceState(null, '', '#/overview'); } catch (err) { /* ignore */ }
        }
      } else {
        const currentPath = location.pathname;
        if (currentPath === '/login' || currentPath === '/' || currentPath === '/admin' ||
            currentPath === '/admin/' || currentPath === '/admin/index.html') {
          try { history.replaceState(null, '', '/info'); } catch (err) { /* ignore */ }
        } else {
          syncCleanUrl(locationRouteHash());
        }
      }
      onRoute();
    } catch (err) {
      if (err && err.status === 401) {
        if (HASH_MODE) {
          // NativeShell authenticates through Apache Basic before the SPA even
          // loads. A 401 here means the proxy lost X-Remote-User/token; showing
          // the form-login screen would ask the user to log in twice.
          showBootFailure(new Error('浏览器认证未生效（Basic 已通过，但控制台未收到身份）'));
          return;
        }
        if (location.pathname !== '/login') {
          try { history.replaceState(null, '', '/login'); } catch (subErr) { /* ignore */ }
        }
        bindLoginForm();
        showLoginScreen();
        return;
      }
      showBootFailure(err);
    }
  }

  function showNoAccess() {
    const screen = document.getElementById('boot-screen');
    screen.classList.add('boot-blocked');
    screen.innerHTML =
      '<div class="boot-card">' +
        '<div class="boot-logo-tile"><img src=ASSET_BASE + "/brand-logo.png" width="64" height="64" alt="vsadmin"></div>' +
        '<h1 class="boot-title">vsadmin</h1>' +
        '<p class="boot-sub">VisualSVN 管理控制台</p>' +
        '<div class="boot-notice">' +
          '<strong>你已登录，但没有管理员权限，请联系超级管理员。</strong>' +
          '<div class="boot-user">' + ico('users') + ' ' + esc(state.me.user) + ' · ' + esc(roleLabel(state.me.role)) + '</div>' +
        '</div>' +
        '<div class="boot-actions">' +
          '<button type="button" class="btn btn-primary" data-act="boot-retry">重新加载</button>' +
          '<a class="btn btn-ghost-light" href="#/repos">返回仓库列表</a>' +
        '</div>' +
      '</div>';
  }

  function showBootFailure(err) {
    const screen = document.getElementById('boot-screen');
    const spinner = screen.querySelector('.boot-spinner');
    if (spinner) spinner.remove();
    screen.classList.add('boot-blocked');
    const text = document.getElementById('boot-text');
    if (text) text.textContent = (failMessage(err)) + '。请确认服务正在运行并刷新页面。';
    const actions = document.getElementById('boot-actions');
    if (actions) actions.hidden = false;
  }


  /* ======================================================================
   * 个人中心
   * ==================================================================== */
  const ACCESS_LABEL = { readwrite: '读写', read: '只读', none: '无权限', write: '写' };

  function accessChip(access) {
    const label = ACCESS_LABEL[access] || access || '无权限';
    const tone = access === 'readwrite' ? 'ok' : (access === 'read' ? 'info' : 'muted');
    return '<span class="chip chip-' + tone + '">' + esc(label) + '</span>';
  }

  function kvRow(key, valueHtml) {
    return '<div class="kv"><dt>' + esc(key) + '</dt><dd>' + valueHtml + '</dd></div>';
  }

  function passwordFormHTML() {
    return '' +
      '<form id="pw-form" class="stack" autocomplete="off">' +
        '<label class="field"><span class="field-label">原密码</span>' +
          '<input class="input" type="password" name="old_password" required autocomplete="current-password"></label>' +
        '<label class="field"><span class="field-label">新密码</span>' +
          '<input class="input" type="password" name="new_password" required minlength="6" autocomplete="new-password"></label>' +
        '<label class="field"><span class="field-label">确认新密码</span>' +
          '<input class="input" type="password" name="confirm_password" required minlength="6" autocomplete="new-password"></label>' +
        '<p class="hint">密码直接写入 VisualSVN 的账户文件，保存后立即生效（SVN 客户端需重新输入）。</p>' +
        '<div class="form-actions"><button type="submit" class="btn btn-primary">保存新密码</button></div>' +
      '</form>';
  }

  async function loadMySubscriptions() {
    const box = document.getElementById('me-subscriptions');
    if (!box) return;
    let items = [];
    try {
      const data = await api('/me/subscriptions');
      items = data.items || [];
    } catch (err) {
      box.innerHTML = inlineError(err);
      return;
    }
    box.innerHTML = items.length
      ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">仓库</th><th scope="col">路径前缀</th>' +
        '<th scope="col">订阅时间</th><th class="cell-actions">操作</th></tr></thead><tbody>' +
        items.map(function (item) {
          return '<tr><td>' + esc(item.repo) + '</td><td class="mono small">' + esc(item.path) +
            '</td><td class="small">' + esc(fmtDateTime(item.created_at)) + '</td>' +
            '<td class="cell-actions"><button type="button" class="btn btn-sm btn-subtle" ' +
            'data-act="sub-remove" data-repo="' + esc(item.repo) + '" data-path="' + esc(item.path) +
            '">取消订阅</button></td></tr>';
        }).join('') + '</tbody></table></div>'
      : emptyState({ icon: 'audit', title: '还没有订阅',
          desc: '在仓库详情 → 权限页点「订阅权限变更」，授权变化会通知你。' });
  }

  async function loadPermissionTimeline(offset, append) {
    const box = document.getElementById('me-permission-timeline');
    if (!box) return;
    if (!append) box.innerHTML = '<p class="muted small" style="padding:12px">正在加载时间线…</p>';
    let data;
    try {
      data = await api('/me/permissions/timeline?limit=20&offset=' + encodeURIComponent(offset || 0));
    } catch (err) {
      box.innerHTML = inlineError(err);
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    const rows = items.map(function (row) {
      return '<tr><td class="small nowrap">' + esc(fmtDateTime(row.ts)) + '</td>' +
        '<td>' + esc(auditActionLabel(row.action) || row.action) + '</td>' +
        '<td class="mono small">' + esc(row.target || '—') + '</td>' +
        '<td class="small" title="' + esc(row.detail || '') + '">' + esc(row.detail || '—') + '</td>' +
        '<td>' + (row.result === 'fail' ? '<span class="badge badge-danger">失败</span>'
          : '<span class="badge badge-ok">成功</span>') + '</td></tr>';
    }).join('');
    const showMore = Number(data.total || 0) > Number(offset || 0) + items.length;
    const more = showMore
      ? '<div class="btn-row" style="padding:10px 12px"><button type="button" class="btn btn-sm btn-subtle" ' +
        'data-act="me-timeline-more" data-offset="' + esc(Number(offset || 0) + items.length) + '">加载更多</button></div>'
      : '';
    if (!append) {
      box.innerHTML = (items.length
        ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">时间</th><th scope="col">动作</th><th scope="col">对象</th>' +
          '<th scope="col">详情</th><th scope="col">结果</th></tr></thead><tbody>' + rows + '</tbody></table></div>'
        : emptyState({ icon: 'audit', title: '暂无权限变更记录',
            desc: '当你的权限、组或账户属性发生变化时会出现在这里。' })) + more;
    } else {
      const tbody = box.querySelector('tbody');
      if (tbody) tbody.insertAdjacentHTML('beforeend', rows);
      const oldMore = box.querySelector('[data-act=me-timeline-more]');
      if (oldMore && oldMore.parentElement) oldMore.parentElement.remove();
      if (more) box.insertAdjacentHTML('beforeend', more);
    }
  }

  function openBatchOffboard() {
    openFormModal({
      title: '批量离场（CSV）',
      subtitle: '每行「源账户,接收账户」；先预览，确认后转移直接授权与组并停用源账户',
      submitText: '下一步：预览',
      wide: true,
      body:
        '<div class="field"><label class="field-label" for="offboard-csv">交接清单 *</label>' +
          '<textarea id="offboard-csv" class="code-editor" rows="7" spellcheck="false" ' +
          'placeholder="olduser,newuser\nzhangsan,lisi"></textarea>' +
          '<p class="field-hint">支持逗号/空格分隔；一次最多 50 条。</p></div>',
      onSubmit: async function (ctx) {
        const text = String((ctx.form.querySelector('#offboard-csv') || {}).value || '');
        const rows = text.split(/\r?\n/).map(function (line) {
          return line.trim();
        }).filter(Boolean).map(function (line) {
          const parts = line.split(/[,\s]+/).filter(Boolean);
          return { source: parts[0] || '', target: parts[1] || '' };
        });
        if (!rows.length) throw new Error('请填写交接清单');
        const result = await api('/accounts/batch-offboard', {
          method: 'POST', body: { rows: rows, dry_run: true },
        });
        const items = result.results || [];
        const preview = items.map(function (item) {
          return '<tr><td class="mono">' + esc(item.source) + '</td><td class="mono">' +
            esc(item.target) + '</td><td>' + item.rules + ' 条 / ' + item.groups + ' 组</td>' +
            '<td>' + (item.ok ? '可执行' + (item.warning ? '（' + esc(item.warning) + '）' : '')
              : '<span class="badge badge-danger">' + esc(item.error) + '</span>') + '</td></tr>';
        }).join('');
        openConfirmModal({
          title: '确认批量离场',
          danger: true,
          reversible: true,
          confirmText: '执行离场',
          message:
            '<p>共 ' + items.length + ' 条，执行后将转移权限并<strong>停用源账户</strong>，可在交接记录回滚。</p>' +
            '<div class="table-wrap" style="max-height:240px;overflow:auto;margin-top:8px">' +
            '<table class="data"><thead><tr><th scope="col">源账户</th><th scope="col">接收账户</th><th scope="col">继承</th><th scope="col">结果</th></tr></thead>' +
            '<tbody>' + preview + '</tbody></table></div>',
          onConfirm: async function () {
            const executed = await api('/accounts/batch-offboard', {
              method: 'POST', body: { rows: rows, dry_run: false },
            });
            toast('批量离场完成：成功 ' + (executed.executed || 0) +
              ' 条，失败 ' + (executed.failed || 0) + ' 条', 'success');
            go('#/handovers');
          },
        });
      },
    });
  }

  async function openHandoverWizard(username) {
    let users = [];
    try {
      const data = await api('/users?page=1&size=500');
      users = (Array.isArray(data.items) ? data.items : []).map(function (row) {
        return typeof row === 'string' ? row : String(row.username || '');
      }).filter(function (name) {
        return name && name.toLowerCase() !== String(username).toLowerCase()
          && name.toLowerCase() !== String((state.me && state.me.user) || '').toLowerCase();
      });
    } catch (err) {
      toast(failMessage(err), 'error');
      return;
    }
    if (!users.length) {
      toast('没有可接收的账户，请先新建账户', 'error');
      return;
    }
    openFormModal({
      title: '账户交接向导 · ' + username,
      subtitle: '选择接收账户并预览继承清单，确认后执行；可在「交接记录」回滚',
      submitText: '下一步：预览清单',
      body:
        '<div class="field"><label class="field-label" for="handover-target">接收账户 *</label>' +
          '<select id="handover-target" class="input">' + users.map(function (name) {
            return '<option value="' + esc(name) + '">' + esc(name) + '</option>';
          }).join('') + '</select></div>' +
        '<div class="field"><label class="field-label" for="handover-reason">交接原因</label>' +
          '<input id="handover-reason" class="input" value="离职交接" maxlength="120"></div>' +
        '<label class="check"><input type="checkbox" id="handover-disable" checked> 交接后停用源账户</label>' +
        '<label class="check"><input type="checkbox" id="handover-role"> 同时转移管理台角色（高危）</label>',
      onSubmit: async function (ctx) {
        const form = ctx.form;
        const target = String((form.querySelector('#handover-target') || {}).value || '');
        const reason = String((form.querySelector('#handover-reason') || {}).value || '离职交接');
        const disable = !!((form.querySelector('#handover-disable') || {}).checked);
        const inheritRole = !!((form.querySelector('#handover-role') || {}).checked);
        if (!target) throw new Error('请选择接收账户');
        const preview = await api('/accounts/' + enc(username) + '/inherit/preview?target=' +
          encodeURIComponent(target));
        const rules = preview.rules || [];
        const groups = preview.groups || [];
        if (!rules.length && !groups.length) {
          throw new Error('源账户没有可继承的权限或组，已取消交接');
        }
        openConfirmModal({
          title: '确认交接：' + username + ' → ' + target,
          danger: true,
          reversible: true,
          confirmText: '执行交接',
          message:
            '<p><strong>将转移 ' + rules.length + ' 条直接授权（' +
              (preview.counts || {}).repos + ' 个仓库）与 ' + groups.length + ' 个组。</strong></p>' +
            (inheritRole ? '<p>同时转移管理台角色：<strong>' + esc(preview.console_role || '—') +
              '</strong>（需要另一名超管复核流程请改用原「权限继承」）</p>' : '') +
            (disable ? '<p>交接后源账户将被停用。</p>' : '<p>源账户保持启用。</p>') +
            ((preview.warnings || []).length
              ? '<p class="small">提示：' + (preview.warnings || []).map(esc).join('；') + '</p>' : '') +
            '<p class="small muted">执行后可在「交接记录」查看并在 24 小时内回滚。</p>',
          onConfirm: async function () {
            const result = await api('/accounts/' + enc(username) + '/inherit', {
              method: 'POST',
              body: { target: target, reason: reason, disable_source: disable,
                      inherit_console_role: inheritRole },
            });
            const summary = result.summary || {};
            const moved = (summary.rules || []).filter(function (rule) { return rule.ok; }).length;
            toast('交接完成：' + moved + ' 条授权、' + (summary.groups_inherited || []).length + ' 个组',
              'success');
            await viewRequests(parseRoute(), routeToken).catch(function () {});
            go('#/handovers');
          },
        });
      },
    });
  }

  async function openRepoSubscribeModal(name) {
    let items = [];
    try {
      const data = await api('/me/subscriptions');
      items = data.items || [];
    } catch (err) {
      toast(failMessage(err), 'error');
      return;
    }
    const existing = items.filter(function (item) { return item.repo === name; });
    const currentPaths = existing.map(function (item) { return item.path; }).join('、') || '（未订阅）';
    openFormModal({
      title: '订阅权限变更',
      subtitle: '该仓库/路径下发生授权、撤销、交接或成员变更时，会给你发站内通知',
      submitText: '保存订阅',
      body:
        '<p class="small">仓库：<strong>' + esc(name) + '</strong>；当前订阅：' + esc(currentPaths) + '</p>' +
        '<div class="field"><label class="field-label" for="sub-path">路径前缀</label>' +
          '<input id="sub-path" class="input mono" value="/" placeholder="/ 或 /trunk/src"></div>' +
        '<label class="check"><input type="checkbox" id="sub-enabled" checked> 接收该范围（含子路径）的权限变更通知</label>',
      onSubmit: async function (ctx) {
        const form = ctx.form;
        await api('/me/subscriptions', {
          method: 'PUT',
          body: {
            repo: name,
            path: String((form.querySelector('#sub-path') || {}).value || '/').trim() || '/',
            enabled: !!((form.querySelector('#sub-enabled') || {}).checked),
          },
        });
        toast('订阅设置已保存', 'success');
        closeModal(true);
        onRoute();
      },
    });
  }

  async function viewMe(route, token) {
    setView(loadingView('正在加载个人中心…', { cards: false }));
    const meDays = Math.max(7, Math.min(Number(state.meCommitsDays) || 30, 180));
    const data = await api('/me/profile?days=' + meDays);
    if (token !== routeToken) return;

    const access = Array.isArray(data.access) ? data.access : [];
    const commits = data.commits || {};
    const series = Array.isArray(commits.series) ? commits.series : [];
    const maxCommits = Math.max(1, ...series.map(function (item) { return Number(item.commits) || 0; }));
    const accessSource = (Array.isArray(data.access_paths) && data.access_paths.length)
      ? data.access_paths
      : access.filter(function (row) { return row.access !== 'none'; });
    const visible = accessSource;
    const meAccessFilter = String(state.meAccessFilter || 'all');
    const filteredAccess = meAccessFilter === 'all' ? visible
      : visible.filter(function (row) { return row.access === meAccessFilter; });
    state.meAccessRows = visible;
    const accessPageSize = 20;
    const accessPages = Math.max(1, Math.ceil(filteredAccess.length / accessPageSize));
    const accessPage = Math.min(Math.max(1, Number(state.meAccessPage) || 1), accessPages);
    state.meAccessPage = accessPage;
    const listed = filteredAccess.slice((accessPage - 1) * accessPageSize, accessPage * accessPageSize);
    const accessFilters = [
      ['all', '全部'], ['readwrite', '可写'], ['read', '只读'],
    ].map(function (pair) {
      const count = pair[0] === 'all' ? visible.length
        : visible.filter(function (row) { return row.access === pair[0]; }).length;
      return '<button type="button" class="btn btn-sm ' +
        (meAccessFilter === pair[0] ? 'btn-primary' : 'btn-subtle') +
        '" data-act="me-access-filter" data-filter="' + pair[0] + '">' +
        pair[1] + '（' + count + '）</button>';
    }).join('');
    const accessToolbar = '<div class="btn-row" style="justify-content:space-between;margin-bottom:10px">' +
      '<span class="btn-row">' + accessFilters + '</span>' +
      '<button type="button" class="btn btn-sm btn-subtle" data-act="me-access-copy">复制权限清单</button>' +
      '</div>';
    const groupsText = (data.groups && data.groups.length)
      ? data.groups.map(function (g) { return '@' + g; }).join('、')
      : '（未加入任何组）';

    const timelinePanel = '<section class="panel" style="margin:16px 0">' +
      panelHead('权限时间线', '与你的权限相关的申请、审批、交接、组与属性变更', '') +
      '<div class="panel-body flush" id="me-permission-timeline">' +
        '<p class="muted small" style="padding:12px">正在加载时间线…</p>' +
      '</div></section>';
    window.setTimeout(function () { loadPermissionTimeline(0, false); }, 120);
    const subscriptionPanel = '<section class="panel" style="margin:16px 0">' +
      panelHead('我订阅的权限变更', '仓库/路径发生授权或撤销时会通过通知中心提醒你', '') +
      '<div class="panel-body flush" id="me-subscriptions">' +
        '<p class="muted small" style="padding:12px">正在加载订阅…</p>' +
      '</div></section>';
    window.setTimeout(function () { loadMySubscriptions(); }, 120);
    const expiring = Array.isArray(data.expiring) ? data.expiring : [];
    const expiringPanel = expiring.length
      ? '<section class="panel" style="margin:16px 0"><div class="panel-head"><div class="panel-head-main">' +
          '<h2 class="panel-title">即将到期的权限</h2><span class="panel-sub">到期后自动回收，可一键续期</span></div></div>' +
          '<div class="panel-body flush"><div class="table-wrap"><table class="data">' +
          '<thead><tr><th scope="col">仓库</th><th scope="col">路径</th><th scope="col">权限</th><th scope="col">到期日</th><th scope="col">剩余</th><th class="cell-actions">操作</th></tr></thead><tbody>' +
          expiring.map(function (row) {
            return '<tr><td class="mono">' + esc(row.repo) + '</td><td class="mono">' + esc(row.path || '/') + '</td>' +
              '<td>' + esc(row.access) + '</td><td class="small">' + esc(row.expires_at) + '</td>' +
              '<td><span class="badge ' + (row.days_left <= 1 ? 'badge-danger' : 'badge-warn') + '">' +
              esc(row.days_left) + ' 天</span></td>' +
              '<td class="cell-actions"><button type="button" class="btn btn-sm btn-primary" data-act="request-renew" data-id="' +
              esc(row.id) + '">续期 30 天</button></td></tr>';
          }).join('') + '</tbody></table></div></div></section>'
      : '';
    const bars = series.slice(-Math.min(meDays, 90)).map(function (item) {
      const height = Math.max(2, Math.round((Number(item.commits) || 0) / maxCommits * 48));
      return '<i style="height:' + height + 'px" title="' + esc(item.date + '：' + item.commits + ' 次') + '"></i>';
    }).join('');
    const accessPager = filteredAccess.length > accessPageSize
      ? '<div class="btn-row" style="justify-content:space-between;margin-top:10px">' +
          '<span class="muted small">第 ' + accessPage + '/' + accessPages + ' 页 · 共 ' + filteredAccess.length + ' 条权限</span>' +
          '<span class="btn-row">' +
            '<button type="button" class="btn btn-sm btn-subtle" data-act="me-access-page" data-page="' + (accessPage - 1) + '"' + (accessPage <= 1 ? ' disabled' : '') + '>上一页</button>' +
            '<button type="button" class="btn btn-sm btn-subtle" data-act="me-access-page" data-page="' + (accessPage + 1) + '"' + (accessPage >= accessPages ? ' disabled' : '') + '>下一页</button>' +
          '</span></div>'
      : '';

    let meHygiene = null;
    try {
      meHygiene = await api('/commit-audit?scope=mine');
    } catch (err) {
      meHygiene = null;
    }
    if (token !== routeToken) return;

    setView(
      pageHead('个人中心', '当前登录账户的信息、权限范围与提交情况。',
        '<button type="button" class="btn btn-subtle btn-sm" data-act="revoke-sessions">退出所有设备</button>') +
      '<div class="metric-grid">' +
        metricCard('我的角色', esc(roleLabel(data.role)), 'shield', esc(data.user)) +
        metricCard('可访问仓库', String(data.readable || 0), 'repo', '共 ' + access.length + ' 个仓库') +
        metricCard('可写仓库', String(data.writable || 0), 'audit', '可提交代码') +
        metricCard('近 ' + meDays + ' 天提交', String(commits.total || 0), 'clock', '仅统计本人') +
        (data.management
          ? metricCard('可管理仓库', String(data.management.count || 0), 'shield',
              (data.management.groups || []).length
                ? '管理组：' + data.management.groups.map(function (g) { return '@' + g; }).join('、')
                : '未绑定管理组')
          : '') +
      '</div>' + (meHygiene ? meHygienePanelHTML(meHygiene) : '') +
      expiringPanel + timelinePanel + subscriptionPanel +
      '<div class="profile-grid">' +
        '<section class="panel">' + panelHead('账户信息', '来自 VisualSVN 账户体系', '') +
          '<div class="panel-body"><dl class="kv-list">' +
            kvRow('用户名', esc(data.user)) +
            kvRow('显示名', (data.display_name ? esc(data.display_name) : '<span class="muted">未设置</span>') +
              ' <button type="button" class="link-btn" data-act="user-display-edit" data-username="' + esc(data.user) + '">设置</button>') +
            kvRow('角色', esc(roleLabel(data.role))) +
            kvRow('认证方式', esc(data.auth || 'Basic 认证')) +
            kvRow('所属组', esc(groupsText)) +
          '</dl></div></section>' +
        '<section class="panel">' + panelHead('修改密码', '仅影响当前账户', '') +
          '<div class="panel-body">' + passwordFormHTML() + '</div></section>' +
      '</div>' +
      (data.management
        ? '<section class="panel" style="margin-top:18px">' +
            panelHead('我的管理范围', '你只能管理这些组下的仓库', '') +
            '<div class="panel-body">' +
              '<p class="muted small">管理组：' +
                ((data.management.groups || []).length
                  ? data.management.groups.map(function (g) { return '<code class="mono">@' + esc(g) + '</code>'; }).join(' ')
                  : '（未绑定任何组，请联系超级管理员）') +
              '</p>' +
              ((data.management.repos || []).length
                ? '<div class="table-wrap"><table class="data compact"><thead><tr><th scope="col">可管理仓库</th><th scope="col"></th></tr></thead><tbody>' +
                    data.management.repos.map(function (name) {
                      return '<tr><td class="mono">' + esc(name) + '</td>' +
                        '<td class="cell-right"><a class="btn btn-sm btn-ghost" href="#/repos/' + encodeURIComponent(name) + '">打开</a></td></tr>';
                    }).join('') + '</tbody></table></div>'
                : emptyState({ icon: 'repo', title: '当前没有可管理的仓库',
                  desc: '仓库在 VisualSVN 里创建后会自动出现在这里。' })) +
            '</div></section>'
        : '') +
      '<section class="panel" style="margin-top:18px">' +
        panelHead('我最近的提交', '近 ' + meDays + ' 天，按仓库汇总',
          [14, 30, 90].map(function (days) {
            return '<button type="button" class="btn btn-sm ' +
              (meDays === days ? 'btn-primary' : 'btn-subtle') +
              '" data-act="me-commits-days" data-days="' + days + '">' + days + ' 天</button>';
          }).join('')) +
        '<div class="panel-body">' +
          (series.length ? '<div class="spark-bars">' + bars + '</div>' : '') +
          ((commits.repos && commits.repos.length)
            ? '<div class="table-wrap" style="margin-top:12px"><table class="data compact"><thead><tr><th scope="col">仓库</th><th scope="col">提交数</th></tr></thead><tbody>' +
                commits.repos.map(function (row) {
                  return '<tr><td><a href="' + hashFor('repos/' + encodeURIComponent(row.repo)) + '">' + esc(row.repo) + '</a></td><td>' + esc(row.commits) + '</td></tr>';
                }).join('') + '</tbody></table></div>'
            : '<p class="hint">近 ' + meDays + ' 天没有以该账户提交的记录。</p>') +
        '</div></section>' +
      '<section class="panel" style="margin-top:18px">' +
        panelHead('我的权限', '按仓库根路径的生效权限（含组授权）', '') +
        '<div class="panel-body">' +
          accessToolbar +
          (filteredAccess.length
            ? '<div class="table-wrap"><table class="data compact"><thead><tr>' +
                '<th scope="col">仓库</th><th scope="col">路径</th><th scope="col">权限</th><th scope="col"></th></tr></thead><tbody>' +
                listed.map(function (row) {
                  return '<tr><td><a href="' + hashFor('repos/' + encodeURIComponent(row.repo)) + '">' + esc(row.repo) + '</a></td>' +
                    '<td class="mono small">' + esc(row.path || '/') + '</td>' +
                    '<td>' + accessChip(row.access) + '</td>' +
                    '<td class="cell-right"><a class="btn btn-ghost btn-sm" href="' +
                      hashFor('repos/' + encodeURIComponent(row.repo)) + '">详情</a></td></tr>';
                }).join('') +
                '</tbody></table></div>' +
                accessPager
            : emptyState({
                icon: 'key',
                title: visible.length ? '当前筛选条件下没有权限记录' : '这个账户还没有任何仓库权限',
                desc: visible.length ? '清空筛选条件后再看全部记录。' : '联系管理员分配权限。'
              })) +
        '</div></section>'
    );

    const form = document.getElementById('pw-form');
    if (form) {
      form.addEventListener('submit', async function (event) {
        event.preventDefault();
        const oldPassword = form.old_password.value;
        const newPassword = form.new_password.value;
        const confirm = form.confirm_password.value;
        if (newPassword !== confirm) { toast('两次输入的新密码不一致', 'error'); return; }
        const button = form.querySelector('button[type="submit"]');
        button.disabled = true;
        try {
          await api('/me/password', { method: 'POST', body: { old_password: oldPassword, new_password: newPassword } });
          toast('密码已更新，正在重新登录…', 'ok');
          form.reset();
          // the browser still holds the old Basic credential: ask it to re-auth
          setTimeout(function () {
            fetch(API_ROOT + '/logout', { method: 'POST', credentials: 'same-origin',
              headers: { 'X-VSVN-Console': '1' } }).finally(function () {
              location.replace('/login');
            });
          }, 1200);
        } catch (err) {
          toast(err.message || '修改密码失败', 'error');
        } finally {
          button.disabled = false;
        }
      });
    }
    loadMeQualityPending();
  }


  /* ======================================================================
   * 批量授权：1000+ 仓库时逐个改权限不现实
   * ==================================================================== */
  const GRANT = { page: 1, pages: 1, query: '', selected: new Set(), history: {} };

  async function viewGrant(route, token) {
    setView(loadingView('正在加载仓库列表…', { cards: false }));
    const users = (await api('/users').catch(function () { return { items: [] }; })).items || [];

    setView(
      pageHead('批量授权', '一次给多个仓库追加同一条权限规则；写的是各仓库自己的 authz 文件，立即生效。', '') +
      '<div class="grant-grid">' +
        '<section class="panel">' +
          panelHead('1. 选择仓库', '<span id="grant-total">—</span>', '') +
          '<div class="panel-body">' +
            '<div class="grant-toolbar">' +
              '<input id="grant-search" class="input" type="search" placeholder="搜索仓库名（服务端全量）…" autocomplete="off">' +
              '<button type="button" class="btn btn-subtle btn-sm" data-act="grant-page-all">全选本页</button>' +
              '<button type="button" class="btn btn-subtle btn-sm" data-act="grant-clear">清空已选</button>' +
              '<span class="grant-count" id="grant-count">已选 0 个</span>' +
            '</div>' +
            '<div class="grant-list" id="grant-list"></div>' +
            '<div class="grant-pager" id="grant-pager"></div>' +
          '</div>' +
        '</section>' +
        '<section class="panel">' +
          panelHead('2. 规则', '账户或组，例如 alice 或 @group1-hard', '') +
          '<div class="panel-body"><div class="stack">' +
            '<label class="field"><span class="field-label">账户 / 组</span>' +
              '<input id="grant-account" class="input" type="text" list="accounts-groups-dl" placeholder="alice 或 @group1-hard" autocomplete="off"></label>' +
            '<label class="field"><span class="field-label">权限</span>' +
              '<select id="grant-access" class="input">' +
                '<option value="rw">读写 rw</option><option value="r">只读 r</option><option value="none">无权限 none</option>' +
              '</select></label>' +
            '<label class="field"><span class="field-label">路径</span>' +
              '<input id="grant-path" class="input" type="text" value="/" placeholder="/"></label>' +
            '<p class="hint">路径为仓库内路径，默认 <code>/</code> 表示整个仓库；已有同名规则会被覆盖。</p>' +
            '<div class="form-actions"><button type="button" class="btn btn-primary" data-act="grant-apply">应用到所选仓库</button></div>' +
            '<div id="grant-result" class="grant-result" hidden></div>' +
          '</div></div>' +
        '</section>' +
      '</div>'
    );

    const prefillAccount = String(route.query.get('account') || '').trim();
    if (prefillAccount) {
      const accountInput = document.getElementById('grant-account');
      if (accountInput) accountInput.value = prefillAccount;
    }
    // 下拉同时列出账户与 @组（加载是异步的，失败也不影响手填）。
    ensureGrantAccountOptions();
    const list = document.getElementById('grant-list');
    const pager = document.getElementById('grant-pager');
    const count = document.getElementById('grant-count');
    const totalLabel = document.getElementById('grant-total');
    const search = document.getElementById('grant-search');

    function syncCount() {
      count.textContent = '已选 ' + GRANT.selected.size + ' 个';
    }

    function renderList(items) {
      list.innerHTML = items.map(function (repo) {
        const checked = GRANT.selected.has(repo.name) ? ' checked' : '';
        return '<label class="grant-row" data-name="' + esc(repo.name) + '">' +
          '<input type="checkbox" value="' + esc(repo.name) + '"' + checked + '>' +
          '<span class="grant-name">' + esc(repo.name) + '</span>' +
          '<span class="grant-meta">r' + esc(repo.revision || 0) + ' · ' + esc(repo.size_text || '') + '</span>' +
          '</label>';
      }).join('') || emptyState({ icon: 'search', title: '没有匹配的仓库', desc: '换个关键字再试。' });
    }

    function renderPager(pages) {
      GRANT.pages = pages;
      pager.innerHTML = pages > 1
        ? '<button type="button" class="btn btn-subtle btn-sm" data-page="' + (GRANT.page - 1) + '"' +
            (GRANT.page <= 1 ? ' disabled' : '') + '>上一页</button>' +
          '<span class="grant-page-info">第 ' + GRANT.page + ' / ' + pages + ' 页</span>' +
          '<button type="button" class="btn btn-subtle btn-sm" data-page="' + (GRANT.page + 1) + '"' +
            (GRANT.page >= pages ? ' disabled' : '') + '>下一页</button>'
        : '';
      pager.querySelectorAll('[data-page]').forEach(function (button) {
        button.addEventListener('click', function () {
          const next = Number(button.getAttribute('data-page'));
          if (next >= 1 && next <= GRANT.pages && next !== GRANT.page) {
            GRANT.page = next;
            load();
          }
        });
      });
    }

    async function load() {
      const query = GRANT.query ? '&q=' + encodeURIComponent(GRANT.query) : '';
      const data = await api('/repos?page=' + GRANT.page + '&size=100&sort=name&order=asc' + query);
      if (Array.isArray(data.items)) renderList(data.items);
      if (totalLabel) totalLabel.textContent = '共 ' + (data.total || 0) + ' 个';
      renderPager(data.pages || 1);
      syncCount();
    }

    list.addEventListener('change', function (event) {
      const input = event.target.closest('input[type=checkbox]');
      if (!input) return;
      if (input.checked) GRANT.selected.add(input.value);
      else GRANT.selected.delete(input.value);
      syncCount();
    });

    let timer = null;
    search.addEventListener('input', function () {
      clearTimeout(timer);
      timer = setTimeout(function () {
        GRANT.query = search.value.trim();
        GRANT.page = 1;
        load();
      }, 250);
    });

    document.querySelector('[data-act="grant-page-all"]').addEventListener('click', function () {
      list.querySelectorAll('input[type=checkbox]').forEach(function (input) {
        input.checked = true;
        GRANT.selected.add(input.value);
      });
      syncCount();
    });
    document.querySelector('[data-act="grant-clear"]').addEventListener('click', function () {
      GRANT.selected.clear();
      list.querySelectorAll('input[type=checkbox]').forEach(function (input) { input.checked = false; });
      syncCount();
    });

    document.querySelector('[data-act="grant-apply"]').addEventListener('click', async function (event) {
      const selected = Array.from(GRANT.selected);
      const account = document.getElementById('grant-account').value.trim();
      const access = document.getElementById('grant-access').value;
      const path = document.getElementById('grant-path').value.trim() || '/';
      const box = document.getElementById('grant-result');
      if (!selected.length) { toast('请先勾选仓库', 'error'); return; }
      if (!account) { toast('请填写账户或组', 'error'); return; }
      // 批量授权一次可能写几十个仓库的 authz，必须先给出影响面再执行（验收视角 3 的 P2-1）
      openConfirmModal({
        title: '确认批量授权',
        danger: true,
        reversible: true,
        confirmText: '写入 ' + selected.length + ' 个仓库',
        message: '<p>将对 <strong>' + selected.length + ' 个仓库</strong>把账户/组 <strong>' + esc(account) +
          '</strong> 在路径 <code class="mono">' + esc(path) + '</code> 的权限设置为 <strong>' + esc(access) + '</strong>。</p>' +
          '<p class="muted small">涉及：' + esc(selected.slice(0, 8).join('、')) +
          (selected.length > 8 ? ' 等 ' + selected.length + ' 个' : '') +
          '。写入立即生效，可在结果区使用「撤销本次批量」回滚。</p>',
        onConfirm: async function () {
          const result = await api('/repos/batch/access', {
            method: 'POST',
            body: { repos: selected, account: account, access: access, path: path },
          });
          box.hidden = false;
          box.hidden = false;
          box.innerHTML = '<p class="grant-ok">已为 ' + result.applied.length + ' 个仓库写入规则 ' +
            esc(account) + ' = ' + esc(access) + '（路径 ' + esc(path) + '）。</p>' +
            (result.failed.length
              ? '<p class="grant-fail">失败 ' + result.failed.length + ' 个：' +
                result.failed.slice(0, 6).map(function (f) { return esc(f.repo) + '（' + esc(f.error) + '）'; }).join('、') + '</p>'
              : '');
          GRANT.history = result.history || {};
          if (result.applied && result.applied.length && Object.keys(GRANT.history).length) {
            box.innerHTML += '<p><button type="button" class="btn btn-sm btn-subtle" data-act="grant-undo">撤销本次批量（' +
              Object.keys(GRANT.history).length + ' 个仓库）</button></p>';
          }
          toast('已应用到 ' + result.applied.length + ' 个仓库', 'ok');
        },
      });
      return;
    });

    async function legacyGrantApply(event) {
      const selected = Array.from(GRANT.selected);
      const account = document.getElementById('grant-account').value.trim();
      const access = document.getElementById('grant-access').value;
      const path = document.getElementById('grant-path').value.trim() || '/';
      const box = document.getElementById('grant-result');
      const button = event.currentTarget;
      button.disabled = true;
      button.textContent = '写入中…';
      try {
        const result = await api('/repos/batch/access', {
          method: 'POST',
          body: { repos: selected, account: account, access: access, path: path },
        });
        box.hidden = false;
        box.innerHTML = '<p class="grant-ok">已为 ' + result.applied.length + ' 个仓库写入规则 ' +
          esc(account) + ' = ' + esc(access) + '（路径 ' + esc(path) + '）。</p>' +
          (result.failed.length
            ? '<p class="grant-fail">失败 ' + result.failed.length + ' 个：' +
              result.failed.slice(0, 6).map(function (f) { return esc(f.repo) + '（' + esc(f.error) + '）'; }).join('、') + '</p>'
            : '');
        GRANT.history = result.history || {};
        if (result.applied && result.applied.length && Object.keys(GRANT.history).length) {
          box.innerHTML += '<p><button type="button" class="btn btn-sm btn-subtle" data-act="grant-undo">撤销本次批量（' +
            Object.keys(GRANT.history).length + ' 个仓库）</button></p>';
        }
        toast('已应用到 ' + result.applied.length + ' 个仓库', 'ok');
      } catch (err) {
        toast(err.message || '批量授权失败', 'error');
      } finally {
        button.disabled = false;
        button.textContent = '应用到所选仓库';
      }
    }

    await load();
  }


  /* ======================================================================
   * 收藏与最近访问（本地存储，够用且不增加服务端负担）
   * ==================================================================== */
  const FAV_KEY = 'slk-fav-repos';
  const RECENT_KEY = 'slk-recent-repos';

  function storeList(key) {
    try {
      const value = JSON.parse(localStorage.getItem(key) || '[]');
      return Array.isArray(value) ? value.filter(function (item) { return typeof item === 'string'; }) : [];
    } catch (err) {
      return [];
    }
  }

  function storeListWrite(key, list) {
    try { localStorage.setItem(key, JSON.stringify(list)); } catch (err) { /* quota / private mode */ }
  }

  function favorites() { return storeList(FAV_KEY); }
  function isFavorite(name) { return favorites().indexOf(name) !== -1; }

  function toggleFavorite(name) {
    const list = favorites();
    const at = list.indexOf(name);
    if (at === -1) list.unshift(name);
    else list.splice(at, 1);
    storeListWrite(FAV_KEY, list.slice(0, 50));
    const button = document.querySelector('[data-act="repo-fav"]');
    if (button) {
      button.classList.toggle('btn-primary', at === -1);
      button.textContent = at === -1 ? '★ 已收藏' : '☆ 收藏';
    }
    toast(at === -1 ? '已加入收藏' : '已取消收藏', 'ok');
  }

  function pushRecent(name) {
    if (!name) return;
    const list = storeList(RECENT_KEY).filter(function (item) { return item !== name; });
    list.unshift(name);
    storeListWrite(RECENT_KEY, list.slice(0, 12));
  }

  async function repoCardsHTML(names, emptyText) {
    if (!names.length) return emptyState({ icon: 'repo', title: emptyText, desc: '可以换个关键字，或清空搜索条件。' });
    const rows = await Promise.all(names.map(function (name) {
      return api('/repos?q=' + encodeURIComponent(name) + '&size=5')
        .then(function (data) {
          return (data.items || []).find(function (item) { return item.name === name; }) || { name: name, missing: true };
        })
        .catch(function () { return { name: name, missing: true }; });
    }));
    return '<div class="fav-list">' + rows.map(function (repo) {
      if (repo.missing) {
        return '<div class="fav-row is-missing"><span class="fav-name">' + esc(repo.name) + '</span>' +
          '<span class="fav-meta">已删除或无权访问</span></div>';
      }
      return '<a class="fav-row" href="' + hashFor('repos/' + encodeURIComponent(repo.name)) + '">' +
        '<span class="fav-name">' + esc(repo.name) + '</span>' +
        '<span class="fav-desc">' + esc(repo.description || '—') + '</span>' +
        '<span class="fav-meta">r' + esc(repo.revision || 0) + ' · ' + esc(repo.size_text || '') + '</span>' +
        '</a>';
    }).join('') + '</div>';
  }

  async function viewStarred(route, token) {
    setView(loadingView('正在加载收藏…', { cards: false }));
    const favs = favorites();
    const recent = storeList(RECENT_KEY);
    const favHTML = await repoCardsHTML(favs, '还没有收藏。进入任意仓库详情，点「☆ 收藏」。');
    if (token !== routeToken) return;
    const recentHTML = await repoCardsHTML(recent, '最近没有打开过仓库。');
    if (token !== routeToken) return;

    setView(
      pageHead('收藏与最近', '收藏和最近打开的仓库保存在本机浏览器，不占服务端存储。',
        '<button type="button" class="btn btn-subtle btn-sm" data-act="fav-clear-recent">清空最近访问</button>') +
      '<section class="panel">' + panelHead('我的收藏', favs.length + ' 个', '') +
        '<div class="panel-body">' + favHTML + '</div></section>' +
      '<section class="panel" style="margin-top:18px">' + panelHead('最近访问', recent.length + ' 个', '') +
        '<div class="panel-body">' + recentHTML + '</div></section>'
    );

    const clear = document.querySelector('[data-act="fav-clear-recent"]');
    if (clear) {
      clear.addEventListener('click', function () {
        storeListWrite(RECENT_KEY, []);
        toast('已清空最近访问', 'ok');
        go(hashFor('starred'));
      });
    }
  }



  /* ======================================================================
   * 分组管理：组成员写 VisualSVN groups.conf，显示名/说明存控制台数据库
   * ==================================================================== */
  function groupMemberLabel(member) {
    return member.display_name
      ? esc(member.display_name) + ' <span class="muted mono">(' + esc(member.username) + ')</span>'
      : esc(member.username);
  }

  function openGroupImpact(groupName) {
    openFormModal({
      title: '加组影响面预览',
      subtitle: '只读计算：把某账户加入 @' + groupName + ' 后，会新增或升级哪些仓库/路径权限',
      submitText: '预览',
      keepOpen: true,
      body:
        '<div class="field"><label class="field-label" for="impact-account">账户 *</label>' +
          '<input id="impact-account" class="input mono" list="users-dl" placeholder="如 changhongyu">' +
        '</div><div id="impact-result" class="callout" hidden></div>',
      onSubmit: async function (ctx) {
        const account = String((ctx.form.querySelector('#impact-account') || {}).value || '').trim();
        const box = ctx.form.querySelector('#impact-result');
        if (!account) throw new Error('请填写账户');
        const result = await api('/groups/' + enc(groupName) + '/impact?account=' +
          encodeURIComponent(account));
        const impact = result.impact || {};
        const items = impact.items || [];
        if (box) {
          box.hidden = false;
          box.className = 'callout ' + (items.length ? 'callout-warn' : 'callout-ok');
          box.innerHTML = '<strong>' + esc(account) + (impact.already_member
              ? ' 已经在 @' + esc(groupName) + ' 中，无新增权限'
              : items.length ? ' 将新增/升级 ' + items.length + ' 条路径权限' : ' 无新增权限') +
            '</strong>' +
            (impact.new_repos && impact.new_repos.length
              ? '<p class="small">新仓库：' + esc(impact.new_repos.slice(0, 8).join('、')) +
                (impact.new_repos.length > 8 ? '…' : '') + '</p>' : '') +
            (impact.upgrade_repos && impact.upgrade_repos.length
              ? '<p class="small">权限升级：' + esc(impact.upgrade_repos.slice(0, 8).join('、')) +
                (impact.upgrade_repos.length > 8 ? '…' : '') + '</p>' : '') +
            (items.length
              ? '<div class="table-wrap" style="max-height:260px;overflow:auto;margin-top:8px">' +
                '<table class="data"><thead><tr><th scope="col">仓库</th><th scope="col">路径</th><th scope="col">当前</th><th scope="col">加入后</th></tr></thead><tbody>' +
                items.slice(0, 50).map(function (item) {
                  return '<tr><td class="mono small">' + esc(item.repo) + '</td>' +
                    '<td class="mono small">' + esc(item.path) + '</td>' +
                    '<td>' + esc(item.before) + '</td><td><strong>' + esc(item.after) + '</strong></td></tr>';
                }).join('') + '</tbody></table></div>' : '');
        }
      },
    });
  }

  async function viewGroups(route, token) {
    if (!isSuperadmin()) {
      setView(pageHead('分组') + noPermissionState('管理分组', '只有超级管理员可以创建和调整分组。'));
      return;
    }
    setView(loadingView('正在加载分组…', { cards: false }));
    const [groupsResult, directoryResult] = await Promise.all([
      settle(api('/groups')),
      settle(api('/accounts/directory')),
    ]);
    if (token !== routeToken) return;
    if (!groupsResult.ok) throw groupsResult.error;
    const groups = Array.isArray(groupsResult.data.items) ? groupsResult.data.items : [];
    const directory = directoryResult.ok && Array.isArray(directoryResult.data.items)
      ? directoryResult.data.items.filter(function (item) { return item.state === 'active'; })
      : [];
    state.groupsData = groups;
    state.directoryData = directory;

    const rows = groups.map(function (group) {
      return '<tr>' +
        '<td><span class="mono">@' + esc(group.name) + '</span></td>' +
        '<td>' + (group.display_name ? esc(group.display_name) : '<span class="muted">未设置</span>') + '</td>' +
        '<td>' + (group.members.length
          ? group.members.map(function (m) { return '<span class="chip">' + groupMemberLabel(m) + '</span>'; }).join(' ')
          : '<span class="muted">无成员</span>') + '</td>' +
        '<td>' + esc(group.repos_count) + (group.repos.length
          ? ' <span class="muted small" title="' + esc(group.repos.join('、')) + '">（' + esc(group.repos.slice(0, 3).join('、')) + (group.repos.length > 3 ? '…' : '') + '）</span>'
          : '') + '</td>' +
        '<td class="cell-actions">' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="group-perms" data-group="' + esc(group.name) + '">权限</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="group-impact" data-group="' + esc(group.name) + '">影响面</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="group-perm-preview" data-group="' + esc(group.name) + '">权限影响预览</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="group-edit" data-group="' + esc(group.name) + '">编辑</button>' +
          '<button type="button" class="btn btn-sm btn-danger" data-act="group-delete" data-group="' + esc(group.name) + '">删除</button>' +
        '</td></tr>';
    }).join('');

    setView(
      pageHead(
        '分组',
        '分组成员写入 VisualSVN 的 groups.conf（立即生效，无需重启）；显示名和说明由控制台数据库保存。',
        '<button type="button" class="btn btn-primary" data-act="group-create">' + ico('plus') + ' 新建分组</button>'
      ) +
      '<div class="metric-grid">' +
        metricCard('分组数', String(groups.length), 'users', '用于仓库授权与管理员分权') +
        metricCard('已绑定管理员', String((directory || []).filter(function (item) { return (item.groups || []).length; }).length), 'shield', '按组管理员数') +
        metricCard('被仓库引用', String(groups.filter(function (g) { return g.repos_count > 0; }).length), 'repo', '有仓库授权引用') +
        metricCard('缺组提醒', String(groups.filter(function (g) { return g.count === 0; }).length), 'alert', '没有成员的分组') +
      '</div>' +
      '<section class="panel">' +
        panelHead('分组列表', groups.length + ' 个分组', '') +
        '<div class="panel-body flush">' +
          (groups.length
            ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">组名</th><th scope="col">显示名</th><th scope="col">成员</th><th scope="col">引用仓库</th><th class="cell-actions">操作</th></tr></thead><tbody>' + rows + '</tbody></table></div>'
            : emptyState({ icon: 'users', title: '还没有分组', desc: '新建分组后，可以在仓库授权里用 @组 给整组人开权限。', action: '<button type="button" class="btn btn-primary" data-act="group-create">创建第一个分组</button>' })) +
        '</div></section>'
    );
  }

  async function showExplainDrawer(repo, username) {
    openDrawer({ title: repo, subtitle: '权限解释：' + username, icon: 'lock', body: drawerLoading('正在计算…') });
    try {
      const data = await api('/repos/' + enc(repo) + '/permissions/explain?user=' + encodeURIComponent(username));
      const body = drawerBody();
      if (!body) return;
      body.innerHTML = explainPanelHTML(data.explain);
    } catch (err) {
      const body = drawerBody();
      if (body) body.innerHTML = inlineError(err);
    }
  }

  async function showGroupAccessDrawer(name) {
    const seq = ++drawerSeq;
    openDrawer({ title: '@' + name, subtitle: '分组权限', icon: 'lock', body: drawerLoading('正在加载分组权限…') });
    let data = null;
    try {
      data = await api('/groups/' + enc(name) + '/repos');
    } catch (err) {
      const body = drawerBody();
      if (body) body.innerHTML = inlineError(err);
      return;
    }
    if (seq !== drawerSeq) return;
    const body = drawerBody();
    if (!body) return;
    const items = Array.isArray(data.items) ? data.items : [];
    body.innerHTML =
      '<p class="drawer-note">这里显示 @' + esc(name) + ' 在哪些仓库有规则，以及按 SVN 路径继承后的生效权限。勾选仓库可批量追加或移除规则。</p>' +
      (items.length
        ? '<div class="table-wrap"><table class="data compact"><thead><tr>' +
            '<th style="width:28px"><input type="checkbox" data-act="group-perm-all" aria-label="全选"></th>' +
            '<th scope="col">仓库</th><th scope="col">生效权限</th><th scope="col">路径规则</th></tr></thead><tbody>' +
            items.map(function (item) {
              return '<tr><td><input type="checkbox" class="group-perm-repo" value="' + esc(item.repo) + '"></td>' +
                '<td><a href="#/repos/' + encodeURIComponent(item.repo) + '">' + esc(item.repo) + '</a></td>' +
                '<td>' + accessBadge(item.access) + '</td>' +
                '<td class="muted small">' + item.paths.map(function (p) { return esc(p.path); }).join('、') + '</td></tr>';
            }).join('') + '</tbody></table></div>'
        : emptyState({ icon: 'groups', title: '这个分组还没有仓库规则', desc: '用下面的表单批量授权。' })) +
      '<div class="stack" style="margin-top:14px">' +
        '<label class="field"><span class="field-label">权限</span>' +
          '<select id="group-perm-access" class="input"><option value="rw">读写 rw</option>' +
          '<option value="r">只读 r</option><option value="none">移除该组规则</option></select></label>' +
        '<label class="field"><span class="field-label">路径</span>' +
          '<input id="group-perm-path" class="input mono" value="/" placeholder="/ 或 /trunk"></label>' +
        '<button type="button" class="btn btn-primary" data-act="group-perm-apply" data-group="' + esc(name) + '">应用到所选仓库</button>' +
      '</div>';
  }

  function openGroupModal(group) {
    const editing = Boolean(group);
    const directory = state.directoryData || [];
    const selected = new Set((group && group.members || []).map(function (m) { return String(m.username).toLowerCase(); }));
    const memberRows = directory.map(function (item) {
      const checked = selected.has(String(item.username).toLowerCase()) ? ' checked' : '';
      return '<label class="group-option"><input type="checkbox" name="group-member" value="' + esc(item.username) + '"' + checked + '>' +
        '<span class="mono">' + esc(item.username) + '</span>' +
        (item.display_name ? '<span class="muted">' + esc(item.display_name) + '</span>' : '') +
        (item.role ? '<span class="chip chip-info">' + esc(roleLabel(item.role)) + '</span>' : '') + '</label>';
    }).join('');
    openFormModal({
      title: editing ? '编辑分组' : '新建分组',
      subtitle: editing ? '组名：@' + group.name : '组名写入 VisualSVN groups.conf，立即生效',
      submitText: editing ? '保存分组' : '新建分组',
      body:
        '<div class="callout callout-info">' + ico('info') +
          '<div><strong>组成员由 VisualSVN 校验</strong><p>成员必须是 htpasswd 中已存在的账户；显示名只存控制台数据库，不影响 SVN 认证。</p></div></div>' +
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="group-name">组名 <span class="req">*</span></label>' +
            '<input id="group-name" class="input mono" maxlength="64" value="' + esc(editing ? group.name : '') + '"' +
              (editing ? ' readonly' : '') + ' placeholder="例如：group1-hard"></div>' +
          '<div class="field"><label class="field-label" for="group-display">显示名</label>' +
            '<input id="group-display" class="input" maxlength="32" value="' + esc(editing ? (group.display_name || '') : '') +
              '" placeholder="例如：一部硬件组"></div>' +
        '</div>' +
        '<div class="field"><label class="field-label">成员</label>' +
          (memberRows ? '<div class="group-options">' + memberRows + '</div>' : '<p class="muted small">还没有可用账户。</p>') +
        '</div>' +
        (editing ? '<div class="field"><label class="field-label" for="group-note">说明</label>' +
          '<input id="group-note" class="input" maxlength="140" value="' + esc(group.note || '') + '" placeholder="可选"></div>' : ''),
      async onSubmit({ form }) {
        const name = String(form.querySelector('#group-name').value || '').trim();
        const displayName = String(form.querySelector('#group-display').value || '').trim();
        const noteInput = form.querySelector('#group-note');
        const members = Array.from(form.querySelectorAll('input[name=group-member]:checked')).map(function (input) { return input.value; });
        const payload = { name: name, display_name: displayName, note: noteInput ? noteInput.value.trim() : '', members: members };
        if (editing) {
          await api('/groups/' + enc(group.name), { method: 'PUT', body: payload });
          toast('分组已更新', 'ok');
        } else {
          await api('/groups', { method: 'POST', body: payload });
          toast('分组已创建，授权中可立即使用 @' + name, 'ok');
        }
        const route = parseRoute();
        await viewGroups(route, routeToken);
      },
    });
  }

  function confirmDeleteGroup(name) {
    const group = (state.groupsData || []).find(function (item) { return item.name === name; });
    const repos = group ? group.repos_count : 0;
    openFormModal({
      title: '删除分组',
      subtitle: '@' + name,
      submitText: '删除分组',
      submitDanger: true,
      body:
        '<div class="callout callout-warn">' + ico('alert') +
          '<div><strong>组被删除后，引用它的授权会失效</strong><p>' +
          (repos ? '当前有 ' + repos + ' 个仓库的授权引用了这个组；删除后这些仓库可能对相关成员不可用。' : '当前没有仓库引用这个组。') +
          '</p></div></div>' +
        '<p class="muted small">仅从 VisualSVN groups.conf 移除分组；控制台里的显示名/说明也会一并删除。</p>',
      async onSubmit() {
        try {
          await api('/groups/' + enc(name), { method: 'DELETE', body: { force: true } });
          toast('分组已删除', 'ok');
        } catch (err) {
          toast(failMessage(err), 'error');
        }
        const route = parseRoute();
        await viewGroups(route, routeToken);
      },
    });
  }

  async function createMissingGroups(raw) {
    let names = [];
    try { names = JSON.parse(raw || '[]'); } catch (err) { names = []; }
    names = (names || []).filter(Boolean);
    if (!names.length) return;
    let created = 0;
    for (const name of names) {
      try {
        await api('/groups', { method: 'POST', body: { name: name, members: [] } });
        created += 1;
      } catch (err) {
        if (failMessage(err).indexOf('已存在') === -1) { toast(failMessage(err), 'error'); break; }
      }
    }
    toast('已创建 ' + created + ' 个分组。下一步：到「分组」页为它们添加成员，否则仓库虽然可访问但没人被授权。', 'ok', 9000);
    go('#/groups');
  }

  /* ======================================================================
   * 提交审计：按天 review 所有仓库的提交
   * ==================================================================== */
  function commitPathList(paths) {
    if (!paths) return '<p class="muted small">没有记录变更路径。</p>';
    const rows = String(paths).split('\n').filter(Boolean).map(function (line) {
      const match = line.match(/^([AMDR])\s+(.*)$/);
      const action = match ? match[1] : '?';
      const path = match ? match[2] : line;
      const tone = action === 'A' ? 'added' : (action === 'D' ? 'deleted' : (action === 'R' ? 'renamed' : 'modified'));
      return '<li><span class="path-flag path-' + tone + '">' + esc(action) + '</span>' +
        '<code class="mono">' + esc(path) + '</code></li>';
    }).join('');
    return '<ul class="commit-paths">' + rows + '</ul>';
  }


  /* ======================================================================
   * 权限申请 / 审批 / 到期回收
   * ==================================================================== */
  const REQUEST_STATE_LABELS = {
    pending: ['待审批', 'warn'],
    approved: ['已批准', 'ok'],
    rejected: ['已拒绝', 'danger'],
    expired: ['已到期', 'muted'],
    revoked: ['已撤销', 'muted'],
  };

  function requestStateBadge(state) {
    const info = REQUEST_STATE_LABELS[state] || [state, 'muted'];
    return '<span class="badge badge-' + info[1] + '">' + esc(info[0]) + '</span>';
  }

  function fmtRemaining(seconds) {
    if (seconds === null || seconds === undefined) return '永久';
    if (seconds <= 0) return '已到期';
    const days = Math.floor(seconds / 86400);
    if (days >= 1) return days + ' 天';
    const hours = Math.floor(seconds / 3600);
    if (hours >= 1) return hours + ' 小时';
    return Math.max(1, Math.floor(seconds / 60)) + ' 分钟';
  }

  function fmtWait(seconds) {
    const value = Number(seconds || 0);
    if (value < 60) return '刚刚';
    if (value < 3600) return Math.floor(value / 60) + ' 分钟';
    if (value < 86400) return Math.floor(value / 3600) + ' 小时';
    return Math.floor(value / 86400) + ' 天';
  }

  function requestExpiryText(item) {
    if (!item.expires_at) return '永久';
    return fmtDateTime(item.expires_at);
  }

  function requesterLabel(item) {
    const name = String(item.requester_name || '').trim();
    const account = String(item.requester || '');
    if (name && name !== account) return esc(name) + ' <span class="muted mono">' + esc(account) + '</span>';
    return esc(account);
  }

  function requestRowsHTML(items, mode) {
    if (!items.length) {
      return emptyState({
        icon: 'clock',
        title: mode === 'review' ? '没有待审批的申请' : '还没有提交过权限申请',
        desc: mode === 'review' ? '当有组内成员申请权限时会出现在这里。' : '可以到仓库详情或点击上方「发起申请」提交。',
      });
    }
    const me = (state.me && state.me.username) || '';
    return '<div class="table-wrap"><table class="data"><thead><tr>' +
      (mode === 'review' ? '<th class="cell-check"><input type="checkbox" data-act="request-select-all" aria-label="全选"></th>' : '') +
      (mode === 'review' ? '<th scope="col">申请人</th>' : '') +
      '<th scope="col">仓库</th><th scope="col">路径</th><th scope="col">权限</th><th scope="col">状态</th><th scope="col">等待/期限</th><th scope="col">理由</th>' +
      '<th class="cell-actions">操作</th></tr></thead><tbody>' +
      items.map(function (item) {
        const assignedToOther = mode === 'review' && item.assignee && !isSuperadmin() &&
          String(item.assignee).toLowerCase() !== String(me).toLowerCase();
        let actions = '';
        if (item.state === 'pending') {
          if (mode === 'review') {
            actions = assignedToOther
              ? '<span class="muted small">已转交给 ' + esc(item.assignee_name || item.assignee) + '（只读）</span>'
              : '<button type="button" class="btn btn-sm btn-primary" data-act="request-approve" data-id="' + esc(item.id) + '">批准</button>' +
                '<button type="button" class="btn btn-sm btn-danger" data-act="request-reject" data-id="' + esc(item.id) + '">拒绝</button>' +
                '<button type="button" class="btn btn-sm btn-subtle" data-act="request-transfer" data-id="' + esc(item.id) + '">转交</button>';
          } else {
            actions = '<button type="button" class="btn btn-sm btn-subtle" data-act="request-remind" data-id="' + esc(item.id) + '">催办</button>' +
              '<button type="button" class="btn btn-sm btn-subtle" data-act="request-withdraw" data-id="' + esc(item.id) + '">撤回</button>';
          }
        } else if (item.state === 'approved' && (mode === 'review' || isSuperadmin())) {
          actions = '<button type="button" class="btn btn-sm btn-danger" data-act="request-revoke" data-id="' + esc(item.id) + '">撤销权限</button>';
        } else if (mode === 'mine' && (item.state === 'rejected' || item.state === 'revoked' ||
            item.state === 'expired')) {
          actions = '<button type="button" class="btn btn-sm btn-subtle" data-act="request-again" data-id="' + esc(item.id) + '">再次申请</button>';
        }
        let waiting;
        if (item.state === 'pending') {
          waiting = '<span class="' + (item.overdue ? 'text-danger' : '') + '">已等待 ' + fmtWait(item.age_seconds) +
            (item.overdue ? ' · 超时' : '') + '</span><div class="muted small">到期 ' + esc(requestExpiryText(item)) + '</div>';
        } else {
          waiting = '<span class="muted small">到期 ' + esc(requestExpiryText(item)) + '</span>';
        }
        return '<tr>' +
          (mode === 'review' ? '<td class="cell-check"><input type="checkbox" class="req-check" value="' + esc(item.id) + '" aria-label="选择申请"></td>' : '') +
          (mode === 'review' ? '<td>' + requesterLabel(item) + '</td>' : '') +
          '<td><a href="#/repos/' + encodeURIComponent(item.repo) + '">' + esc(item.repo) + '</a></td>' +
          '<td class="mono">' + esc(item.path || '/') + '</td>' +
          '<td>' + accessBadge(item.access) + '</td>' +
          '<td>' + requestStateBadge(item.state) + '</td>' +
          '<td>' + waiting + '</td>' +
          '<td class="muted">' + esc(item.reason || '—') + '</td>' +
          '<td class="cell-actions">' + (actions || '<span class="muted small">—</span>') + '</td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>';
  }

  function requestStatsHTML(stats) {
    if (!stats) return '';
    const pending = Number(stats.pending || 0);
    const slaHours = Number(stats.sla_pending_hours || 24);
    return '<div class="metric-grid" style="margin-bottom:14px">' +
      metricCard('待审批', String(pending), 'clock', '你负责的组内，超过 ' + slaHours + ' 小时标记为超时') +
      metricCard('超时', String(stats.overdue || 0), 'alert', '等待超过 ' + slaHours + ' 小时') +
      metricCard('平均等待', pending ? fmtWait(stats.avg_wait_seconds) : '—', 'activity', '仅统计待审批') +
      metricCard('最长等待', pending ? fmtWait(stats.max_wait_seconds) : '—', 'history', '仅统计待审批') +
    '</div>';
  }

  function requestBatchToolbarHTML(count) {
    return '<div class="batch-bar">' +
      '<span class="muted small">已选 <strong id="req-selected-count">' + count + '</strong> 条</span>' +
      '<button type="button" class="btn btn-sm btn-primary" data-act="request-batch-approve">批量批准</button>' +
      '<button type="button" class="btn btn-sm btn-danger" data-act="request-batch-reject">批量拒绝</button>' +
    '</div>';
  }

  async function viewRequests(route, token) {
    const tab = String(route.query.get('tab') || 'mine');
    setView(loadingView('正在加载权限申请…', { cards: false }));
    const [mineResult, reviewResult, statsResult] = await Promise.all([
      settle(api('/requests?scope=mine')),
      isAdminPlus() ? settle(api('/requests?scope=review&state=pending')) : Promise.resolve({ ok: true, data: { items: [] } }),
      isAdminPlus() ? settle(api('/requests/stats')) : Promise.resolve({ ok: true, data: {} }),
    ]);
    if (token !== routeToken) return;
    const mine = mineResult.ok ? (mineResult.data.items || []) : [];
    const review = reviewResult.ok ? (reviewResult.data.items || []) : [];
    const stats = statsResult.ok ? statsResult.data : null;
    state.requestsData = { mine: mine, review: review };
    const pendingCount = review.length;
    const tabs = isAdminPlus()
      ? '<div class="seg-tabs">' +
          '<button type="button" class="seg-tab' + (tab === 'mine' ? ' is-active' : '') + '" data-act="request-tab" data-tab="mine">我的申请（' + mine.length + '）</button>' +
          '<button type="button" class="seg-tab' + (tab === 'review' ? ' is-active' : '') + '" data-act="request-tab" data-tab="review">待我审批（' + pendingCount + '）</button>' +
        '</div>'
      : '';
    const isReview = tab === 'review' && isAdminPlus();
    const slaHours = Number((stats && stats.sla_pending_hours) || 0);
    const slaHint = isReview && slaHours
      ? '「超时」指待审批超过 ' + slaHours + ' 小时（可在「权限审批时效」调整）。'
      : '「超时」指待审批超过审批时效（管理员可在「权限审批时效」调整）。';
    const mineFilter = String(route.query.get('mstate') || 'all');
    const mineStates = [
      ['all', '全部'], ['pending', '待审批'], ['approved', '已批准'],
      ['expired', '已到期'], ['rejected', '已拒绝'], ['revoked', '已撤回'],
    ];
    const filteredMine = mineFilter === 'all'
      ? mine
      : mine.filter(function (item) { return item.state === mineFilter; });
    const items = isReview ? review : filteredMine;
    const mineFilters = isReview ? '' : '<div class="btn-row" style="margin:10px 0">' +
      mineStates.map(function (pair) {
        return '<button type="button" class="btn btn-sm ' +
          (mineFilter === pair[0] ? 'btn-primary' : 'btn-subtle') +
          '" data-act="request-mine-filter" data-state="' + pair[0] + '">' +
          pair[1] + '（' + (pair[0] === 'all' ? mine.length :
            mine.filter(function (item) { return item.state === pair[0]; }).length) + '）</button>';
      }).join('') + '</div>';
    setView(
      pageHead('权限申请', '提交权限申请、审批与到期自动回收；' + slaHint,
        '<button type="button" class="btn btn-primary" data-act="request-create">' + ico('plus') + ' 发起申请</button>') +
      (isReview ? requestStatsHTML(stats) : '') +
      tabs + mineFilters +
      (isReview && pendingCount ? requestBatchToolbarHTML(0) : '') +
      '<section class="panel"><div class="panel-body flush">' +
        requestRowsHTML(items, isReview ? 'review' : 'mine') +
      '</div></section>'
    );
    document.querySelectorAll('.req-check').forEach(function (input) {
      input.addEventListener('change', function () {
        const count = document.querySelectorAll('.req-check:checked').length;
        const label = document.getElementById('req-selected-count');
        if (label) label.textContent = String(count);
      });
    });
  }

  function selectedRequestIds() {
    return Array.from(document.querySelectorAll('.req-check:checked')).map(function (input) { return input.value; });
  }

  function requestById(id) {
    const data = state.requestsData || {};
    return (data.review || []).concat(data.mine || []).find(function (item) { return item.id === id; }) || null;
  }

  function requestSummaryHTML(item) {
    if (!item) return '';
    return '<div class="request-summary">' +
      '<div><span class="muted">申请人</span> ' + requesterLabel(item) + '</div>' +
      '<div><span class="muted">仓库/路径</span> <code class="mono">' + esc(item.repo) + esc(item.path || '/') + '</code></div>' +
      '<div><span class="muted">申请权限</span> ' + accessBadge(item.access) +
        ' <span class="muted">当前</span> ' + accessBadge(item.current_access || 'none') + '</div>' +
      '<div><span class="muted">期限</span> 到期 ' + esc(requestExpiryText(item)) +
        ' <span class="muted">（已等待 ' + fmtWait(item.age_seconds) + '）</span></div>' +
      '<div><span class="muted">理由</span> ' + esc(item.reason || '—') + '</div>' +
    '</div>';
  }

  function toLocalInput(isoText) {
    if (!isoText) return '';
    const moment = new Date(isoText);
    if (isNaN(moment.getTime())) return '';
    const pad = function (value) { return String(value).padStart(2, '0'); };
    return moment.getFullYear() + '-' + pad(moment.getMonth() + 1) + '-' + pad(moment.getDate()) +
      'T' + pad(moment.getHours()) + ':' + pad(moment.getMinutes());
  }

  function isoFromLocalInput(value) {
    if (!value) return '';
    const moment = new Date(value);
    return isNaN(moment.getTime()) ? '' : moment.toISOString();
  }

  function openBatchApproveModal() {
    const ids = selectedRequestIds();
    if (!ids.length) { toast('请先勾选要批准的申请', 'error'); return; }
    const selected = ids.map(requestById).filter(Boolean);
    const preview = selected.length
      ? '<div class="table-wrap" style="max-height:220px;overflow:auto"><table class="data compact"><thead><tr>' +
          '<th scope="col">申请人</th><th scope="col">仓库/路径</th><th scope="col">权限</th><th scope="col">到期</th></tr></thead><tbody>' +
          selected.map(function (item) {
            return '<tr><td>' + requesterLabel(item) + '</td><td class="mono">' + esc(item.repo) + esc(item.path || '/') +
              '</td><td>' + accessBadge(item.access) + '</td><td class="small">' + esc(requestExpiryText(item)) + '</td></tr>';
          }).join('') + '</tbody></table></div>'
      : '';
    openFormModal({
      title: '批量批准 ' + ids.length + ' 条申请',
      keepOpen: true,
      subtitle: '确认明细后统一批准；失败条目会逐条说明原因',
      submitText: '批准所选',
      wide: true,
      body: preview +
        '<div class="field"><label class="field-label" for="batch-note">备注（可选）</label>' +
          '<input id="batch-note" class="input" maxlength="200" placeholder="批量批准原因"></div>' +
        '<div class="field"><label class="field-label" for="batch-expire">统一到期时间（可选）</label>' +
          '<input id="batch-expire" class="input" type="datetime-local"></div>' +
        '<div id="batch-result" class="batch-result" hidden></div>',
      async onSubmit({ form }) {
        const payload = { ids: ids, note: String(form.querySelector('#batch-note').value || '').trim() };
        const expire = isoFromLocalInput(form.querySelector('#batch-expire').value);
        if (expire) payload.expires_at = expire;
        const result = await api('/requests/batch/approve', { method: 'POST', body: payload });
        const box = form.querySelector('#batch-result');
        if (box) {
          const byId = {};
          selected.forEach(function (item) { byId[item.id] = item; });
          box.hidden = false;
          box.innerHTML = '<p class="' + (result.failed ? 'text-danger' : 'grant-ok') + '">成功 ' + result.approved +
            ' 条，失败 ' + result.failed + ' 条</p>' + result.results.map(function (row) {
              const item = byId[row.id] || {};
              const label = item.repo ? esc(item.repo) + esc(item.path || '/') : esc(row.id);
              return '<div class="' + (row.ok ? 'batch-ok' : 'batch-fail') + '">' + (row.ok ? '✓ ' : '✗ ') +
                label + (row.ok ? '' : ' — ' + esc(row.error || '失败')) + '</div>';
            }).join('');
        }
        toast('已批准 ' + result.approved + ' 条' + (result.failed ? '，失败 ' + result.failed + ' 条' : ''),
          result.failed ? 'warn' : 'ok', 6000);
      },
    });
  }

  function openBatchRejectModal() {
    const ids = selectedRequestIds();
    if (!ids.length) { toast('请先勾选要拒绝的申请', 'error'); return; }
    openFormModal({
      title: '批量拒绝 ' + ids.length + ' 条申请',
      keepOpen: true,
      subtitle: '申请人会收到站内通知',
      submitText: '拒绝所选',
      submitDanger: true,
      body: '<div class="field"><label class="field-label" for="batch-note">原因</label>' +
        '<input id="batch-note" class="input" maxlength="200" placeholder="说明拒绝原因"></div>' +
        '<div id="batch-result" class="batch-result" hidden></div>',
      async onSubmit({ form }) {
        const result = await api('/requests/batch/reject', {
          method: 'POST',
          body: { ids: ids, note: String(form.querySelector('#batch-note').value || '').trim() },
        });
        const box = form.querySelector('#batch-result');
        if (box) {
          box.hidden = false;
          box.innerHTML = '<p class="grant-ok">已拒绝 ' + result.rejected + ' 条</p>' +
            (result.results || []).filter(function (row) { return !row.ok; }).map(function (row) {
              return '<div class="batch-fail">✗ ' + esc(row.id) + ' — ' + esc(row.error || '失败') + '</div>';
            }).join('');
        }
        toast('已拒绝 ' + result.rejected + ' 条', 'ok');
      },
    });
  }

﻿  async function openRequestModal(prefill) {
    const preset = prefill || {};
    let repos = [];
    try {
      const data = await api('/repos?size=200&sort=name&order=asc');
      repos = (data.items || []).map(function (item) { return item.name; });
    } catch (err) { repos = []; }
    const options = repos.map(function (name) { return '<option value="' + esc(name) + '"></option>'; }).join('');
    openFormModal({
      title: '发起权限申请',
      subtitle: '批准后写入仓库 authz；到期自动回收',
      submitText: '提交申请',
      body:
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="req-repo">仓库 <span class="req">*</span></label>' +
            '<input id="req-repo" class="input mono" list="req-repos" value="' + esc(preset.repo || '') + '" placeholder="仓库名" autocomplete="off">' +
            '<datalist id="req-repos">' + options + '</datalist></div>' +
          '<div class="field"><label class="field-label" for="req-path">路径</label>' +
            '<input id="req-path" class="input mono" value="' + esc(preset.path || '/') + '"></div>' +
          '<div class="field"><label class="field-label" for="req-access">权限</label>' +
            '<select id="req-access" class="input"><option value="r"' + (preset.access === 'r' ? ' selected' : '') + '>只读 r</option>' +
            '<option value="rw"' + (preset.access === 'rw' ? ' selected' : '') + '>读写 rw</option></select></div>' +
          '<div class="field"><label class="field-label" for="req-days">期限（天）</label>' +
            '<input id="req-days" class="input" type="number" min="1" max="3650" value="' + esc(String(preset.days || 30)) + '"></div>' +
        '</div>' +
        '<div class="field"><label class="field-label" for="req-reason">理由</label>' +
          '<input id="req-reason" class="input" maxlength="200" placeholder="例如：临时参与项目联调，需要两周读权限"></div>',
      async onSubmit({ form }) {
        const body = {
          repo: String(form.querySelector('#req-repo').value || '').trim(),
          path: String(form.querySelector('#req-path').value || '/').trim() || '/',
          access: form.querySelector('#req-access').value,
          days: Number(form.querySelector('#req-days').value || 30),
          reason: String(form.querySelector('#req-reason').value || '').trim(),
        };
        if (!body.repo) throw new Error('请填写仓库名');
        const result = await api('/requests', { method: 'POST', body: body });
        toast('申请已提交，等待审批', 'ok');
        if (result.errors && result.errors.length) toast(result.errors[0].error, 'warn', 5000);
        const route = parseRoute();
        await viewRequests(route, routeToken);
        if (result.created && result.created.length === 0 && result.errors && result.errors.length) {
          throw new Error(result.errors[0].error);
        }
      },
    });
  }

  async function openApproveModal(id) {
    const item = requestById(id);
    let exists = true;
    if (item) {
      exists = await api('/repos/' + encodeURIComponent(item.repo) + '/paths/exists?path=' +
        encodeURIComponent(item.path || '/')).then(function (data) { return data.exists !== false; })
        .catch(function () { return true; });
    }
    openFormModal({
      title: '批准权限申请',
      subtitle: '批准后立即写入 authz；可在批准前核对摘要',
      submitText: '批准',
      wide: true,
      body: requestSummaryHTML(item) +
        (exists ? '' :
          '<div class="callout callout-warn" style="margin:10px 0">' + ico('alert') +
          '<div>路径 <code class="mono">' + esc((item && item.path) || '/') + '</code> 在仓库中不存在，' +
          '批准后该规则不会生效。勾选下方选项可仍然批准。</div></div>' +
          '<label class="check"><input type="checkbox" id="allow-missing-path"> 路径不存在也批准</label>') +
        '<div class="field"><label class="field-label" for="req-note">备注（可选）</label>' +
          '<input id="req-note" class="input" maxlength="200" placeholder="批准原因"></div>' +
        '<div class="field"><label class="field-label" for="req-expire">到期时间（本地时间）</label>' +
          '<input id="req-expire" class="input" type="datetime-local" value="' + esc(item ? toLocalInput(item.expires_at) : '') + '"></div>',
      async onSubmit({ form }) {
        const payload = { note: String(form.querySelector('#req-note').value || '').trim() };
        const expire = isoFromLocalInput(form.querySelector('#req-expire').value);
        if (expire) payload.expires_at = expire;
        const allow = form.querySelector('#allow-missing-path');
        if (allow && allow.checked) payload.allow_missing_path = true;
        await api('/requests/' + enc(id) + '/approve', { method: 'POST', body: payload });
        toast('已批准并写入权限', 'ok');
        const route = parseRoute();
        await viewRequests(route, routeToken);
      },
    });
  }

  function openRejectModal(id) {
    const item = requestById(id);
    openFormModal({
      title: '拒绝权限申请',
      subtitle: '申请人会收到站内通知',
      submitText: '拒绝',
      submitDanger: true,
      body: requestSummaryHTML(item) +
        '<div class="field"><label class="field-label" for="req-note">原因</label>' +
        '<input id="req-note" class="input" maxlength="200" placeholder="说明拒绝原因"></div>',
      async onSubmit({ form }) {
        await api('/requests/' + enc(id) + '/reject', {
          method: 'POST', body: { note: String(form.querySelector('#req-note').value || '').trim() },
        });
        toast('已拒绝', 'ok');
        const route = parseRoute();
        await viewRequests(route, routeToken);
      },
    });
  }

  async function openTransferModal(id) {
    let targets = [];
    try {
      const data = await api('/requests/' + enc(id) + '/transfer-targets');
      targets = data.items || [];
    } catch (err) {
      toast(failMessage(err), 'error');
      return;
    }
    if (!targets.length) { toast('没有可转交的审批人（需同组管理员或超管）', 'error'); return; }
    const options = targets.map(function (item) {
      return '<option value="' + esc(item.username) + '">' +
        esc(item.display_name || item.username) + (item.role === 'superadmin' ? '（超级管理员）' : '（组管理员）') +
        '</option>';
    }).join('');
    openFormModal({
      title: '转交审批',
      subtitle: '接收人可代表你处理该申请，原审批人将变为只读',
      submitText: '转交',
      body: '<div class="field"><label class="field-label" for="transfer-to">接收人</label>' +
        '<select id="transfer-to" class="input">' + options + '</select></div>',
      async onSubmit({ form }) {
        const to = form.querySelector('#transfer-to').value;
        await api('/requests/' + enc(id) + '/transfer', { method: 'POST', body: { to: to } });
        toast('已转交给 ' + to, 'ok');
        const route = parseRoute();
        await viewRequests(route, routeToken);
      },
    });
  }

  async function openNoticeDrawer() {
    openDrawer({ title: '通知', subtitle: '仅显示未读；全部记录在「通知中心」', icon: 'audit', body: drawerLoading('正在加载通知…') });
    try {
      const data = await api('/me/notices?state=unread&size=50');
      const body = drawerBody();
      if (!body) return;
      const items = data.items || [];
      body.innerHTML = (items.length
        ? items.map(function (item) {
            return '<a class="notice-row is-unread" href="' + esc(item.link || '#/notices') + '">' +
              '<div class="notice-title">' + esc(item.title || '') + '</div>' +
              '<div class="muted small">' + esc(item.body || '') + ' · ' + esc(fmtDateTime(item.ts)) + '</div>' +
            '</a>';
          }).join('')
        : emptyState({ icon: 'info', title: '没有未读通知', desc: '有新提醒时会出现在这里。' })) +
        '<div class="stack" style="margin-top:12px">' +
          '<button type="button" class="btn btn-subtle btn-sm" data-act="notice-view-all">查看全部通知</button>' +
          (items.length ? '<button type="button" class="btn btn-subtle btn-sm" data-act="notice-read-all">全部标为已读</button>' : '') +
        '</div>';
    } catch (err) {
      const body = drawerBody();
      if (body) body.innerHTML = inlineError(err);
    }
  }

  async function openNoticePrefs() {
    let data;
    try {
      data = await api('/me/notifications/prefs');
    } catch (err) {
      toast(failMessage(err), 'error');
      return;
    }
    const prefs = data.prefs || {};
    const row = function (key, label, hint, locked) {
      return '<label class="check"><input type="checkbox" data-pref="' + key + '"' +
        (prefs[key] ? ' checked' : '') + (locked ? ' disabled' : '') + '> ' + esc(label) +
        (hint ? ' <span class="muted small">' + esc(hint) + '</span>' : '') + '</label>';
    };
    openFormModal({
      title: '通知偏好设置',
      subtitle: '选择需要接收的站内通知类型；安全类通知（登录失败/告警）不允许关闭',
      submitText: '保存偏好',
      body:
        row('security', '安全告警', '登录失败激增、系统告警（强制开启）', true) +
        row('access', '权限与交接', '授权/撤销、申请审批、账户交接') +
        row('account', '账户变更', '账户详情、属性、负责人的变更') +
        row('system', '系统通知', '任务、备份、报表等系统消息'),
      onSubmit: async function (ctx) {
        const payload = {};
        Array.prototype.forEach.call(
          ctx.form.querySelectorAll('[data-pref]'),
          function (box) {
            if (!box.disabled) payload[box.getAttribute('data-pref')] = !!box.checked;
          });
        await api('/me/notifications/prefs', { method: 'PUT', body: { prefs: payload } });
        toast('通知偏好已保存', 'success');
        closeModal(true);
      },
    });
  }

  async function viewNotices(route, token) {
    const stateFilter = String((route && route.query && route.query.get('state')) || 'all');
    setView(loadingView('正在加载通知…', { cards: false }));
    let data;
    try {
      data = await api('/me/notices?state=' + encodeURIComponent(stateFilter) + '&size=100');
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('通知中心') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const items = data.items || [];
    const tabs = [['all', '全部'], ['unread', '未读'], ['read', '已读']].map(function (pair) {
      return '<button type="button" class="btn btn-sm ' + (stateFilter === pair[0] ? 'btn-primary' : 'btn-subtle') +
        '" data-act="notice-filter" data-state="' + pair[0] + '">' + pair[1] + '</button>';
    }).join('');
    const rows = items.map(function (item) {
      const isRead = !!item.read_at;
      const link = item.link ? '<a class="btn btn-sm btn-subtle" href="' + esc(item.link) + '">查看</a>' : '';
      return '<tr' + (isRead ? ' class="row-muted"' : '') + '>' +
        '<td class="cell-check"><input type="checkbox" class="notice-check" data-id="' + esc(item.id) + '" aria-label="选择通知"></td>' +
        '<td>' + (isRead ? '<span class="badge badge-muted">已读</span>' : '<span class="badge badge-brand">未读</span>') + '</td>' +
        '<td><strong>' + esc(item.title || '') + '</strong><div class="muted small">' + esc(item.body || '') + '</div></td>' +
        '<td class="small">' + esc(fmtDateTime(item.ts)) + '</td>' +
        '<td class="cell-actions">' + link +
          (isRead ? '' : '<button type="button" class="btn btn-sm btn-subtle" data-act="notice-mark" data-id="' + esc(item.id) + '">标为已读</button>') +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="notice-delete" data-id="' + esc(item.id) + '">删除</button>' +
        '</td></tr>';
    }).join('');
    setView(
      pageHead('通知中心', '权限申请、审批、高危复核、系统告警等站内通知；已读通知可一键清空。',
        '<button type="button" class="btn btn-subtle btn-sm" data-act="notice-prefs">偏好设置</button>' +
        (data.total
          ? '<button type="button" class="btn btn-subtle btn-sm" data-act="notice-read-all">全部标为已读</button>' +
            '<button type="button" class="btn btn-subtle btn-sm" data-act="notice-clear-read">清空已读</button>'
          : '') +
        refreshButton()) +
      '<div class="btn-row" style="margin-bottom:12px">' + tabs +
        (data.total
          ? '<button type="button" class="btn btn-sm btn-subtle" data-act="notice-select-all">全选本页</button>' +
            '<button type="button" class="btn btn-sm btn-primary" data-act="notice-mark-selected">标记所选已读</button>' +
            (state.lastNoticeBatch && state.lastNoticeBatch.length
              ? '<button type="button" class="btn btn-sm btn-subtle" data-act="notice-undo-read">撤销上次标记</button>' : '')
          : '') +
        '<span class="muted small">共 ' + esc(data.total || 0) + ' 条 · 未读 ' + esc(data.unread || 0) + ' 条</span></div>' +
      '<section class="panel"><div class="panel-body flush">' + (items.length
        ? '<div class="table-wrap"><table class="data"><thead><tr><th class="cell-check"><input type="checkbox" id="notice-check-all" aria-label="全选通知"></th><th scope="col">状态</th><th scope="col">标题/内容</th><th scope="col">时间</th><th class="cell-actions">操作</th></tr></thead><tbody>' + rows + '</tbody></table></div>'
        : emptyState({ icon: 'audit', title: '没有通知', desc: '当前筛选条件下没有站内通知。' })) + '</div></section>'
    );
  }

  function updateNoticeBadge() {
    const count = Number(state.me && state.me.unread_notices || 0);
    const bell = document.getElementById('notice-bell');
    if (bell) {
      bell.hidden = !state.me;
      bell.classList.toggle('has-unread', count > 0);
      const label = bell.querySelector('.notice-count');
      if (label) { label.textContent = count > 99 ? '99+' : String(count); label.hidden = count === 0; }
    }
    const navBadge = document.getElementById('nav-notice-badge');
    if (navBadge) { navBadge.textContent = String(count); navBadge.hidden = count === 0; }
  }

  async function viewCommits(route, token) {
    setView(loadingView('正在加载提交记录…', { cards: false }));
    const adminView = isAdminPlus();
    const today = new Date();
    const pad = function (n) { return String(n).padStart(2, '0'); };
    const defaultDay = today.getFullYear() + '-' + pad(today.getMonth() + 1) + '-' + pad(today.getDate());
    const day = (route.query && route.query.get('date')) || defaultDay;
    const repoFilter = (route.query && route.query.get('repo')) || '';
    // Ordinary accounts only audit their own commits; the server enforces the
    // same rule, the UI simply does not offer an author filter.
    const authorFilter = adminView ? ((route.query && route.query.get('author')) || '') : '';
    const search = (route.query && route.query.get('q')) || '';
    const offset = Number((route.query && route.query.get('offset')) || 0) || 0;

    const params = new URLSearchParams({ date: day, size: '100', offset: String(offset) });
    if (repoFilter) params.set('repo', repoFilter);
    if (authorFilter) params.set('author', authorFilter);
    if (search) params.set('q', search);
    const data = await api('/commits?' + params.toString());
    if (token !== routeToken) return;

    const items = Array.isArray(data.items) ? data.items : [];
    const summary = data.summary || {};
    const authors = summary.authors || [];
    const repos = summary.repos || [];
    const dates = await api('/commits/dates').catch(function () { return { items: [] }; });
    const dayOptions = (dates.items || []).map(function (row) {
      return '<option value="' + esc(row.day) + '"' + (row.day === day ? ' selected' : '') + '>' +
        esc(row.day) + '（' + esc(row.commits) + '）</option>';
    }).join('');

    function goWith(changes) {
      const next = new URLSearchParams({ date: day, repo: repoFilter, author: authorFilter, q: search });
      Object.keys(changes).forEach(function (key) { next.set(key, changes[key]); });
      if (!changes.offset) next.delete('offset');
      go('#/commits?' + next.toString());
    }

    setView(
      pageHead('提交审计', (adminView
        ? '按日期查看所有仓库的提交，便于集中 review。数据来自后台索引，可点右上角刷新。'
        : '按日期查看你有权访问的仓库内的全部提交（只读权限即可参与代码评审）；个人统计见个人中心。') +
        helpTip(adminView
          ? '管理员按绑定组范围查看；可按仓库、作者、说明筛选。索引默认每分钟更新。'
          : '这里显示你至少只读权限的仓库内的全部提交，可按仓库/作者/说明筛选；日期列表和统计同样按可见范围。'),
        adminView
          ? '<button type="button" class="btn btn-subtle btn-sm" data-act="commits-refresh">刷新索引</button>'
          : '') +
      '<div class="metric-grid">' +
        metricCard('当日提交', String(summary.total || 0), 'commit', esc(day)) +
        metricCard('参与仓库', String(repos.length), 'repo', repos.slice(0, 3).map(function (r) { return r.repo; }).join('、') || '—') +
        metricCard('参与人数', String(authors.length), 'user', authors.slice(0, 3).map(function (a) { return a.author; }).join('、') || '—') +
        metricCard('变更文件', String(summary.files || 0), 'folder', '含新增/修改/删除') +
      '</div>' +
      '<section class="panel"><div class="panel-body">' +
        '<div class="commit-filters">' +
          '<label class="field-inline"><span>日期</span><input id="commit-date" class="input" type="date" value="' + esc(day) + '"></label>' +
          '<label class="field-inline"><span>最近有提交</span><select id="commit-dates" class="input">' +
            '<option value="">选择日期…</option>' + dayOptions + '</select></label>' +
          '<label class="field-inline"><span>仓库</span><select id="commit-repo" class="input">' +
            '<option value="">全部仓库</option>' +
            repos.map(function (r) { return '<option value="' + esc(r.repo) + '"' + (r.repo === repoFilter ? ' selected' : '') + '>' + esc(r.repo) + '</option>'; }).join('') +
          '</select></label>' +
          ('<label class="field-inline"><span>作者</span><select id="commit-author" class="input">' +
            '<option value="">全部作者</option>' +
            authors.map(function (a) { return '<option value="' + esc(a.author) + '"' + (a.author === authorFilter ? ' selected' : '') + '>' + esc(a.author) + '（' + a.commits + '）</option>'; }).join('') +
          '</select></label>') +
          '<label class="field-inline grow"><span>搜索</span><input id="commit-q" class="input" type="search" value="' + esc(search) + '" placeholder="提交说明或仓库名…"></label>' +
        '</div>' +
      '</div></section>' +
      '<section class="panel" style="margin-top:16px">' +
        panelHead('提交列表', '共 ' + (data.total || 0) + ' 条，点击行展开变更文件', '') +
        '<div class="panel-body">' +
          (items.length
            ? '<div class="table-wrap"><table class="data compact commit-table"><thead><tr>' +
                '<th scope="col">时间</th><th scope="col">仓库</th><th scope="col">版本</th><th scope="col">作者</th><th scope="col">说明</th><th scope="col">文件</th><th scope="col"></th></tr></thead><tbody>' +
                items.map(function (item, index) {
                  return '<tr class="commit-row" data-index="' + index + '" tabindex="0" aria-expanded="false">' +
                    '<td class="mono">' + esc(String(item.ts || '').slice(11, 19) || '—') + '</td>' +
                    '<td><a href="' + hashFor('repos/' + encodeURIComponent(item.repo)) + '">' + esc(item.repo) + '</a></td>' +
                    '<td class="mono">r' + esc(item.revision) + '</td>' +
                    '<td title="' + esc(item.author || '') + '">' + esc(item.author_name || item.author || '—') + '</td>' +
                    '<td class="commit-msg" title="' + esc(item.message || '') + '">' + esc((item.message || '').split('\n')[0]) + '</td>' +
                    '<td>' + esc(item.files || 0) + '</td>' +
                    '<td class="cell-right">'
                      + '<button type="button" class="btn btn-sm btn-ghost" ' +
                        'data-act="commit-review-copy" data-repo="' + esc(item.repo) + '" ' +
                        'data-rev="' + esc(item.revision) + '">复制评审链接</button> '
                      + '<button type="button" class="btn btn-sm btn-ghost" ' +
                        'data-act="commit-diff" data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) + '">查看差异</button></td>' +
                  '</tr>' +
                  '<tr class="commit-detail" data-for="' + index + '" hidden><td colspan="7">' + commitPathList(item.paths) + '</td></tr>';
                }).join('') +
              '</tbody></table></div>'
            : emptyState({
                icon: 'commit',
                title: '这一天没有提交记录',
                desc: adminView
                  ? '可换日期，或点右上角「刷新索引」；索引尚未覆盖的历史日期也可能为空。'
                  : '可以换一个日期看看；索引尚未覆盖的历史日期也可能为空。'
              })) +
          (window.setTimeout(function () {
            const autoRev = Number((parseRoute().query || new URLSearchParams()).get('rev') || 0);
            const autoRepo = (parseRoute().query || new URLSearchParams()).get('repo') || '';
            if (autoRev > 0 && autoRepo) openCommitDiffDrawer(autoRepo, autoRev);
          }, 300)) + '' +
          (data.total > 100
            ? '<div class="commit-pager">' +
                (offset > 0 ? '<button type="button" class="btn btn-subtle btn-sm" data-act="commit-prev">上一页</button>' : '') +
                '<span class="muted small">第 ' + (Math.floor(offset / 100) + 1) + ' / ' + Math.ceil(data.total / 100) + ' 页</span>' +
                (offset + 100 < data.total ? '<button type="button" class="btn btn-subtle btn-sm" data-act="commit-next">下一页</button>' : '') +
              '</div>'
            : '') +
        '</div></section>'
    );

    const dateInput = document.getElementById('commit-date');
    const quick = document.getElementById('commit-dates');
    const repoSelect = document.getElementById('commit-repo');
    const authorSelect = document.getElementById('commit-author');
    const queryInput = document.getElementById('commit-q');

    if (dateInput) dateInput.addEventListener('change', function () { goWith({ date: dateInput.value, offset: '' }); });
    if (quick) quick.addEventListener('change', function () { if (quick.value) goWith({ date: quick.value, offset: '' }); });
    if (repoSelect) repoSelect.addEventListener('change', function () { goWith({ repo: repoSelect.value, offset: '' }); });
    if (authorSelect) authorSelect.addEventListener('change', function () { goWith({ author: authorSelect.value, offset: '' }); });
    if (queryInput) {
      let timer = null;
      queryInput.addEventListener('input', function () {
        clearTimeout(timer);
        timer = setTimeout(function () { goWith({ q: queryInput.value.trim(), offset: '' }); }, 350);
      });
    }

    document.querySelectorAll('.commit-row').forEach(function (row) {
      row.addEventListener('click', function (event) {
        if (event.target.closest('a')) return;
        const detail = document.querySelector('.commit-detail[data-for="' + row.dataset.index + '"]');
        if (detail) {
          detail.hidden = !detail.hidden;
          row.setAttribute('aria-expanded', detail.hidden ? 'false' : 'true');
        }
      });
    });

    const refresh = document.querySelector('[data-act="commits-refresh"]');
    if (refresh) {
      refresh.addEventListener('click', async function () {
        refresh.disabled = true;
        refresh.textContent = '刷新中…';
        try {
          await api('/index/refresh', { method: 'POST' });
          toast('已触发索引刷新，几秒后自动重载', 'info');
          setTimeout(function () { goWith({}); }, 2500);
        } catch (err) {
          toast(failMessage(err), 'error');
        } finally {
          refresh.disabled = false;
          refresh.textContent = '刷新索引';
        }
      });
    }
    const prev = document.querySelector('[data-act="commit-prev"]');
    if (prev) prev.addEventListener('click', function () { goWith({ offset: String(Math.max(0, offset - 100)) }); });
    const next = document.querySelector('[data-act="commit-next"]');
    if (next) next.addEventListener('click', function () { goWith({ offset: String(offset + 100) }); });
  }

  async function onRoute() {
    if (!state.me) return;
    const token = ++routeToken;
    closeOverlays();
    const route = parseRoute();
    updateNav(route);
    // Route-level guard: a viewer could still paste an admin URL (e.g. #/grant)
    // and see a usable-looking form whose API call failed with 403 later.
    // 权限清单集中在 routeVisibleForRole()，侧栏/命令面板/最近访问共用同一份。
    if (!routeVisibleForRole(route.name)) {
      setView(noPermissionState('访问该页面'));
      return;
    }
    try {
      if (route.name === 'overview') await viewOverview(route, token);
      else if (route.name === 'repos' && route.repoName) { pushRecent(route.repoName); await viewRepoDetail(route, token); }
      else if (route.name === 'repos') await viewRepos(route, token);
      else if (route.name === 'recycle') await viewRecycle(token);
      else if (route.name === 'audit') await viewAudit(route, token);
      else if (route.name === 'search') await viewSearch(route, token);
      else if (route.name === 'system') await viewSystem(token);
      else if (route.name === 'admins') await viewAdmins(route, token);
      else if (route.name === 'users') await viewUsers(route, token);
      else if (route.name === 'me') await viewMe(route, token);
      else if (route.name === 'quality-report') await viewQualityReport(route, token);
      else if (route.name === 'doc-completeness') await viewDocCompleteness(route, token);
      else if (route.name === 'delivery-readiness') await viewDeliveryReadiness(route, token);
      else if (route.name === 'grant') await viewGrant(route, token);
      else if (route.name === 'starred') await viewStarred(route, token);
      else if (route.name === 'commits') await viewCommits(route, token);
      else if (route.name === 'groups') await viewGroups(route, token);
      else if (route.name === 'requests') await viewRequests(route, token);
      else if (route.name === 'handovers') await viewHandovers(route, token);
      else if (route.name === 'backups') await viewBackups(route, token);
      else if (route.name === 'assets') await viewAssetReport(route, token);
      else if (route.name === 'production-import') await viewProductionImport(route, token);
      else if (route.name === 'lifecycle') await viewLifecycle(route, token);
      else if (route.name === 'sla') await viewSla(route, token);
      else if (route.name === 'access-audit') await viewAccessAudit(route, token);
      else if (route.name === 'highrisk') await viewHighrisk(route, token);
      else if (route.name === 'access-review') await viewAccessReview(route, token);
      else if (route.name === 'notices') await viewNotices(route, token);
      else if (route.name === 'quality') await viewCommitQuality(route, token);
      else if (route.name === 'hygiene') await viewHygiene(route, token);
      else setView(notFoundBlock());
      if (token === routeToken) window.scrollTo(0, 0);
    } catch (err) {
      if (token !== routeToken) return;
      renderError(err);
    }
  }

  /* ======================================================================
   * 区块 12：概览（Dashboard）
   * ==================================================================== */
  function commitTrend(activity) {
    if (!activity || !Array.isArray(activity.series) || activity.series.length < 2) return null;
    const series = activity.series;
    const sum = (rows) => rows.reduce((total, item) => total + (Number(item.commits) || 0), 0);
    const last7 = sum(series.slice(-7));
    const prev7 = series.length >= 14 ? sum(series.slice(-14, -7)) : null;
    return { last7: last7, prev7: prev7, delta: prev7 === null ? null : last7 - prev7 };
  }

  function trendHtml(trend) {
    if (!trend || trend.delta === null) return '';
    if (trend.delta === 0) return '<span class="trend trend-flat">持平</span>';
    const up = trend.delta > 0;
    return '<span class="trend ' + (up ? 'trend-up' : 'trend-down') + '">' + (up ? '▲' : '▼') + ' ' +
      Math.abs(trend.delta) + '</span> 较上周';
  }

  function statCard(options) {
    const inner = '<div class="stat-top"><span class="stat-label">' + esc(options.label) + '</span>' +
      '<span class="stat-icon">' + ico(options.icon) + '</span></div>' +
      '<div class="stat-value">' + esc(options.value) + '</div>' +
      '<div class="stat-hint">' + (options.hintHtml || '') + '</div>';
    if (options.href) return '<a class="stat-card" href="' + options.href + '">' + inner + '</a>';
    return '<div class="stat-card">' + inner + '</div>';
  }

  function buildOverviewStats(totals, summary, activity30) {
    const repoCount = Number(totals.repos) || 0;
    const revisions = Number(totals.revisions) || 0;
    const users = totals.users === undefined || totals.users === null ? null : Number(totals.users);
    const admins = totals.admins === undefined || totals.admins === null ? null : Number(totals.admins);
    const recycled = totals.recycled === undefined || totals.recycled === null ? null : Number(totals.recycled);
    const sizeBytes = Number(totals.size_bytes) || 0;
    const sizeText = totals.size_text || humanSize(sizeBytes);
    const trend = commitTrend(summary && summary.activity);
    const activeRepos = activity30 && typeof activity30.active_repos === 'number'
      ? activity30.active_repos
      : (activity30 && Array.isArray(activity30.repos) ? activity30.repos.length : null);
    const avgSize = repoCount ? sizeBytes / repoCount : 0;
    const adminLink = isAdminPlus();
    const superView = isSuperadmin();
    let cards =
      statCard({
        label: '仓库总数', value: repoCount, icon: 'repo', href: '#/repos',
        hintHtml: esc(activeRepos === null ? '3 个月内提交过的仓库数' : '近 30 天活跃 ' + activeRepos + ' 个 · 累计 ' + revisions + ' 个版本'),
      }) +
      statCard({
        label: '占用空间', value: sizeText, icon: 'disk', href: '#/repos',
        hintHtml: esc(repoCount ? '平均 ' + humanSize(avgSize) + ' / 仓库' : '尚未新建仓库'),
      }) +
      statCard({
        label: '版本总数', value: revisions, icon: 'commit', href: '#/repos',
        hintHtml: (trend ? '近 7 天 ' + trend.last7 + ' 次提交 ' + trendHtml(trend) : '全部仓库累计提交次数'),
      });
    // Group admins have no global account/admin/recycle totals; rendering "—"
    // cards with links to superadmin-only pages is a dead end (and a scope
    // hint). Only superadmins get these three cards.
    if (superView) {
      cards += statCard({
        label: '账户数', value: users === null ? '—' : users, icon: 'users', href: adminLink ? '#/users' : '',
        hintHtml: esc(admins === null ? 'VisualSVN 账户' : '其中 ' + admins + ' 个管理台成员'),
      }) + statCard({
        label: '管理员数', value: admins === null ? '—' : admins, icon: 'shield', href: adminLink ? '#/admins' : '',
        hintHtml: '超级管理员与管理员',
      }) + statCard({
        label: '回收站', value: recycled === null ? '—' : recycled, icon: 'recycle', href: '#/recycle',
        hintHtml: esc(recycled ? recycled + ' 个仓库可恢复' : '暂无待恢复仓库'),
      });
    }
    return '<div class="stat-grid">' + cards + '</div>';
  }

  function activityChartSVG(series) {
    const points = Array.isArray(series) ? series : [];
    const width = 780;
    const height = 240;
    const padL = 38;
    const padR = 12;
    const padT = 16;
    const padB = 30;
    const innerW = width - padL - padR;
    const innerH = height - padT - padB;
    const values = points.map((point) => Number(point.commits) || 0);
    const maxValue = Math.max(1, ...values);
    const yMax = niceCeil(maxValue);
    const step = innerW / Math.max(1, points.length);
    const barWidth = Math.max(2, Math.min(26, step * 0.62));
    const ticks = yMax <= 5 ? yMax : (yMax % 4 === 0 ? 4 : 5);
    let grid = '';
    for (let index = 0; index <= ticks; index += 1) {
      const value = Math.round(yMax * index / ticks);
      const y = padT + innerH - innerH * index / ticks;
      grid += '<line class="chart-grid" x1="' + padL + '" y1="' + y.toFixed(1) + '" x2="' + (width - padR) + '" y2="' + y.toFixed(1) + '"></line>';
      grid += '<text class="chart-axis" x="' + (padL - 8) + '" y="' + (y + 3.5).toFixed(1) + '" text-anchor="end">' + value + '</text>';
    }
    let bars = '';
    points.forEach((point, index) => {
      const count = Number(point.commits) || 0;
      const barHeight = count ? innerH * count / yMax : 0;
      const x = padL + step * index + (step - barWidth) / 2;
      const y = padT + innerH - barHeight;
      bars += '<rect class="bar-hit" x="' + (padL + step * index).toFixed(2) + '" y="' + padT + '" width="' +
        step.toFixed(2) + '" height="' + innerH + '" data-bar="1" data-date="' + esc(point.date) + '" data-count="' + count + '"></rect>';
      if (count) {
        bars += '<rect class="bar" x="' + x.toFixed(2) + '" y="' + y.toFixed(2) + '" width="' + barWidth.toFixed(2) +
          '" height="' + Math.max(2, barHeight).toFixed(2) + '" rx="2.5" data-bar="1" data-date="' + esc(point.date) + '" data-count="' + count + '"></rect>';
      }
    });
    let labels = '';
    const labelIndexes = [];
    const labelCount = Math.min(6, points.length);
    for (let index = 0; index < labelCount; index += 1) {
      labelIndexes.push(Math.round(index * (points.length - 1) / Math.max(1, labelCount - 1)));
    }
    Array.from(new Set(labelIndexes)).forEach((index) => {
      if (!points[index]) return;
      labels += '<text class="chart-axis chart-x" x="' + (padL + step * index + step / 2).toFixed(1) + '" y="' +
        (height - 9) + '" text-anchor="middle">' + esc(String(points[index].date || '').slice(5)) + '</text>';
    });
    return '<svg class="activity-svg" viewBox="0 0 ' + width + ' ' + height + '" preserveAspectRatio="xMidYMid meet" ' +
      'role="img" aria-label="每日提交数柱状图">' + grid + bars + labels + '</svg>';
  }

  function periodTabs(days) {
    return '<div class="period-tabs" role="group" aria-label="活跃度时间范围">' + [14, 30, 90].map((value) =>
      '<button type="button" class="period-tab' + (value === days ? ' is-active' : '') + '" data-act="activity-days" ' +
        'data-days="' + value + '" aria-pressed="' + (value === days ? 'true' : 'false') + '">' + value + ' 天</button>'
    ).join('') + '</div>';
  }

  function activityPanelHTML(activity, days) {
    const total = activity ? Number(activity.total) || 0 : 0;
    return '<section class="panel chart-panel">' +
      panelHead('提交活跃度', '<span id="activity-sub">近 ' + days + ' 天共 ' + total + ' 次提交</span>'
        + ' <span class="muted small" title="统计范围为你可见仓库内的全部作者提交">· 团队口径（可读仓库全部作者）</span>',
        periodTabs(days)) +
      '<div class="panel-body chart-body">' +
        '<div class="chart-wrap" id="chart-wrap">' +
          '<div id="chart-svg">' + activityChartSVG(activity ? activity.series : []) + '</div>' +
          '<div class="chart-tip" id="chart-tip" hidden></div>' +
        '</div>' +
        '<div class="chart-foot"><span>每日提交次数</span><span class="chart-legend"><span class="legend-dot"></span>提交</span></div>' +
      '</div>' +
    '</section>';
  }

  function authorRankingHTML(authors) {
    const rows = Array.isArray(authors) ? authors : [];
    if (!rows.length) {
      return emptyState({ icon: 'users', title: '该时段暂无提交', desc: '切换更长的时间范围，或等待仓库产生新的提交。' });
    }
    const max = Number(rows[0].commits) || 1;
    return '<div class="author-rank">' + rows.slice(0, 8).map((item, index) =>
      '<div class="author-row">' +
        '<span class="author-rank-no">' + (index + 1) + '</span>' +
        '<span class="author-name" title="' + esc(item.author) + '">' + esc(item.author || '未知') + '</span>' +
        '<span class="rank-track"><span class="rank-fill" style="width:' + Math.max(4, percent(item.commits, max)).toFixed(1) + '%"></span></span>' +
        '<span class="author-count">' + esc(item.commits) + '</span>' +
      '</div>'
    ).join('') + '</div>';
  }

  function authorsPanelHTML(activity, days) {
    return '<section class="panel">' +
      panelHead('作者排行', '<span id="authors-sub">可见仓库 · 近 ' + days + ' 天</span>',
        '<button type="button" class="btn btn-sm btn-subtle" data-act="authors-all" data-days="' +
          esc(days) + '">查看全部</button>') +
      '<div class="panel-body"><div id="author-rank">' + authorRankingHTML(activity && activity.authors) + '</div></div>' +
    '</section>';
  }

  async function openAllAuthorsModal(days) {
    let data;
    try {
      data = await api('/activity/authors?days=' + encodeURIComponent(days || 30) + '&limit=500');
    } catch (err) {
      toast(failMessage(err), 'error');
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    const max = Number(items[0] && items[0].commits) || 1;
    const rows = items.map(function (item, index) {
      return '<tr><td class="num">' + (index + 1) + '</td>' +
        '<td><strong>' + esc(item.author || '未知') + '</strong></td>' +
        '<td class="num">' + esc(item.commits) + '</td>' +
        '<td><span class="rank-track" style="display:inline-block;width:120px">' +
          '<span class="rank-fill" style="width:' +
          Math.max(4, Math.round(Number(item.commits || 0) / max * 100)) + '%"></span></span></td>' +
        (isAdminPlus()
          ? '<td class="cell-actions"><a class="btn btn-sm btn-subtle" href="' +
              hashFor('commits', { author: item.author }) + '">提交审计</a></td>'
          : '') +
        '</tr>';
    }).join('');
    openFormModal({
      title: '作者排行 · 全部',
      subtitle: '近 ' + esc(data.days || days) + ' 天，共 ' + esc(data.total || items.length) + ' 位作者',
      submitText: '关闭',
      wide: true,
      body: items.length
        ? '<div class="table-wrap" style="max-height:min(70vh,520px);overflow:auto">' +
          '<table class="data compact"><thead><tr><th class="num">名次</th><th scope="col">作者</th>' +
          '<th class="num">提交数</th><th scope="col">占比</th>' + (isAdminPlus() ? '<th scope="col">操作</th>' : '') +
          '</tr></thead><tbody>' + rows + '</tbody></table></div>'
        : emptyState({ icon: 'users', title: '该时段暂无提交', desc: '切换更长的时间范围后再试。' }),
      async onSubmit() { closeModal(true); },
    });
  }

  function sizeTopHTML(reposData, totalSize) {
    const items = reposData && Array.isArray(reposData.items) ? reposData.items : [];
    if (!items.length) {
      return emptyState({ icon: 'disk', title: '暂无仓库', desc: '新建仓库后可以在这里查看体积占比。' });
    }
    return '<div class="table-wrap"><table class="data compact"><thead><tr>' +
      '<th scope="col">仓库</th><th class="num">大小</th><th class="share-col">占比</th>' +
      '</tr></thead><tbody>' + items.slice(0, 6).map((repo) => {
        const share = percent(repo.size_bytes, totalSize);
        return '<tr><td class="cell-name"><a class="repo-name-link" href="#/repos/' + encodeURIComponent(repo.name) + '">' +
            ico('repo') + ' ' + esc(repo.name) + '</a></td>' +
          '<td class="num nowrap">' + esc(repo.size_text || humanSize(repo.size_bytes)) + '</td>' +
          '<td><div class="share"><span class="share-track"><span class="share-fill" style="width:' + share.toFixed(1) + '%"></span></span>' +
            '<span class="share-text">' + percentText(repo.size_bytes, totalSize) + '%</span></div></td></tr>';
      }).join('') + '</tbody></table></div>';
  }

  function sizeTopPanelHTML(reposData, totalSize) {
    return '<section class="panel">' +
      panelHead('仓库体积 Top', '按磁盘占用排序', '<a class="panel-link" href="#/repos">全部仓库 ' + ico('chevron-right') + '</a>') +
      '<div class="panel-body flush">' + sizeTopHTML(reposData, totalSize) + '</div>' +
    '</section>';
  }

  function recentCommitsHTML(recent) {
    const items = Array.isArray(recent) ? recent : [];
    if (!items.length) {
      return emptyState({ icon: 'commit', title: '暂无提交记录', desc: '仓库产生提交后会显示在这里。' });
    }
    return '<div class="recent-list">' + items.map((item) =>
      '<a class="recent-row" href="#/repos/' + encodeURIComponent(item.name) + '">' +
        '<span class="rev-chip">r' + esc(item.revision || 0) + '</span>' +
        '<span class="recent-main"><span class="recent-repo">' + esc(item.name) + '</span>' +
          '<span class="recent-meta">' + esc(item.author || '未知作者') + ' · ' + esc(fmtDateTime(item.date)) + '</span></span>' +
        ico('chevron-right') +
      '</a>'
    ).join('') + '</div>';
  }

  function recentPanelHTML(summary) {
    return '<section class="panel">' +
      panelHead('最近提交', '来自各仓库的最后一次提交', '<a class="panel-link" href="#/repos">全部仓库 ' + ico('chevron-right') + '</a>') +
      '<div class="panel-body flush">' + recentCommitsHTML(summary && summary.recent) + '</div>' +
    '</section>';
  }

  function diskBarHTML(disk) {
    const value = Math.min(100, Math.max(0, Number(disk && disk.percent) || 0));
    const tone = value >= 85 ? ' is-high' : value >= 70 ? ' is-warn' : '';
    return '<div class="disk-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="' + value + '" aria-label="磁盘占用百分比">' +
      '<span class="disk-fill' + tone + '" style="width:' + value + '%"></span></div>';
  }

  function healthPanelHTML(system) {
    if (!isAdminPlus()) return '';
    if (!system) {
      return '<section class="panel">' + panelHead('系统健康', '', '<a class="panel-link" href="#/system">详情 ' + ico('chevron-right') + '</a>') +
        '<div class="panel-body">' + inlineError(new Error('系统状态加载失败')) + '</div></section>';
    }
    const apache = system.apache || {};
    const disk = system.disk || {};
    const info = system.console || {};
    const running = Boolean(apache.running);
    return '<section class="panel">' +
      panelHead('系统健康', '', '<a class="panel-link" href="#/system">详情 ' + ico('chevron-right') + '</a>') +
      '<div class="panel-body"><div class="health-list">' +
        '<div class="health-item">' +
          '<span class="dot ' + (running ? 'dot-ok' : 'dot-bad') + '" aria-hidden="true"></span>' +
          '<div class="health-main"><span class="health-label">Apache · ' + esc(apache.name || 'VisualSVNServer') + '</span>' +
            '<span class="health-sub">' + esc(serviceStateLabel(apache.state)) + '</span></div>' +
          '<span class="badge ' + (running ? 'badge-ok' : 'badge-danger') + '">' + (running ? '运行中' : '已停止') + '</span>' +
        '</div>' +
        '<div class="health-item health-disk">' +
          '<div class="health-main"><span class="health-label">磁盘占用</span>' +
            '<span class="health-sub">' + esc(disk.used_text || '—') + ' / ' + esc(disk.total_text || '—') + ' · 可用 ' + esc(disk.free_text || '—') + '</span></div>' +
          '<span class="health-percent">' + (disk.percent === undefined ? '—' : esc(disk.percent) + '%') + '</span>' +
        '</div>' +
        diskBarHTML(disk) +
        '<div class="health-item">' +
          '<span class="dot dot-ok" aria-hidden="true"></span>' +
          '<div class="health-main"><span class="health-label">管理控制台 ' + esc(info.version || '—') + '</span>' +
            '<span class="health-sub">Python ' + esc(info.python || '—') + ' · 已运行 ' + esc(fmtDuration(info.uptime_seconds)) + '</span></div>' +
        '</div>' +
      '</div></div>' +
    '</section>';
  }

  function bindChartTooltip(container) {
    if (!container) return;
    const tip = container.querySelector('.chart-tip');
    if (!tip) return;
    container.addEventListener('mousemove', (event) => {
      const target = event.target && event.target.closest ? event.target.closest('[data-bar]') : null;
      if (!target) {
        tip.hidden = true;
        return;
      }
      const count = Number(target.getAttribute('data-count')) || 0;
      tip.innerHTML = '<strong>' + esc(target.getAttribute('data-date') || '') + '</strong>' +
        '<span>' + count + ' 次提交</span>';
      tip.hidden = false;
      const rect = container.getBoundingClientRect();
      const x = event.clientX - rect.left;
      const y = event.clientY - rect.top;
      tip.style.left = Math.max(6, Math.min(rect.width - 150, x - 72)) + 'px';
      tip.style.top = Math.max(6, y - 54) + 'px';
    });
    container.addEventListener('mouseleave', () => { tip.hidden = true; });
  }

  function applyActivityData(activity, days) {
    state.overview.activity = activity;
    const chart = document.getElementById('chart-svg');
    if (chart) chart.innerHTML = activityChartSVG(activity ? activity.series : []);
    const sub = document.getElementById('activity-sub');
    if (sub) sub.textContent = '近 ' + days + ' 天共 ' + (Number(activity && activity.total) || 0) + ' 次提交';
    const rank = document.getElementById('author-rank');
    if (rank) rank.innerHTML = authorRankingHTML(activity && activity.authors);
    const authorsSub = document.getElementById('authors-sub');
    if (authorsSub) authorsSub.textContent = '近 ' + days + ' 天';
    const tip = document.getElementById('chart-tip');
    if (tip) tip.hidden = true;
  }

  async function switchActivityDays(days) {
    if ([14, 30, 90].indexOf(days) === -1) return;
    if (state.overview.activityDays === days) return;
    const token = routeToken;
    state.overview.activityDays = days;
    $$('.period-tab').forEach((button) => {
      const active = Number(button.dataset.days) === days;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    const chart = document.getElementById('chart-svg');
    if (chart) chart.innerHTML = '<div class="chart-loading"><span class="spinner"></span><span>正在加载活跃度…</span></div>';
    try {
      const data = await api('/activity?days=' + days);
      if (token !== routeToken || state.overview.activityDays !== days) return;
      applyActivityData(data, days);
      replaceHash(hashFor('overview', { days: days === 30 ? '' : days }));
    } catch (err) {
      if (token !== routeToken) return;
      if (chart) chart.innerHTML = '<div class="chart-loading chart-loading-error">' + ico('alert') + '<span>' + esc(failMessage(err)) + '</span></div>';
      toast(failMessage(err), 'error');
    }
  }

  function renderOverview(stats, summary, system, activity30, reposData) {
    // Ordinary accounts see only their own working view: repository totals,
    // disk usage, account/admin counts and the recycle bin are administration
    // data and used to show up as a row of "—" cards for them.
    const adminView = isAdminPlus();
    const totals = (stats && stats.totals) || (summary ? {
      repos: summary.repos,
      size_text: summary.size_text,
      revisions: summary.revisions,
      users: summary.users,
      admins: null,
      recycled: null,
    } : {});
    const activity = activity30 || (summary && summary.activity) || null;
    const days = activity && activity.days ? activity.days : 30;
    state.overview.activityDays = days;
    state.overview.activity = activity;
    const totalSize = Number(totals.size_bytes) || 0;
    const head = pageHead(
      '概览',
      (adminView
        ? '仓库、提交活跃度与系统状态的统一视图。使用右上角搜索或 Ctrl+K 命令面板快速跳转。'
        : '你有权访问的仓库的团队提交活跃度、作者排行与最近提交（个人统计见个人中心）。') +
        helpTip('数据来自后台索引，默认每分钟刷新。普通账户可看到自己可见仓库范围内的团队提交总量、作者排行与最近提交；个人数据在「个人中心」。'),
      refreshButton() + (can('create') ? newRepoButton() : '')
    );
    const warnings = adminView && system && Array.isArray(system.warnings) ? system.warnings : [];
    // 同一事件（如容量告警 event_id 4103）每 30 分钟重复上报，概览只展示一份；
    // 未读数也按去重后的条目算，避免「20 条告警/未读 50」与通知中心不一致的观感。
    const dedupeAlerts = function (items) {
      const byKey = {};
      const list = [];
      (items || []).forEach(function (item) {
        const key = String((item && (item.event_id || item.id ||
          item.message || item.title)) || '');
        if (!key) { list.push(item); return; }
        const index = list.indexOf(byKey[key]);
        const prevTs = index >= 0 ? Date.parse(byKey[key].ts || byKey[key].at || '') || 0 : 0;
        const curTs = Date.parse(item.ts || item.at || '') || 0;
        if (index >= 0 && curTs < prevTs) return;
        if (index >= 0) list[index] = item; else list.push(item);
        byKey[key] = item;
      });
      return list;
    };
    const alerts = dedupeAlerts(adminView && system && Array.isArray(system.alerts) ? system.alerts : []);
    const dangerAlerts = alerts.filter(function (item) {
      const level = String((item && item.level) || '').toLowerCase();
      return level === 'danger' || level === 'error' || level === 'critical' || level === 'bad';
    });
    const alertsUnread = alerts.filter(function (item) { return !item.read; }).length;
    const latestAlertAt = alerts.length
      ? String(alerts[alerts.length - 1].at || '')
      : '';
    const warningBanner = warnings.length
      ? '<div class="callout callout-warn" style="margin-bottom:14px">' + ico('alert') +
          '<div><strong>需要关注（' + warnings.length + '）</strong><ul class="warn-list">' +
          warnings.map(function (item) {
            return '<li class="warn-' + esc(item.level || 'warn') + '">' + esc(item.message || '') + '</li>';
          }).join('') +
          '</ul></div></div>'
      : '';
    const alertsBanner = dangerAlerts.length
      ? '<div class="callout callout-danger" style="margin-bottom:14px">' + ico('alert') +
          '<div><strong>有 ' + dangerAlerts.length + ' 条安全告警' +
            (alertsUnread ? '（未读 ' + alertsUnread + '）' : '') + '</strong>' +
          (latestAlertAt ? '<p class="muted small">最近一次：' + esc(fmtDateTime(latestAlertAt)) + '</p>' : '') +
          '<ul class="warn-list">' +
          dangerAlerts.slice(0, 3).map(function (item) {
            return '<li>' + esc(item.message || item.title || '安全告警') + '</li>';
          }).join('') +
          '</ul><p><a class="btn btn-sm btn-subtle" href="' +
          hashFor('system', { focus: 'alerts' }) + '">去系统健康查看并处理</a></p></div></div>'
      : '';
    setView(
      head +
      warningBanner +
      alertsBanner +
      (adminView ? buildOverviewStats(totals, summary, activity) : '') +
      '<div class="dash-grid">' +
        activityPanelHTML(activity, days) +
        healthPanelHTML(system) +
        authorsPanelHTML(activity, days) +
        (adminView ? sizeTopPanelHTML(reposData, totalSize) : '') +
        recentPanelHTML(summary) +
      '</div>'
    );
    bindChartTooltip(document.getElementById('chart-wrap'));
  }

  async function viewOverview(route, token, silent) {
    overviewIndexRetry = silent ? overviewIndexRetry : 0;
    const requestedDays = Number(route.query.get('days'));
    const days = [14, 30, 90].indexOf(requestedDays) !== -1 ? requestedDays : 30;
    if (!silent) setView(loadingView('正在加载概览数据…'));
    const adminView = isAdminPlus();
    const skip = Promise.resolve({ ok: false, skipped: true });
    const results = await Promise.all([
      adminView ? settle(api('/stats')) : skip,
      settle(api('/summary')),
      adminView ? settle(api('/system')) : skip,
      settle(api('/activity?days=' + days)),
      adminView ? settle(api('/repos?page=1&size=100&sort=size&order=desc')) : skip,
    ]);
    if (token !== routeToken) return;
    const stats = results[0].ok ? results[0].data : null;
    const summary = results[1].ok ? results[1].data : null;
    if (!stats && !summary) throw results[0].error || results[1].error || new Error('概览数据加载失败');
    renderOverview(
      stats,
      summary,
      results[2].ok ? results[2].data : null,
      results[3].ok ? results[3].data : null,
      results[4].ok ? results[4].data : null
    );
    loadHomeQualityCard();
    loadHomeInspectCard();
    loadDeliveryHomeCard();
    // Same cold-start problem as the repository list: empty stats before the
    // first index pass look like "0 个仓库". Refresh quietly until data lands.
    const reposTotal = Number((stats && stats.totals && stats.totals.repos) || 0);
    const indexing = !!(stats && stats.index && !stats.index.last_scan_at);
    if (adminView && stats && !reposTotal && indexing) {
      if (overviewIndexRetry < 12) {
        overviewIndexRetry += 1;
        window.setTimeout(function () {
          if (token !== routeToken) return;
          const current = parseRoute();
          if (current.name === 'overview') viewOverview(current, token, true);
        }, 2500);
      }
    } else if (!silent) {
      overviewIndexRetry = 0;
    }
  }

  /* ======================================================================
   * 区块 13：仓库列表（服务端分页 / 排序 / 搜索 + 行内描述编辑）
   * ==================================================================== */
  function enc(value) {
    return encodeURIComponent(String(value === null || value === undefined ? '' : value));
  }

  function reposQueryState(route) {
    const query = route.query;
    const size = clampInt(query.get('size'), 1, 200, 20);
    const sort = String(query.get('sort') || 'name');
    return {
      page: clampInt(query.get('page'), 1, 100000, 1),
      size: PAGE_SIZES.indexOf(size) === -1 ? 20 : size,
      sort: REPO_SORTS[sort] ? sort : 'name',
      order: query.get('order') === 'desc' ? 'desc' : 'asc',
      q: String(query.get('q') || '').slice(0, 120),
      includeArchived: query.get('include_archived') === '1',
    };
  }

  function reposHash(state) {
    const params = { page: state.page, size: state.size, sort: state.sort, order: state.order, q: state.q };
    if (state.includeArchived) params.include_archived = '1';
    if (params.page === 1) delete params.page;
    if (params.size === 20) delete params.size;
    if (params.sort === 'name') delete params.sort;
    if (params.order === 'asc') delete params.order;
    return hashFor('repos', params);
  }

  function reposApiPath(view) {
    const search = new URLSearchParams();
    search.set('page', String(view.page));
    search.set('size', String(view.size));
    search.set('sort', view.sort);
    search.set('order', view.order);
    if (view.q) search.set('q', view.q);
    if (view.includeArchived) search.set('include_archived', '1');
    return '/repos?' + search.toString();
  }

  function sortHeader(view, key, label) {
    const active = view.sort === key;
    const indicator = active ? (view.order === 'asc' ? '▲' : '▼') : '↕';
    return '<button type="button" class="th-sort' + (active ? ' is-active' : '') + '" data-act="repo-sort" ' +
      'data-sort="' + key + '" aria-label="按' + esc(label) + '排序">' + esc(label) +
      ' <span class="sort-ind" aria-hidden="true">' + indicator + '</span></button>';
  }

  function repoRowHTML(repo, query) {
    const name = String(repo.name || '');
    const description = String(repo.description || '').trim();
    const editable = can('create');
    const missing = Array.isArray(repo.missing_groups) ? repo.missing_groups : [];
    const badges = [
      repo.state === 'frozen' ? '<span class="badge badge-warn" title="项目已结项，写权限被收回；恢复可解冻">只读冻结</span>' : '',
      repo.state === 'archived' ? '<span class="badge badge-muted">已归档</span>' : '',
      repo.readonly ? '<span class="badge badge-muted">只读</span>' : '',
      repo.error ? '<span class="badge badge-danger">异常</span>' : '',
      repo.partial
        ? '<span class="badge badge-warn" title="你只被授权了该仓库的部分目录，检出时请使用子路径">部分目录</span>'
        : '',
      missing.length
        ? '<span class="badge badge-danger" title="权限配置引用了不存在的组：' +
            esc(missing.map(function (g) { return '@' + g; }).join('、')) + '；当前仓库对所有人不可访问">权限异常</span>'
        : '',
    ].join('');
    const actions = [
      '<button type="button" class="btn btn-sm btn-ghost" data-act="repo-open" data-name="' + esc(name) + '">详情</button>',
      can('create') ? '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-copy" data-name="' + esc(name) + '">复制</button>' : '',
      can('delete') ? '<button type="button" class="btn btn-sm btn-danger" data-act="repo-delete" data-name="' + esc(name) + '">删除</button>' : '',
    ].join('');
    // tabindex：窄屏卡片化后行仍是唯一入口，键盘用户要能 Tab 到行再按 Enter 打开
    // 仓库详情（C5）；点击行为仍由 data-act 委托处理，键盘走 onDocumentKeydown。
    return '<tr class="clickable" data-act="repo-open" data-name="' + esc(name) + '" tabindex="0">' +
      '<td class="cell-name" data-label="仓库名称"><span class="repo-name" title="' + esc(name) + '">' + ico('repo') + ' ' + highlight(name, query) + '</span>' +
        (badges ? '<span class="repo-badges">' + badges + '</span>' : '') +
        '<span class="repo-tag-chips" data-repo-tags="' + esc(name) + '"></span></td>' +
      '<td class="cell-desc" data-label="描述"><div class="desc-cell" data-name="' + esc(name) + '">' +
        '<span class="desc-text"' + (description ? ' title="' + esc(description) + '"' : '') + '>' +
        (description ? highlight(description, query) : '<span class="muted">—</span>') + '</span>' +
        (editable ? '<button type="button" class="row-edit" data-act="repo-desc-edit" data-name="' + esc(name) +
          '" aria-label="编辑 ' + esc(name) + ' 的描述" title="编辑描述">' + ico('edit') + '</button>' : '') +
      '</div></td>' +
      '<td class="mono num" data-label="版本">r' + esc(repo.revision || 0) + '</td>' +
      '<td class="nowrap" data-label="最后修改">' + esc(cleanServerTime(repo.last_changed)) + '</td>' +
      '<td title="' + esc(repo.last_author || '') + '" data-label="最后作者">' + esc(repo.last_author_name || repo.last_author || '—') + '</td>' +
      '<td class="nowrap num" data-label="大小">' + esc(repo.size_text || humanSize(repo.size_bytes)) + '</td>' +
      '<td class="cell-actions" data-label="操作">' + actions + '</td>' +
    '</tr>';
  }

  function reposTableHTML(items, view) {
    function th(key, label, extra) {
      const active = view.sort === key;
      const sortAttr = active ? ' aria-sort="' + (view.order === 'asc' ? 'ascending' : 'descending') + '"' : '';
      return '<th scope="col"' + sortAttr + (extra ? ' class="' + extra + '"' : '') + '>' +
        (key ? sortHeader(view, key, label) : esc(label)) + '</th>';
    }
    return '<div class="table-wrap cards-wrap"><table class="data repo-table cards"><thead><tr>' +
      th('name', '仓库名称') +
      '<th scope="col">描述</th>' +
      th('revision', '版本', 'num') +
      th('changed', '最后修改') +
      '<th scope="col">最后作者</th>' +
      th('size', '大小', 'num') +
      '<th scope="col" class="cell-actions">操作</th>' +
    '</tr></thead><tbody>' + items.map(function (repo) { return repoRowHTML(repo, view.q); }).join('') + '</tbody></table></div>';
  }

  function reposEmptyHTML(view, index) {
    if (view.q) {
      return emptyState({
        icon: 'search',
        title: '没有匹配的仓库',
        desc: '没有仓库名称或描述包含「' + view.q + '」。',
        action: '<button type="button" class="btn btn-subtle" data-act="repo-search-clear">清空搜索</button>',
      });
    }
    if (index && !index.last_scan_at && !index.total) {
      return emptyState({
        icon: 'refresh',
        title: '正在建立仓库索引…',
        desc: '后台正在扫描仓库，通常需要几十秒；完成后这里会自动刷新，无需手动重试。',
      });
    }
    return emptyState({
      icon: 'repo',
      title: '还没有仓库',
      desc: '创建第一个 Subversion 仓库，开始管理代码。',
      action: can('create') ? newRepoButton() : '',
    });
  }

  function paginationHTML(options) {
    const page = Math.max(1, options.page || 1);
    const pages = Math.max(1, options.pages || 1);
    const total = options.total;
    const act = options.act;
    const buttons = [];
    const pageButton = (value) => '<button type="button" class="pager-btn' + (value === page ? ' is-active' : '') +
      '" data-act="' + act + '" data-page="' + value + '"' + (value === page ? ' aria-current="page"' : '') + '>' + value + '</button>';
    let start = Math.max(1, page - 2);
    let end = Math.min(pages, start + 4);
    start = Math.max(1, end - 4);
    if (start > 1) {
      buttons.push(pageButton(1));
      if (start > 2) buttons.push('<span class="pager-gap" aria-hidden="true">…</span>');
    }
    for (let value = start; value <= end; value += 1) buttons.push(pageButton(value));
    if (end < pages) {
      if (end < pages - 1) buttons.push('<span class="pager-gap" aria-hidden="true">…</span>');
      buttons.push(pageButton(pages));
    }
    return '<div class="pager">' +
      '<span class="pager-info">' + (total === undefined || total === null ? '' : '共 ' + esc(total) + ' 条 · ') +
        '第 ' + page + ' / ' + pages + ' 页</span>' +
      '<div class="pager-btns">' +
        '<button type="button" class="pager-btn pager-arrow" data-act="' + act + '" data-page="' + (page - 1) + '"' +
          (page <= 1 ? ' disabled' : '') + ' aria-label="上一页">' + ico('chevron-left') + '</button>' +
        buttons.join('') +
        '<button type="button" class="pager-btn pager-arrow" data-act="' + act + '" data-page="' + (page + 1) + '"' +
          (page >= pages ? ' disabled' : '') + ' aria-label="下一页">' + ico('chevron-right') + '</button>' +
      '</div>' +
    '</div>';
  }

  function renderReposResults(view, data) {
    const box = document.getElementById('repos-results');
    if (!box) return;
    state.reposPageCount = data.pages || 1;
    const items = Array.isArray(data.items) ? data.items : [];
    const count = document.getElementById('repos-count');
    if (count) {
      count.textContent = '共 ' + (data.total || 0) + ' 个仓库' +
        (view.q ? ' · 关键字「' + view.q + '」' : '') +
        (data.total ? ' · 按' + (REPO_SORTS[view.sort] || '名称') + (view.order === 'asc' ? '升序' : '降序') : '');
    }
    box.innerHTML = (items.length ? reposTableHTML(items, view) : reposEmptyHTML(view, data.index)) +
      (data.total ? paginationHTML({ page: view.page, pages: data.pages || 1, total: data.total, act: 'repo-page' }) : '');
    loadRepoTagsForList();
    // First boot after a restart / data migration: the background index has not
    // scanned anything yet. Poll until repositories appear instead of showing a
    // convincing-but-wrong "还没有仓库".
    if (!data.total && data.index && !data.index.last_scan_at) {
      if (reposIndexRetry < 20) {
        reposIndexRetry += 1;
        window.setTimeout(function () {
          if (state.reposList === view) refreshReposList();
        }, 2500);
      }
    } else {
      reposIndexRetry = 0;
    }
  }

  function renderReposShell(view, data) {
    const searchIcon = ico('search');
    setView(
      pageHead(
        '仓库',
        '服务端分页、排序与搜索；点击表头排序，点击行进入仓库详情，描述支持行内编辑。',
        refreshButton() + (can('create') ? newRepoButton() : '')
      ) +
      '<section class="panel" id="repos-panel">' +
        '<div class="panel-head">' +
          '<div class="panel-head-main"><h2 class="panel-title">仓库</h2><span class="panel-sub" id="repos-count"></span></div>' +
          '<div class="panel-tools">' +
            '<div class="list-search">' + searchIcon +
              '<input id="repos-search" class="input search-input" type="search" placeholder="搜索仓库名称或描述…" ' +
                'value="' + esc(view.q) + '" aria-label="搜索仓库" autocomplete="off" spellcheck="false">' +
            '</div>' +
            '<label class="check small"><input type="checkbox" id="repos-include-archived"' +
              (view.includeArchived ? ' checked' : '') + '> 含归档</label>' +
            '<label class="size-select">每页 <select id="repos-size" class="input" data-act="repo-size" aria-label="每页数量">' +
              PAGE_SIZES.map((size) => '<option value="' + size + '"' + (view.size === size ? ' selected' : '') + '>' + size + '</option>').join('') +
            '</select></label>' +
          '</div>' +
        '</div>' +
        '<div class="panel-body flush" id="repos-results"></div>' +
      '</section>'
    );
    bindReposSearch();
    renderReposResults(view, data);
  }

  function bindReposSearch() {
    const archivedBox = document.getElementById('repos-include-archived');
    if (archivedBox) {
      archivedBox.addEventListener('change', function () {
        const view = state.reposList || reposQueryState(parseRoute());
        state.reposList = Object.assign({}, view, { includeArchived: !!archivedBox.checked, page: 1 });
        replaceHash(reposHash(state.reposList));
        refreshReposList();
      });
    }
    const input = document.getElementById('repos-search');
    if (!input) return;
    const apply = () => {
      const view = state.reposList || reposQueryState(parseRoute());
      const value = input.value.trim();
      if (view.q === value) return;
      state.reposList = Object.assign({}, view, { q: value, page: 1 });
      replaceHash(reposHash(state.reposList));
      refreshReposList();
    };
    input.addEventListener('input', () => {
      window.clearTimeout(reposSearchTimer);
      reposSearchTimer = window.setTimeout(apply, 320);
    });
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        window.clearTimeout(reposSearchTimer);
        apply();
      } else if (event.key === 'Escape' && input.value) {
        event.preventDefault();
        input.value = '';
        apply();
      }
    });
  }

  async function refreshReposList() {
    const view = state.reposList;
    if (!view) return;
    const token = routeToken;
    const panel = document.getElementById('repos-panel');
    if (panel) panel.classList.add('is-busy');
    try {
      const data = await api(reposApiPath(view));
      if (token !== routeToken || state.reposList !== view) return;
      if (data.pages && view.page > data.pages && data.total > 0) {
        view.page = data.pages;
        replaceHash(reposHash(view));
        return refreshReposList();
      }
      renderReposResults(view, data);
    } catch (err) {
      toast(failMessage(err), 'error');
    } finally {
      if (panel) panel.classList.remove('is-busy');
    }
  }

  async function viewRepos(route, token) {
    reposIndexRetry = 0;
    setView(loadingView('正在加载仓库列表…', { cards: false }));
    const view = reposQueryState(route);
    state.reposList = view;
    const data = await api(reposApiPath(view));
    if (token !== routeToken) return;
    if (data.pages && view.page > data.pages && data.total > 0) {
      view.page = data.pages;
      replaceHash(reposHash(view));
      return viewRepos(parseRoute(), token);
    }
    state.reposListHash = reposHash(view);
    renderReposShell(view, data);
  }

  function sortRepos(key) {
    const current = state.reposList || reposQueryState(parseRoute());
    const next = Object.assign({}, current);
    if (current.sort === key) next.order = current.order === 'asc' ? 'desc' : 'asc';
    else {
      next.sort = key;
      next.order = key === 'name' ? 'asc' : 'desc';
    }
    next.page = 1;
    state.reposList = next;
    replaceHash(reposHash(next));
    refreshReposList();
  }

  function gotoRepoPage(page) {
    const view = state.reposList;
    if (!view) return;
    const pages = state.reposPageCount || 1;
    view.page = Math.max(1, Math.min(pages, page));
    replaceHash(reposHash(view));
    refreshReposList();
  }

  function repoDescCellHTML(name, description) {
    const editable = can('create');
    return '<span class="desc-text">' + (description ? esc(description) : '<span class="muted">—</span>') + '</span>' +
      (editable ? '<button type="button" class="row-edit" data-act="repo-desc-edit" data-name="' + esc(name) +
        '" aria-label="编辑 ' + esc(name) + ' 的描述" title="编辑描述">' + ico('edit') + '</button>' : '');
  }

  function startRepoDescEdit(button) {
    const cell = button.closest('.desc-cell');
    if (!cell) return;
    const name = button.dataset.name || cell.dataset.name || '';
    const current = cell.querySelector('.desc-text');
    const raw = current && current.textContent.trim() !== '—' ? current.textContent.trim() : '';
    cell.innerHTML = '<form class="desc-form" novalidate>' +
      '<input class="input desc-input" maxlength="500" value="' + esc(raw) + '" aria-label="仓库描述" ' +
        'placeholder="输入仓库描述，留空则清除">' +
      '<div class="desc-actions">' +
        '<button type="submit" class="btn btn-sm btn-primary">保存</button>' +
        '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-desc-cancel">取消</button>' +
      '</div></form>';
    const form = cell.querySelector('form');
    const input = cell.querySelector('.desc-input');
    const cancel = () => {
      cell.innerHTML = repoDescCellHTML(name, raw);
    };
    input.focus();
    input.select();
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      if (submit.disabled) return;
      const description = input.value.trim();
      setBusy(submit, true, '保存中…');
      try {
        const result = await api('/repos/' + enc(name) + '/meta', { method: 'PUT', body: { description: description } });
        cell.innerHTML = repoDescCellHTML(name, String(result.description || description));
        toast('仓库「' + name + '」的描述已更新', 'success');
      } catch (err) {
        toast(failMessage(err), 'error');
        setBusy(submit, false);
      }
    });
    const cancelButton = cell.querySelector('[data-act="repo-desc-cancel"]');
    if (cancelButton) cancelButton.addEventListener('click', cancel);
    input.addEventListener('keydown', (event) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        cancel();
      }
    });
  }

  function openRepoDescModal(name, current) {
    openFormModal({
      title: '编辑仓库描述',
      subtitle: '仓库：' + name,
      submitText: '保存描述',
      body:
        '<div class="callout callout-info">' + ico('info') +
          '<div><strong>描述仅保存在管理控制台</strong><p>不会修改仓库内容或提交历史，用于在列表中快速识别仓库用途。</p></div></div>' +
        '<div class="field"><label class="field-label" for="repo-desc-input">仓库描述</label>' +
          '<textarea id="repo-desc-input" class="input" rows="4" maxlength="500" placeholder="用一两句话说明仓库用途">' +
            esc(current || '') + '</textarea>' +
          '<p class="field-hint">最多 500 个字符，留空表示清除描述。</p></div>',
      async onSubmit({ form }) {
        const description = String(form.querySelector('#repo-desc-input').value || '').trim();
        const result = await api('/repos/' + enc(name) + '/meta', { method: 'PUT', body: { description: description } });
        if (state.repoDetail && state.repoDetail.name === name) state.repoDetail.description = String(result.description || '');
        renderRepoDescLine(name, String(result.description || ''));
        closeModal(true);
        toast('仓库描述已更新', 'success');
      },
    });
  }

  /* ======================================================================
   * 区块 14：仓库详情（信息区 + 概览 / 历史 / 权限 / 钩子 / 运维）
   * ==================================================================== */
  function renderRepoDescLine(name, description) {
    const line = document.getElementById('repo-desc-line');
    if (!line) return;
    const desc = String(description || '').trim();
    line.innerHTML = (desc ? esc(desc) : '<span class="muted">暂无描述</span>') +
      (can('create') ? ' <button type="button" class="link-btn" data-act="repo-desc-modal" data-name="' + esc(name) + '">' +
        (desc ? '编辑' : '添加描述') + '</button>' : '');
  }

  function renderRepoDetailShell(name, repo, description, tab) {
    const missingGroups = Array.isArray(repo.missing_groups) ? repo.missing_groups : [];
    const svnUrl = repo.url || svnPath(name);
    const absolute = absoluteUrl(svnUrl);
    const explain = repo.explain || null;
    const partialInfo = explain && explain.verdict === 'partial' ? explain : null;
    let checkout = missingGroups.length ? '' : 'svn checkout ' + absolute;
    if (partialInfo && partialInfo.visible_paths && partialInfo.visible_paths.length) {
      checkout = 'svn checkout ' + absolute + partialInfo.visible_paths[0];
    }
    const partialBanner = partialInfo
      ? '<div class="callout callout-warn" style="margin:0 0 14px">' + ico('info') +
          '<div><strong>你只能访问该仓库的部分目录</strong>' +
          '<p>可见路径：' + partialInfo.visible_paths.map(function (path) {
            return '<code class="mono">' + esc(path) + '</code>';
          }).join('、') + '。检出整库会得到 403，请使用横幅下方的检出命令（已指向可访问子路径）。</p></div></div>'
      : '';
    const stateBanner = (repo.state === 'frozen' || repo.state === 'archived')
      ? '<div class="callout ' + (repo.state === 'archived' ? 'callout-info' : 'callout-warn') + '" style="margin:0 0 14px">' + ico('lock') +
          '<div><strong>仓库当前为' + (repo.state === 'archived' ? '归档' : '只读冻结') + '状态</strong>' +
          '<p>所有写权限（rw）在冻结时被收回为只读，SVN 会拒绝提交。' +
          (repo.state_reason ? '原因：' + esc(repo.state_reason) + '。' : '') +
          (repo.state_at ? '操作：' + esc(repo.state_by || '') + ' @ ' + esc(fmtDateTime(repo.state_at)) + '。' : '') + '</p>' +
          (can('create') ? '<p><button type="button" class="btn btn-sm btn-primary" data-act="repo-state" data-name="' + esc(name) + '" data-state="' + esc(repo.state) + '">恢复为活跃 / 调整状态</button></p>' : '') +
          '</div></div>'
      : '';
    const sensitivityBanner = (repo.sensitivity && repo.sensitivity.level !== 'normal')
      ? '<div class="callout ' + (repo.sensitivity.level === 'critical' ? 'callout-danger' : 'callout-warn') + '" style="margin:0 0 14px">' + ico('shield') +
        '<div><strong>' + (repo.sensitivity.level === 'critical' ? '核心仓库' : '敏感仓库') + '</strong>' +
        '<p>新增 rw 授权需要另一名超级管理员在高危复核页确认后才会生效。' + (repo.sensitivity.reason ? ' 说明：' + esc(repo.sensitivity.reason) : '') + '</p></div></div>'
      : '';
    const restoreBanner = repo.restore_report
      ? '<div class="callout callout-info" style="margin:0 0 14px">' + ico('download') +
          '<div><strong>本仓库恢复自备份 ' + esc(repo.restore_report.backup || '') + '</strong>' +
          '<p>已过滤 ' + esc(repo.restore_report.filtered || 0) + ' 条失效授权（账户不存在/外部账户已过期/组不存在）。' +
          ((repo.restore_report.removed || []).length
            ? ' 包括：' + esc((repo.restore_report.removed || []).slice(0, 6).map(function (item) { return item.account; }).join('、')) : '') +
          '</p></div></div>'
      : '';
    const permissionBanner = missingGroups.length
      ? '<div class="callout callout-danger" style="margin:0 0 14px">' + ico('alert') +
          '<div><strong>权限配置异常：仓库当前对所有人不可访问</strong>' +
          '<p>授权配置引用了 VisualSVN 中不存在的组：' +
          esc(missingGroups.map(function (g) { return '@' + g; }).join('、')) +
          '。SVN 会因此拒绝整份 authz，连你也无法检出。请让超级管理员在 VisualSVN 中创建这些组，或改用已存在的组重新授权。</p>' +
          '<p class="muted">修复后刷新本页，状态会自动变为正常。</p>' +
          '<p>' + (isSuperadmin()
            ? '<button type="button" class="btn btn-sm btn-primary" data-act="missing-group-create" ' +
                'data-groups="' + esc(JSON.stringify(missingGroups)) + '">新建缺失分组（' + missingGroups.length + '）</button>'
            : '<span class="muted">把上面的组名发给超级管理员，在「分组」页创建后即可恢复。</span>') +
          '</p></div></div>'
      : '';
    const badges =
      (repo.state === 'frozen' ? '<span class="badge badge-warn">只读冻结</span>' : '') +
      (repo.state === 'archived' ? '<span class="badge badge-muted">已归档</span>' : '') +
      '<span class="badge badge-brand">r' + esc(repo.revision || 0) + '</span>' +
      '<span class="badge badge-muted">' + esc(repo.size_text || humanSize(repo.size_bytes)) + '</span>' +
      (repo.sensitivity && repo.sensitivity.level === 'sensitive' ? '<span class="badge badge-warn">敏感仓库</span>' : '') +
      (repo.sensitivity && repo.sensitivity.level === 'critical' ? '<span class="badge badge-danger">核心仓库</span>' : '') +
      (repo.readonly ? '<span class="badge badge-warn">只读</span>' : '') +
      '<span class="badge badge-info">' + esc(repo.last_author || '未知作者') + '</span>' +
      '<span class="badge badge-muted">最后提交 ' + esc(fmtDateTime(repo.last_changed)) + '</span>';
    const canManageRepo = isAdminPlus();
    const rootRead = repo.root_read !== false;
    const visibleTabs = REPO_TAB_ORDER.filter(function (key) {
      if (key === 'access' || key === 'hooks' || key === 'ops') return canManageRepo;
      if ((key === 'history' || key === 'files') && !rootRead) return false;
      return true;
    });
    const activeTab = visibleTabs.indexOf(tab) >= 0 ? tab : 'overview';
    state.repoTab = activeTab;
    setView(
      '<div class="repo-hero">' +
        '<div class="repo-hero-main">' +
          '<div class="repo-hero-title"><span class="repo-hero-icon">' + ico('repo') + '</span>' +
            '<h1 class="page-title">' + esc(name) + '</h1>' +
          '<a class="btn btn-sm btn-subtle" href="#/repos" data-act="repo-back-list">' + ico('chevron-left') + ' 返回仓库列表</a>' +
          '</div>' +
          '<div class="repo-hero-badges">' + badges + '</div>' +
          '<p class="repo-desc-line" id="repo-desc-line">' + (description ? esc(description) : '<span class="muted">暂无描述</span>') +
            (can('create') ? ' <button type="button" class="link-btn" data-act="repo-desc-modal" data-name="' + esc(name) + '">' +
              (description ? '编辑' : '添加描述') + '</button>' : '') + '</p>' +
        '</div>' +
        '<div class="repo-hero-actions">' +
            '<button type="button" class="btn btn-sm' + (isFavorite(name) ? ' btn-primary' : '') +
              '" data-act="repo-fav" data-name="' + esc(name) + '">' +
              (isFavorite(name) ? '★ 已收藏' : '☆ 收藏') + '</button>' +
          (can('create') ? '<button type="button" class="btn btn-sm" data-act="repo-copy" data-name="' + esc(name) + '">' + ico('copy') + ' 复制仓库</button>' : '') +
          (can('create') ? '<button type="button" class="btn btn-sm" data-act="repo-rename" data-name="' + esc(name) + '">' + ico('tag') + ' 重命名</button>' : '') +
          (isSuperadmin() ? '<button type="button" class="btn btn-sm" data-act="repo-transfer" data-name="' + esc(name) + '">' + ico('groups') + ' 移交组</button>' : '') +
          (isSuperadmin() ? '<button type="button" class="btn btn-sm" data-act="repo-sensitivity" data-name="' + esc(name) + '">' + ico('shield') + ' 敏感级别</button>' : '') +
          (can('create') ? '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-state" data-name="' + esc(name) + '" data-state="' + esc(repo.state || 'active') + '">' +
            (repo.state === 'active' ? ico('lock') + ' 冻结/归档' : ico('lock') + ' 调整状态') + '</button>' : '') +
          (can('delete') ? '<button type="button" class="btn btn-sm btn-danger" data-act="repo-delete" data-name="' + esc(name) + '">' + ico('recycle') + ' 删除仓库</button>' : '') +
        '</div>' +
      '</div>' +
      '<div class="url-grid">' +
        '<div class="url-card"><span class="url-label">' + ico('tag') + ' 仓库地址</span>' +
          '<code class="url-value">' + esc(svnUrl) + '</code>' +
          '<button type="button" class="icon-btn" data-act="copy-text" data-copy="' + esc(absolute) + '" aria-label="复制仓库地址" title="复制仓库地址">' + ico('copy') + '</button></div>' +
        '<div class="url-card"><span class="url-label">' + ico('terminal') + ' 检出命令</span>' +
          '<code class="url-value">' + esc(checkout) + '</code>' +
          '<button type="button" class="icon-btn" data-act="copy-text" data-copy="' + esc(checkout) + '" aria-label="复制检出命令" title="复制检出命令">' + ico('copy') + '</button></div>' +
      '</div>' +
      permissionBanner +
      stateBanner +
      sensitivityBanner +
      restoreBanner +
      partialBanner +
      '<nav class="repo-tabs" role="tablist" aria-label="仓库详情">' +
        visibleTabs.map((key) => '<button type="button" class="repo-tab' + (key === activeTab ? ' is-active' : '') + '" role="tab" ' +
          'id="tab-' + key + '" aria-selected="' + (key === activeTab ? 'true' : 'false') + '" aria-controls="repo-tab-panel" ' +
          'data-act="repo-tab" data-tab="' + key + '">' + ico(REPO_TABS[key].icon) + '<span>' + REPO_TABS[key].label + '</span></button>').join('') +
      '</nav>' +
      '<div id="repo-tab-panel" class="repo-tab-panel" role="tabpanel" aria-labelledby="tab-' + activeTab + '">' + skeletonTable(4) + '</div>'
    );
  }

  function openRepoStateModal(name, currentState) {
    const owner = (state.repoDetail && state.repoDetail.owner) || '';
    const project = (state.repoDetail && state.repoDetail.project) || '';
    openFormModal({
      title: '仓库状态：' + name,
      subtitle: '冻结/归档会收回所有 rw 写权限（改为只读），恢复时自动还原；归档默认不在列表显示',
      submitText: '保存状态',
      body:
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="repo-state-value">状态</label>' +
            '<select id="repo-state-value" class="input">' +
              '<option value="active"' + (currentState === 'active' ? ' selected' : '') + '>活跃</option>' +
              '<option value="frozen"' + (currentState === 'frozen' ? ' selected' : '') + '>只读冻结</option>' +
              '<option value="archived"' + (currentState === 'archived' ? ' selected' : '') + '>归档</option>' +
            '</select></div>' +
          '<div class="field"><label class="field-label" for="repo-owner">责任人</label>' +
            '<input id="repo-owner" class="input mono" list="users-dl" value="' + esc(owner) + '"></div>' +
          '<div class="field"><label class="field-label" for="repo-project">项目/部门</label>' +
            '<input id="repo-project" class="input" value="' + esc(project) + '"></div>' +
        '</div>' +
        '<div class="field"><label class="field-label" for="repo-state-reason">原因</label>' +
          '<input id="repo-state-reason" class="input" maxlength="200" placeholder="例如：项目结项，只读保留"></div>',
      async onSubmit({ form }) {
        await api('/repos/' + enc(name) + '/state', {
          method: 'POST',
          body: {
            state: form.querySelector('#repo-state-value').value,
            reason: String(form.querySelector('#repo-state-reason').value || '').trim(),
            owner: String(form.querySelector('#repo-owner').value || '').trim(),
            project: String(form.querySelector('#repo-project').value || '').trim(),
          },
        });
        toast('仓库状态已更新', 'success');
        const route = parseRoute();
        if (route.name === 'repos' && route.repoName) await viewRepoDetail(route, routeToken);
      },
    });
  }

  async function viewRepoDetail(route, token) {
    const name = route.repoName;
    setView(loadingView('正在加载仓库详情…', { cards: false }));
    const results = await Promise.all([
      settle(api('/repos/' + enc(name))),
      settle(api('/repos?page=1&size=50&sort=name&order=asc&q=' + encodeURIComponent(name))),
      can('create') ? settle(api('/groups')) : Promise.resolve({ ok: false }),
    ]);
    if (results[2] && results[2].ok && results[2].data) {
      state.groupsData = Array.isArray(results[2].data.items) ? results[2].data.items : [];
    }
    if (token !== routeToken) return;
    if (!results[0].ok) {
      setView(pageHead('仓库详情') + notFoundBlock('无法打开仓库', failMessage(results[0].error)));
      return;
    }
    const repo = (results[0].data && results[0].data.repo) || {};
    let description = '';
    if (results[1].ok && Array.isArray(results[1].data.items)) {
      const match = results[1].data.items.find((item) => item.name === name);
      if (match) description = String(match.description || '');
    }
    state.repoDetail = { name: name, repo: repo, description: description };
    renderRepoDetailShell(name, repo, description, route.tab);
    await loadRepoTab(name, state.repoTab || route.tab, token);
  }

  /* ---------------------------------------------------------------- files */
  /* 文件类型徽标：目录/图片/PDF/Word/Excel/PPT/压缩包/音视频/代码/文本 */
  const FILE_TYPE_RULES = [
    ['图片', 'image', ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'ico', 'svg', 'avif']],
    ['PDF', 'pdf', ['pdf']],
    ['Word', 'office', ['docx', 'doc', 'rtf']],
    ['Excel', 'sheet', ['xlsx', 'xls']],
    ['表格', 'sheet', ['csv', 'tsv']],
    ['PPT', 'slide', ['pptx', 'ppt']],
    ['压缩包', 'archive', ['zip', 'rar', '7z', 'gz', 'tgz', 'tar', 'jar', 'war', 'apk', 'whl', 'nupkg']],
    ['音视频', 'media', ['mp3', 'wav', 'ogg', 'm4a', 'aac', 'flac', 'mp4', 'webm', 'mov', 'm4v']],
    ['代码', 'code', ['c', 'h', 'cc', 'hpp', 'cpp', 'cxx', 'hh', 'cs', 'java', 'kt', 'py', 'pyw', 'js', 'mjs', 'cjs',
      'ts', 'tsx', 'jsx', 'vue', 'svelte', 'go', 'rs', 'php', 'rb', 'pl', 'lua', 'swift', 'scala', 'dart', 'sql',
      'sh', 'bash', 'bat', 'cmd', 'ps1', 'css', 'scss', 'less', 'html', 'htm', 'xml', 'xsd', 'xsl', 'json', 'jsonc',
      'yaml', 'yml', 'toml', 'ini', 'conf', 'cfg', 'cmake', 'mk', 'makefile', 'asm', 's', 'ld', 'patch', 'diff',
      'proto', 'gradle', 'sln', 'vcxproj', 'uvprojx', 'properties', 'env', 'hex', 'map']],
    ['文本', 'text', ['md', 'markdown', 'txt', 'log', 'rst', 'tex', 'bib', 'tcl', 'vim', 'gitignore']],
  ];

  function fileTypeInfo(item) {
    if (item.kind === 'dir') return { label: '目录', cls: 'dir' };
    const name = String(item.name || '');
    const ext = name.indexOf('.') >= 0 ? name.split('.').pop().toLowerCase() : '';
    for (let index = 0; index < FILE_TYPE_RULES.length; index += 1) {
      if (FILE_TYPE_RULES[index][2].indexOf(ext) !== -1) {
        return { label: FILE_TYPE_RULES[index][0], cls: FILE_TYPE_RULES[index][1] };
      }
    }
    return { label: '文件', cls: 'other' };
  }

  function fileTypeInfoForName(name) {
    return fileTypeInfo({ name: name, kind: 'file' });
  }

  function fileBreadcrumbs(path) {
    let acc = '';
    let html = '<button type="button" class="file-crumb" data-act="repo-dir" data-path="/">' +
      ico('folder') + ' 根目录</button>';
    String(path || '/').split('/').filter(Boolean).forEach(function (part) {
      acc += '/' + part;
      html += '<span class="file-crumb-sep">›</span>' +
        '<button type="button" class="file-crumb" data-act="repo-dir" data-path="' + esc(acc) + '">' +
        esc(part) + '</button>';
    });
    return '<nav class="file-crumbs">' + html + '</nav>';
  }

  function repoFileEmptyPreview() {
    return '<div class="empty-state"><div class="empty-icon">' + ico('file') + '</div>' +
      '<h3>点击文件在本页预览</h3>' +
      '<p>文本、代码、Office 文档、图片可直接在这里阅读；PDF 会给出浏览器阅读器入口，压缩包可查看目录清单。</p></div>';
  }

  function repoFilesHTML(data, name) {
    const path = data.path || '/';
    const items = Array.isArray(data.items) ? data.items : [];
    const base = API_ROOT + '/repos/' + encodeURIComponent(name) + '/download?path=';
    const rows = items.map(function (item) {
      const isDir = item.kind === 'dir';
      const type = fileTypeInfo(item);
      return '<button type="button" class="file-row' + (isDir ? ' is-dir' : ' is-file') + '" ' +
        'data-act="' + (isDir ? 'repo-dir' : 'repo-file') + '" data-path="' + esc(item.path) + '" ' +
        'data-name="' + esc(item.name) + '" data-type="' + type.cls + '" title="' + esc(item.path) + '">' +
        '<span class="file-icon">' + ico(isDir ? 'folder' : 'file') + '</span>' +
        '<span class="file-name">' + esc(item.name) + (isDir ? '/' : '') + '</span>' +
        '<span class="file-type type-' + type.cls + '">' + esc(type.label) + '</span>' +
        '<span class="file-meta">' + (isDir ? '—' : humanSize(item.size)) + '</span>' +
        '<span class="file-meta">' + (item.author ? esc(item.author) : '—') + '</span>' +
        '<span class="file-meta">' + (item.revision ? 'r' + esc(item.revision) : '') + '</span>' +
        '</button>';
    }).join('');
    const empty = items.length
      ? '<div id="repo-file-list" class="file-list">' + rows + '</div>'
      : '<div class="empty-state"><div class="empty-icon">' + ico('folder') + '</div>' +
        '<h3>空目录</h3><p>这个目录在最新版本里没有内容。</p></div>';
    return '<section class="panel file-browser">' +
      '<div class="panel-head"><h2>文件浏览</h2>' +
      '<span class="muted">最新版本 r' + esc(data.revision || 0) + ' · 点击目录进入，点击文件在本页预览</span></div>' +
      '<div class="panel-body">' + fileBreadcrumbs(path) +
      '<div class="file-filter-row">' +
        '<input id="repo-file-filter" class="input" type="search" autocomplete="off" ' +
          'placeholder="筛选当前目录的文件名…" aria-label="筛选文件名">' +
        '<span id="repo-file-count" class="muted small">' + items.length + ' 项</span>' +
      '</div>' +
      '<div class="file-toolbar">' +
        '<a class="btn btn-sm btn-subtle" href="' + base + encodeURIComponent(path) + '">' + ico('download') + ' 下载当前目录</a>' +
        '<a class="btn btn-sm btn-subtle" href="' + base + '%2F">' + ico('download') + ' 下载整库</a>' +
        '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-dir-link" data-name="' + esc(name) +
          '" data-path="' + esc(path) + '">' + ico('copy') + ' 复制目录链接</button>' +
        '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-dir-svn" data-name="' + esc(name) +
          '" data-path="' + esc(path) + '">复制 SVN 地址</button>' +
      '</div>' + empty +
      '<div id="repo-file-filter-empty" class="empty-state file-filter-empty" hidden>' +
        '<div class="empty-icon">' + ico('search') + '</div><h3>没有匹配的文件</h3>' +
        '<p>当前目录里没有文件名包含筛选关键字的条目。</p>' +
        '<button type="button" class="btn btn-subtle btn-sm" data-act="repo-filter-clear">清空筛选</button></div>' +
      '<div id="repo-file-preview" class="file-preview-pane is-empty" tabindex="-1" role="region" aria-label="文件预览">' +
        repoFileEmptyPreview() + '</div>' +
      '</div></section>';
  }

  function applyRepoFileFilter(query) {
    const input = document.getElementById('repo-file-filter');
    const rows = $$('#repo-file-list .file-row');
    if (!rows.length) return;
    const total = rows.length;
    const needle = String(query || '').trim().toLowerCase();
    let shown = 0;
    rows.forEach(function (row) {
      const hit = !needle || String(row.dataset.name || '').toLowerCase().indexOf(needle) !== -1;
      row.hidden = !hit;
      if (hit) shown += 1;
    });
    const count = document.getElementById('repo-file-count');
    if (count) count.textContent = needle ? (shown + ' / ' + total + ' 项') : (total + ' 项');
    const list = document.getElementById('repo-file-list');
    const emptyBox = document.getElementById('repo-file-filter-empty');
    if (list) list.hidden = needle !== '' && shown === 0;
    if (emptyBox) emptyBox.hidden = !(needle !== '' && shown === 0);
    if (input) input.dataset.query = needle;
  }

  function bindRepoFileFilter() {
    const input = document.getElementById('repo-file-filter');
    const rows = $$('#repo-file-list .file-row');
    if (!input || !rows.length) return;
    input.addEventListener('input', function () { applyRepoFileFilter(input.value); });
  }

  function clearRepoFileFilter() {
    const input = document.getElementById('repo-file-filter');
    if (input) input.value = '';
    applyRepoFileFilter('');
    if (input) input.focus();
  }

  async function renderRepoFiles(name, path, panel, token, seq) {
    const data = await api('/repos/' + enc(name) + '/tree?path=' + encodeURIComponent(path || '/'));
    if (token !== routeToken || seq !== state.repoSeq) return;
    state.repoFiles = {
      name: name, path: data.path || '/', items: data.items || [], revision: data.revision || 0,
    };
    state.repoPreview = null;
    panel.innerHTML = repoFilesHTML(data, name);
    bindRepoFileFilter();
  }

  async function openRepoDir(path) {
    const route = parseRoute();
    const panel = document.getElementById('repo-tab-panel');
    if (!route.repoName || !panel) return;
    const clean = path && path.charAt(0) === '/' ? path : '/' + String(path || '');
    // Keep the current directory in the URL so refresh / sharing / bookmarking
    // lands in the same folder instead of the repository root.
    const params = { tab: 'files' };
    if (clean !== '/' && clean !== '') params.path = clean;
    replaceHash(hashFor('repos/' + encodeURIComponent(route.repoName), params));
    await renderRepoFiles(route.repoName, clean, panel, routeToken, state.repoSeq);
  }

  function repoPreviewKindLabel(data) {
    if (data.kind === 'code') {
      return (data.meta && data.meta.language) || '代码';
    }
    const labels = {
      text: '文本', markdown: 'Markdown', csv: '表格数据', office: '办公文档', image: '图片',
      pdf: 'PDF', audio: '音频', video: '视频', archive: '压缩包', binary: '二进制',
      unsupported: '不支持的格式', too_large: '大文件',
    };
    return labels[data.kind] || (data.ext ? String(data.ext).toUpperCase() : '文件');
  }

  function repoPreviewMetaChips(data) {
    const chips = [];
    const meta = data.meta || {};
    const label = repoPreviewKindLabel(data);
    if (meta.language && data.kind === 'code' && meta.language !== label) chips.push(meta.language);
    if (meta.encoding && data.kind === 'code') chips.push(meta.encoding);
    if (meta.lines) chips.push(meta.lines + ' 行');
    if (meta.rows) chips.push(meta.rows + ' 行数据');
    if (meta.entries) chips.push(meta.entries + ' 个条目');
    return chips.map(function (chip) {
      return '<span class="file-chip">' + esc(chip) + '</span>';
    }).join('');
  }

  function closeRepoPreview() {
    const route = parseRoute();
    if (route.repoName) {
      const params = { tab: 'files' };
      if (route.repoPath && route.repoPath !== '/') params.path = route.repoPath;
      replaceHash(hashFor('repos/' + encodeURIComponent(route.repoName), params));
    }
    const pane = document.getElementById('repo-file-preview');
    state.repoPreview = null;
    state.repoPreviewSeq = (state.repoPreviewSeq || 0) + 1;
    const activeRow = document.querySelector('#repo-file-list .file-row.is-active');
    if (activeRow) {
      activeRow.classList.remove('is-active');
      try { activeRow.focus({ preventScroll: true }); } catch (err) { /* ignore */ }
    }
    if (!pane) return;
    pane.classList.add('is-empty');
    pane.innerHTML = repoFileEmptyPreview();
  }

  // 账户/仓库列表的行操作菜单是 <details>，被 .table-wrap 的 overflow:auto 裁切；
// 展开时把最近容器标为 menus-open，收起后恢复（否则底部的「删除/交接」等按钮点不到）。
function syncActionsMenuOverflow() {
    document.querySelectorAll('.table-wrap').forEach(function (wrap) {
      if (!wrap.querySelector) return;
      const open = wrap.querySelector('details.actions-menu[open]');
      wrap.classList.toggle('menus-open', !!open);
    });
  }

  document.addEventListener('toggle', function (event) {
    const target = event.target;
    if (target && target.matches && target.matches('details.actions-menu')) {
      syncActionsMenuOverflow();
    }
  }, true);

  function revealRepoPreview(pane) {
    if (!pane || !pane.isConnected) return;
    const rect = pane.getBoundingClientRect();
    const viewport = window.innerHeight || document.documentElement.clientHeight || 900;
    // 深链（#/repos/x?file=…）在首屏布局完成前调用时 rect 可能还没算准，
    // PDF/办公文档/ZIP 这类同步内容也常停在视口下沿：400ms 后再检查一次。
    window.setTimeout(function () {
      if (!pane.isConnected) return;
      const later = pane.getBoundingClientRect();
      if (later.top > viewport * 0.6 || later.bottom < 80) {
        try { pane.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
        catch (err) { try { pane.scrollIntoView(); } catch (err2) { /* ignore */ } }
      }
    }, 400);
    // Long directory listings push the pane entirely below the fold, so a
    // click looked like "nothing happened"; bring the preview into view.
    if (rect.top > viewport * 0.6 || rect.bottom < 80) {
      try { pane.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
      catch (err) { try { pane.scrollIntoView(); } catch (err2) { /* ignore */ } }
    }
    // 图片预览是异步撑高的：首次 reveal 时还很矮，图片加载完再滚一次，
    // 否则会停在只露出 180px 的位置（prod3-files P3-2）。
    const previewImage = pane.querySelector('img');
    if (previewImage && !previewImage.complete) {
      previewImage.addEventListener('load', function () {
        try { pane.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
        catch (err) { /* ignore */ }
      }, { once: true });
    }
    try { pane.focus({ preventScroll: true }); } catch (err) { /* ignore */ }
  }

  async function openRepoFile(path) {
    const route = parseRoute();
    const pane = document.getElementById('repo-file-preview');
    if (!route.repoName || !pane || !path) return;
    const name = route.repoName;
    const dir = path.replace(/\/[^/]*$/, '') || '/';
    const params = { tab: 'files' };
    if (dir && dir !== '/') params.path = dir;
    params.file = path;
    replaceHash(hashFor('repos/' + encodeURIComponent(name), params));
    const seq = (state.repoPreviewSeq || 0) + 1;
    state.repoPreviewSeq = seq;
    state.repoPreview = { name: name, path: path };
    $$('#repo-file-list .file-row.is-active').forEach(function (row) { row.classList.remove('is-active'); });
    $$('#repo-file-list .file-row').forEach(function (row) {
      if (row.dataset.path === path) row.classList.add('is-active');
    });
    pane.classList.remove('is-empty');
    pane.innerHTML = '<div class="file-preview-head"><span class="file-preview-path">' + esc(path) + '</span></div>' +
      '<div class="file-preview-loading"><span class="spinner"></span> 正在加载预览…</div>';
    try {
      const data = await api('/repos/' + enc(name) + '/preview-fragment?path=' + encodeURIComponent(path));
      if (seq !== state.repoPreviewSeq || !pane.isConnected) return;
      renderRepoPreview(pane, data, name);
      revealRepoPreview(pane);
    } catch (err) {
      if (seq !== state.repoPreviewSeq) return;
      pane.innerHTML = '<div class="file-preview-head"><span class="file-preview-path">' + esc(path) + '</span>' +
        '<span class="file-preview-actions"><button type="button" class="btn btn-sm btn-subtle" data-act="repo-file-close">关闭</button></span></div>' +
        '<div class="file-preview-card"><p>' + esc(failMessage(err)) + '</p>' +
        '<div class="btn-row"><button type="button" class="btn btn-subtle btn-sm" data-act="repo-file-retry" data-path="' +
        esc(path) + '">重试</button>' +
        '<a class="btn btn-subtle btn-sm" href="' + API_ROOT + '/repos/' + encodeURIComponent(name) +
        '/preview?path=' + encodeURIComponent(path) + '" target="_blank" rel="noopener">新标签打开</a></div></div>';
      revealRepoPreview(pane);
    }
  }

  function renderRepoPreview(pane, data, repoName) {
    const rawUrl = API_ROOT + data.raw_path;
    const downloadUrl = API_ROOT + data.download_path;
    const previewUrl = API_ROOT + data.preview_path;
    const type = fileTypeInfoForName(data.name);
    const kind = data.kind;
    let body = '';
    if (kind === 'image') {
      body = '<div class="file-preview-image"><a href="' + rawUrl + '" target="_blank" rel="noopener" title="打开原图">' +
        '<img src="' + rawUrl + '" alt="' + esc(data.name) + '" loading="lazy"></a></div>';
    } else if (kind === 'pdf') {
      body = '<div class="file-preview-card"><div class="file-preview-card-icon">PDF</div>' +
        '<h3>' + esc(data.name) + '</h3>' +
        '<p class="muted">控制台页面的安全策略禁止内嵌 PDF，点下方按钮用浏览器 PDF 阅读器打开（' + esc(data.size_text) + '）。</p>' +
        '<div class="btn-row"><a class="btn btn-primary" href="' + previewUrl + '" target="_blank" rel="noopener">打开 PDF</a>' +
        '<a class="btn btn-subtle" href="' + downloadUrl + '">下载文件</a></div></div>';
    } else if (kind === 'audio' || kind === 'video') {
      const mediaLabel = kind === 'audio' ? '音频' : '视频';
      body = '<div class="file-preview-card"><div class="file-preview-card-icon">' + (kind === 'audio' ? '音频' : '视频') + '</div>' +
        '<p class="muted">控制台页面的安全策略不允许内嵌媒体播放器，可在独立预览页播放或直接下载。</p>' +
        '<p class="muted">' + esc(data.size_text) + '</p>' +
        '<div class="btn-row"><a class="btn btn-primary" href="' + previewUrl + '" target="_blank" rel="noopener">打开' + mediaLabel + '预览</a>' +
        '<a class="btn btn-subtle" href="' + downloadUrl + '">下载' + mediaLabel + '</a></div></div>';
    } else if (kind === 'too_large' || kind === 'binary' || kind === 'unsupported') {
      const message = kind === 'too_large' ? '文件较大，在线预览已省略，请下载后查看。'
        : (kind === 'unsupported' ? '该格式暂不支持在线预览（旧版 Office/压缩包等），请下载后查看。'
          : '该文件是二进制文件，无法在线阅读。');
      body = '<div class="file-preview-card"><div class="file-preview-card-icon">文件</div>' +
        '<p>' + esc(message) + '</p><p class="muted">' + esc(data.size_text) + '</p>' +
        '<div class="btn-row"><a class="btn btn-primary" href="' + downloadUrl + '">下载文件</a>' +
        '<a class="btn btn-subtle" href="' + previewUrl + '" target="_blank" rel="noopener">新标签打开</a></div></div>';
    } else if (data.html) {
      const wrapNotice = data.meta && data.meta.truncated
        ? '<div class="notice">' + esc(data.meta.truncated_reason || '内容较大，仅显示前一部分。') + '</div>' : '';
      body = '<div class="file-fragment">' + wrapNotice + data.html + '</div>';
    } else {
      body = '<div class="file-preview-card"><p>预览暂不可用，请下载后查看。</p>' +
        '<a class="btn btn-subtle" href="' + downloadUrl + '">下载文件</a></div>';
    }
    const chips = repoPreviewMetaChips(data);
    pane.innerHTML =
      '<div class="file-preview-head">' +
        '<span class="file-type type-' + type.cls + '">' + esc(repoPreviewKindLabel(data)) + '</span>' +
        '<span class="file-preview-path" title="' + esc(data.path) + '">' + esc(data.path) + '</span>' +
        '<span class="file-preview-sub muted small">' + esc(data.size_text) + (chips ? ' · ' + chips : '') + '</span>' +
        '<span class="file-preview-actions">' +
          '<a class="btn btn-sm btn-subtle" href="' + previewUrl + '" target="_blank" rel="noopener">独立预览</a>' +
          '<a class="btn btn-sm btn-subtle" href="' + downloadUrl + '">' + ico('download') + ' 下载</a>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-file-link" data-name="' + esc(repoName) +
            '" data-path="' + esc(data.path) + '">' + ico('copy') + ' 复制文件链接</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-file-svn" data-name="' + esc(repoName) +
            '" data-path="' + esc(data.path) + '">复制 SVN 地址</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-file-copy" data-path="' + esc(data.path) + '">复制路径</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-file-close" aria-label="关闭预览">关闭</button>' +
        '</span>' +
      '</div>' +
      '<div class="file-preview-body is-' + esc(kind) + '">' + body + '</div>';
  }

  async function loadRepoTab(name, tab, token) {
    const seq = ++repoSeq;
    const route = parseRoute();
    state.repoSeq = seq;
    state.repoPreview = null;
    const panel = document.getElementById('repo-tab-panel');
    if (!panel) return;
    const repo = (state.repoDetail && state.repoDetail.repo) || {};
    const rootRead = repo.root_read !== false;
    if (!rootRead && (tab === 'overview' || tab === 'history')) {
      panel.innerHTML = '<section class="panel"><div class="panel-body">' +
        '<div class="callout callout-info">' + ico('lock') +
        '<div><strong>你只有该仓库部分目录的权限</strong>' +
        '<p>整库提交历史与差异不可见；请使用仓库地址下方的子路径检出命令，' +
        '或在「个人中心 → 我的权限」里查看自己的生效路径。</p></div></div></div></section>';
      return;
    }
    if (!isAdminPlus() && (tab === 'access' || tab === 'hooks' || tab === 'ops')) {
      panel.innerHTML = '<section class="panel"><div class="panel-body">' +
        '<div class="callout callout-warn">' + ico('shield') +
        '<div>该功能仅管理员可用。</div></div></div></section>';
      return;
    }
    panel.innerHTML = skeletonTable(4);
    try {
      if (tab === 'overview') {
        const data = await api('/repos/' + enc(name) + '/log?limit=120&offset=0');
        if (token !== routeToken || seq !== state.repoSeq) return;
        panel.innerHTML = repoOverviewTabHTML(name, state.repoDetail ? state.repoDetail.repo : {}, data);
        if (can('create')) { const card = document.createElement('div');
          card.innerHTML = repoQuotaCardHTML(name, state.repoDetail ? state.repoDetail.repo : {});
          const host = document.querySelector('#repo-tab-panel');
          if (host) host.appendChild(card.firstChild);
          loadRepoQuotaLine(name);
        }
        bindChartTooltip(document.getElementById('repo-chart-wrap'));
      } else if (tab === 'history') {
        state.repoHistory = {
          q: String(route.query.get('hq') || '').trim(),
          page: clampInt(route.query.get('hpage'), 1, 9999, 1),
        };
        panel.innerHTML = historyTabHTML(name, state.repoHistory.q);
        bindHistorySearch(name);
        await loadHistoryResults(name, token, seq);
      } else if (tab === 'files') {
        await renderRepoFiles(name, route.repoPath || '/', panel, token, seq);
        if (token === routeToken && seq === state.repoSeq && route.filePath) {
          await openRepoFile(route.filePath);
        }
      } else if (tab === 'access') {
        const data = await api('/repos/' + enc(name) + '/access');
        if (token !== routeToken || seq !== state.repoSeq) return;
        const users = await ensureUsers().catch(() => []);
        if (token !== routeToken || seq !== state.repoSeq) return;
        state.repoAccess = { name: name, sections: data.sections || {} };
        const explain = (state.repoDetail && state.repoDetail.repo && state.repoDetail.repo.explain) || null;
        panel.innerHTML = accessTabHTML(name, state.repoAccess.sections, users, explain);
        bindAccessForm(name);
      } else if (tab === 'hooks') {
        const data = await api('/repos/' + enc(name) + '/hooks');
        if (token !== routeToken || seq !== state.repoSeq) return;
        state.repoHooks = { name: name, items: Array.isArray(data.items) ? data.items : [], selected: '' };
        panel.innerHTML = hooksTabHTML(name, state.repoHooks.items);
      } else if (tab === 'ops') {
        panel.innerHTML = opsTabHTML(name);
        await loadOpsBackups(token, seq);
      }
    } catch (err) {
      if (token !== routeToken || seq !== state.repoSeq) return;
      panel.innerHTML = '<section class="panel"><div class="panel-body">' + inlineError(err) + '</div></section>';
    }
  }

  function switchRepoTab(tab) {
    const route = parseRoute();
    if (!route.repoName || !REPO_TABS[tab]) return;
    const params = { tab: tab };
    // 从「文件(子目录)」切到别的 tab 再回来时保留目录（旧实现会丢 path= 回根目录）
    if (tab === 'files' && state.repoFiles && state.repoFiles.name === route.repoName) {
      const lastPath = String(state.repoFiles.path || '/');
      if (lastPath && lastPath !== '/') params.path = lastPath;
    }
    replaceHash(hashFor('repos/' + encodeURIComponent(route.repoName), params));
    $$('.repo-tab').forEach((button) => {
      const active = button.dataset.tab === tab;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    const panel = document.getElementById('repo-tab-panel');
    if (panel) panel.setAttribute('aria-labelledby', 'tab-' + tab);
    loadRepoTab(route.repoName, tab, routeToken);
  }

  /* ------------------------------------------------------ 详情 · 概览 tab -- */
  function localDayKey(value) {
    const date = value ? new Date(value) : new Date();
    if (Number.isNaN(date.getTime())) return '';
    const pad = (n) => String(n).padStart(2, '0');
    return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' + pad(date.getDate());
  }

  function buildDaySeries(days, entries) {
    const keys = [];
    const now = new Date();
    for (let index = days - 1; index >= 0; index -= 1) {
      keys.push(localDayKey(new Date(now.getFullYear(), now.getMonth(), now.getDate() - index)));
    }
    const counts = {};
    keys.forEach((key) => { counts[key] = 0; });
    (entries || []).forEach((entry) => {
      const key = localDayKey(entry.date);
      if (Object.prototype.hasOwnProperty.call(counts, key)) counts[key] += 1;
    });
    return keys.map((key) => ({ date: key, commits: counts[key] }));
  }

  // valueHtml 是调用点已组装好的 HTML（动态值由调用点 esc）；hint 默认按纯文本
  // 转义——质量周报曾把 <span class="badge"> 塞进 hint，徽标被当文字显示。
  // 确需在 hint 内放徽标的调用点必须显式传 hintHtml=true（逐调用点白名单），
  // 且其中的动态值仍要自行 esc；默认路径不允许任何 HTML 穿过。
  function metricCard(label, valueHtml, icon, hint, hintHtml) {
    return '<div class="metric-card"><div class="metric-top"><span class="metric-label">' + esc(label) + '</span>' +
      '<span class="stat-icon">' + ico(icon) + '</span></div>' +
      '<div class="metric-value">' + valueHtml + '</div>' +
      '<div class="metric-hint">' +
        (hintHtml === true ? String(hint || '') : esc(hint || '')) + '</div></div>';
  }

  function repoQuotaCardHTML(name, repo) {
  if (!can('create')) return '';
  return '<section class="panel callout-card">' +
    '<div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">容量配额</h2>' +
      '<span class="panel-sub" id="repo-quota-sub">用于容量预警（>=80% 提醒、>=95% 告警）</span></div>' +
      '<div class="panel-tools"><button type="button" class="btn btn-sm btn-subtle" ' +
        'data-act="repo-quota-edit" data-name="' + esc(name) + '">设置配额</button>' +
        '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-template-drift" ' +
          'data-name="' + esc(name) + '">模板一致性</button></div></div>' +
    '<div class="panel-body"><p class="small" id="repo-quota-line">加载中…</p></div></section>';
}

async function repoQuotaEditModal(name) {
  let info;
  try {
    info = await api('/repos/' + enc(name) + '/quota');
  } catch (err) {
    toast(failMessage(err), 'error');
    return;
  }
  const currentGb = info.quota ? (info.quota / (1024 ** 3)) : 0;
  openFormModal({
    title: '设置仓库容量配额',
    subtitle: '当前占用 ' + (info.size_text || '—') + (info.quota
      ? '（已用 ' + Math.round((info.size || 0) * 100 / info.quota) + '%）' : '（未设置）'),
    submitText: '保存配额',
    body:
      '<div class="field"><label class="field-label" for="quota-gb">配额（GB，0 = 取消配额）</label>' +
        '<input id="quota-gb" class="input" type="number" min="0" step="1" value="' +
        esc(currentGb ? Math.round(currentGb) : 0) + '"></div>' +
      '<p class="hint">达到 80% 记 warning、95% 记 danger，进入系统健康告警。</p>',
    onSubmit: async function (ctx) {
      const gb = Number((ctx.form.querySelector('#quota-gb') || {}).value || 0);
      if (!Number.isFinite(gb) || gb < 0) throw new Error('配额必须是非负数字');
      await api('/repos/' + enc(name) + '/quota', {
        method: 'PUT', body: { bytes: Math.round(gb * 1024 ** 3) },
      });
      toast(gb > 0 ? '配额已保存' : '配额已取消', 'success');
      closeModal(true);
      onRoute();
    },
  });
}

function openTemplateDrift(name) {
  api('/templates').then(function (data) {
    const templates = (data.items || []);
    if (!templates.length) {
      toast('没有找到模板目录（TEMPLATE_DIRS 为空或不存在）', 'error');
      return;
    }
    openFormModal({
      title: '模板一致性检查',
      subtitle: '对比仓库顶层目录与模板目录：找出缺失项和多余项（只读）',
      submitText: '开始检查',
      keepOpen: true,
      body:
        '<div class="field"><label class="field-label" for="drift-template">模板</label>' +
          '<select id="drift-template" class="input">' + templates.map(function (item) {
            return '<option value="' + esc(item.name) + '">' + esc(item.name) +
              '（' + esc(item.entries) + ' 项）</option>';
          }).join('') + '</select></div>' +
        '<div id="drift-result" class="callout" hidden></div>',
      onSubmit: async function (ctx) {
        const template = String((ctx.form.querySelector('#drift-template') || {}).value || '');
        const data = await api('/templates/' + enc(template) + '/drift?repo=' + encodeURIComponent(name));
        const box = ctx.form.querySelector('#drift-result');
        if (!box) return;
        const missing = data.missing || [];
        const extra = data.extra || [];
        box.hidden = false;
        box.className = 'callout ' + (missing.length ? 'callout-warn' : 'callout-ok');
        box.innerHTML = '<strong>一致度 ' + esc(data.score) + '%</strong>' +
          '<p class="small">模板「' + esc(data.template) + '」：' + missing.length + ' 项缺失、' +
          extra.length + ' 项多余</p>' +
          (missing.length ? '<p class="small">缺失：' + esc(missing.slice(0, 20).join('、')) +
            (missing.length > 20 ? '…' : '') + '</p>' : '') +
          (extra.length ? '<p class="small">多余：' + esc(extra.slice(0, 20).join('、')) +
            (extra.length > 20 ? '…' : '') + '</p>' : '');
      },
    });
  }).catch(function (err) { toast(failMessage(err), 'error'); });
}

async function loadRepoQuotaLine(name) {
  const line = document.getElementById('repo-quota-line');
  if (!line) return;
  try {
    const info = await api('/repos/' + enc(name) + '/quota');
    line.textContent = info.quota
      ? '已用 ' + (info.size_text || '—') + ' / 配额 ' + (info.quota_text || '—') +
        '（' + Math.round((info.size || 0) * 100 / info.quota) + '%）' +
        (info.updated_at ? ' · 更新于 ' + fmtDateTime(info.updated_at) : '')
      : '未设置配额；当前占用 ' + (info.size_text || '—');
  } catch (err) {
    line.textContent = failMessage(err);
  }
}

function repoOverviewTabHTML(name, repo, log) {
    setTimeout(function () { loadRepoTagsPanel(name); }, 0);
    const entries = log && Array.isArray(log.items) ? log.items : [];
    const series = buildDaySeries(30, entries);
    const recentTotal = series.reduce(function (sum, item) { return sum + (Number(item.commits) || 0); }, 0);
    const chartHTML = recentTotal
      ? '<div class="chart-wrap" id="repo-chart-wrap">' +
          '<div id="repo-chart-svg">' + activityChartSVG(series) + '</div>' +
          '<div class="chart-tip" hidden></div>' +
        '</div>'
      : emptyState({ icon: 'commit', title: '最近 30 天没有提交记录', desc: '从模板创建的仓库，历史时间可能早于统计窗口。' });
    return '<div id="repo-tags-panel"></div>' +
      '<div class="metric-grid">' +
      metricCard('版本数', 'r' + esc(repo.revision || 0), 'commit', '全部提交累计') +
      metricCard('仓库大小', esc(repo.size_text || humanSize(repo.size_bytes)), 'disk', '磁盘占用') +
      metricCard('最后提交', esc(fmtDateTime(repo.last_changed)), 'clock', esc(repo.last_author || '未知作者')) +
      metricCard('UUID', '<span class="mono">' + esc(repo.uuid || '—') + '</span>', 'tag', '仓库唯一标识') +
    '</div>' +
    '<section class="panel">' + panelHead('近 30 天提交', '该仓库每日提交次数', '') +
      '<div class="panel-body chart-body">' + chartHTML + '</div></section>' +
    '<section class="panel">' + panelHead('最近提交', '最新 10 条提交', '<button type="button" class="panel-link" data-act="repo-tab" data-tab="history">全部历史 ' + ico('chevron-right') + '</button>') +
      '<div class="panel-body flush">' + commitListHTML(entries.slice(0, 10), name) + '</div></section>';
  }

  /* ------------------------------------------------------ 详情 · 历史 tab -- */
  function pathsTableHTML(repoName, paths, revision) {
    const diffBase = API_ROOT + '/repos/' + encodeURIComponent(repoName) +
      '/commits/' + encodeURIComponent(revision) + '/file-diff?path=';
    return '<div class="table-wrap"><table class="data path-table"><thead><tr><th scope="col">变更</th><th scope="col">路径</th><th scope="col">类型</th></tr></thead><tbody>' +
      paths.map((item) => '<tr><td class="path-action">' + changeBadge(item.action) + '</td>' +
        '<td class="path-name"><a class="path-link" target="_blank" rel="noopener" href="' +
          diffBase + encodeURIComponent(item.path) + '" title="新页面查看与上一版本的差异">' +
          esc(item.path) + '</a>' +
          (revision ? ' <button type="button" class="path-copy" data-act="copy-svn" data-repo="' + esc(repoName) +
            '" data-path="' + esc(item.path) + '" title="复制该路径的 SVN 地址">' + ico('copy') + '</button>' : '') +
        '</td>' +
        '<td class="path-kind">' + esc(pathKindLabel(item.kind)) +
          (item.copyfrom ? ' <span class="muted">← ' + esc(item.copyfrom) + '</span>' : '') + '</td></tr>').join('') +
      '</tbody></table></div>';
  }

  function commitListHTML(entries, repoName) {
    const rows = Array.isArray(entries) ? entries : [];
    if (!rows.length) {
      return emptyState({ icon: 'commit', title: '暂无提交记录', desc: '该仓库还没有提交，或没有匹配当前搜索条件的提交。' });
    }
    return '<div class="commit-list">' + rows.map((entry) => {
      const paths = Array.isArray(entry.paths) ? entry.paths : [];
      const message = String(entry.message || '').trim();
      // 低信息徽标由后端 /log 附带的 quality 字段驱动；只加一个 span，不改动原有结构。
      const quality = entry.quality || null;
      const lowBadge = quality && quality.level === 'low'
        ? '<span class="badge badge-warn commit-quality-badge" title="命中问题：' +
            esc((Array.isArray(quality.reasons) ? quality.reasons : []).join('、') || '低信息') +
          '">低信息</span>'
        : '';
      return '<article class="commit">' +
        '<header class="commit-head">' +
          '<span class="rev-chip">r' + esc(entry.revision || 0) + '</span>' +
          '<div class="commit-meta"><span class="commit-author">' + ico('users') + esc(entry.author || '—') + '</span>' +
            '<time class="commit-time" datetime="' + esc(entry.date || '') + '">' + esc(fmtDateTime(entry.date)) + '</time></div>' +
          (paths.length ? '<button type="button" class="commit-toggle" data-act="commit-toggle" aria-expanded="false">' +
            '<span class="commit-path-count">' + esc(paths.length) + ' 个变更路径</span>' + ico('chevron-down') + '</button>' : '') +
        '</header>' +
        '<p class="commit-msg">' + (message ? esc(message) : '<span class="muted">（无提交信息）</span>') + '</p>' +
        (lowBadge ? '<p class="commit-quality-line">' + lowBadge + '</p>' : '') +
        (message.length > 160 ? '<button type="button" class="commit-msg-toggle" data-act="commit-msg-toggle" aria-expanded="false">展开全文</button>' : '') +
        (paths.length ? '<div class="commit-paths" hidden>' + pathsTableHTML(repoName, paths, entry.revision) + '</div>' : '') +
      '</article>';
    }).join('') + '</div>';
  }

  function historyTabHTML(name, query) {
    return '<section class="panel">' +
      panelHead('提交历史', '<span id="history-count"></span>',
        '<form id="history-search-form" class="list-search" role="search" autocomplete="off">' + ico('search') +
          '<input id="history-search" class="input search-input" type="search" value="' + esc(query || '') + '" ' +
            'placeholder="搜索提交信息 / 作者 / 路径…" aria-label="搜索提交历史" spellcheck="false">' +
          '<button type="submit" class="btn btn-sm">搜索</button>' +
        '</form>') +
      '<div class="panel-body" id="history-results">' + skeletonTable(4) + '</div>' +
    '</section>';
  }

  function historyHash(name, view) {
    return hashFor('repos/' + encodeURIComponent(name), {
      tab: 'history',
      hq: view.q,
      hpage: view.page > 1 ? view.page : '',
    });
  }

  function bindHistorySearch(name) {
    const form = document.getElementById('history-search-form');
    const input = document.getElementById('history-search');
    if (!form || !input) return;
    const apply = () => {
      const value = input.value.trim();
      if (state.repoHistory.q === value && state.repoHistory.page === 1) return;
      state.repoHistory = { q: value, page: 1 };
      replaceHash(historyHash(name, state.repoHistory));
      loadHistoryResults(name, routeToken, state.repoSeq);
    };
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      window.clearTimeout(historyTimer);
      apply();
    });
    input.addEventListener('input', () => {
      window.clearTimeout(historyTimer);
      historyTimer = window.setTimeout(apply, 420);
    });
  }

  async function loadHistoryResults(name, token, seq) {
    const box = document.getElementById('history-results');
    if (!box) return;
    const view = state.repoHistory;
    box.innerHTML = skeletonTable(3);
    try {
      const data = await api('/repos/' + enc(name) + '/log?limit=' + HISTORY_PAGE_SIZE +
        '&offset=' + ((view.page - 1) * HISTORY_PAGE_SIZE) +
        (view.q ? '&q=' + encodeURIComponent(view.q) : ''));
      if (token !== routeToken || seq !== state.repoSeq) return;
      const total = Number(data.total) || 0;
      state.historyPages = Math.max(1, Math.ceil(total / HISTORY_PAGE_SIZE));
      if (view.page > state.historyPages && total > 0) {
        view.page = state.historyPages;
        replaceHash(historyHash(name, view));
        return loadHistoryResults(name, token, seq);
      }
      const entries = Array.isArray(data.items) ? data.items : [];
      box.innerHTML = commitListHTML(entries, name) +
        (total ? paginationHTML({ page: view.page, pages: state.historyPages, total: total, act: 'history-page' }) : '');
      const count = document.getElementById('history-count');
      if (count) {
        count.textContent = '已加载 ' + total + ' 条 · 第 ' + view.page + ' / ' + state.historyPages + ' 页' +
          (view.q ? ' · 关键字「' + view.q + '」' : '');
      }
    } catch (err) {
      if (token !== routeToken || seq !== state.repoSeq) return;
      box.innerHTML = inlineError(err);
    }
  }

  function gotoHistoryPage(name, page) {
    const pages = state.historyPages || 1;
    state.repoHistory.page = Math.max(1, Math.min(pages, page));
    replaceHash(historyHash(name, state.repoHistory));
    loadHistoryResults(name, routeToken, state.repoSeq);
  }

  /* ------------------------------------------------------ 详情 · 权限 tab -- */
  function renderAuthzText(sections) {
    const secs = sections || {};
    const order = Object.keys(secs).sort((a, b) => (a === '/' ? -1 : b === '/' ? 1 : a.localeCompare(b)));
    if (!order.length) return '';
    return order.map((section) => {
      const rules = secs[section] || {};
      return '[' + section + ']\n' + Object.keys(rules).sort().map((who) => who + ' = ' + rules[who]).join('\n');
    }).join('\n\n') + '\n';
  }

  function accessRuleRows(sections) {
    const rows = [];
    const order = Object.keys(sections || {}).sort((a, b) => (a === '/' ? -1 : b === '/' ? 1 : a.localeCompare(b)));
    order.forEach((path) => {
      const rules = sections[path] || {};
      Object.keys(rules).sort().forEach((account) => {
        rows.push({ path: path, account: account, access: rules[account] });
      });
    });
    return rows;
  }

  function explainPanelHTML(explain) {
    if (!explain) return '';
    const sourceText = function (item) {
      if (item.source === 'user') return '直接授权';
      if (item.source === 'group') return '通过组授权';
      if (item.source === 'everyone') return '所有人规则 *';
      if (item.source === 'none') return '无规则';
      return '继承自 ' + esc(item.from || '/');
    };
    const tone = explain.verdict === 'full' ? 'callout-info' : (explain.verdict === 'partial' ? 'callout-warn' : 'callout-danger');
    const head = explain.verdict === 'full'
      ? '你在该仓库有完整访问权（根路径 ' + esc(explain.root_access) + '）'
      : (explain.verdict === 'partial'
        ? '你只有部分目录的访问权（根路径无权限）'
        : '你目前对该仓库没有任何权限：' + esc(explain.reason || ''));
    return '<div class="callout ' + tone + '" style="margin-bottom:14px">' + ico('lock') +
      '<div><strong>' + head + '</strong>' +
      (explain.missing_groups && explain.missing_groups.length
        ? '<p>仓库权限配置引用了不存在的组：' + esc(explain.missing_groups.map(function (g) { return '@' + g; }).join('、')) + '</p>'
        : '') +
      '<div class="table-wrap" style="margin-top:8px"><table class="data compact"><thead><tr>' +
        '<th scope="col">路径</th><th scope="col">生效权限</th><th scope="col">来源</th></tr></thead><tbody>' +
        (explain.paths || []).slice(0, 30).map(function (item) {
          return '<tr><td class="mono">' + esc(item.path) + '</td><td>' + accessBadge(item.effective) + '</td>' +
            '<td class="muted small">' + sourceText(item) + '</td></tr>';
        }).join('') +
      '</tbody></table></div></div></div>';
  }

  function accessTabHTML(name, sections, users, explain) {
    const editable = can('create');
    const rows = accessRuleRows(sections);
    const table = rows.length
      ? '<div class="table-wrap"><table class="data access-table"><thead><tr><th scope="col">路径</th><th scope="col">账户</th><th scope="col">权限</th>' +
          (editable ? '<th class="cell-actions">操作</th>' : '') + '</tr></thead><tbody>' +
        rows.map((row) => '<tr><td class="mono nowrap">' + esc(row.path) + '</td>' +
          '<td>' + (row.account === '*' ? '<span class="badge badge-muted">* 所有人</span>' :
            '<span class="user-inline"><span class="avatar sm">' + esc(avatarText(row.account)) + '</span>' + esc(row.account) + '</span>') + '</td>' +
          '<td>' + accessBadge(row.access) + '</td>' +
          (editable ? '<td class="cell-actions"><button type="button" class="btn btn-sm btn-danger" data-act="access-rule-del" ' +
            'data-name="' + esc(name) + '" data-path="' + esc(row.path) + '" data-account="' + esc(row.account) + '">删除</button></td>' : '') +
        '</tr>').join('') + '</tbody></table></div>'
      : emptyState({ icon: 'lock', title: '尚未配置授权规则', desc: '未显式配置时，仓库访问由 VisualSVN 默认策略决定。使用下方表单添加第一条规则。' });

    const referenced = rows.map(function (row) { return row.account; })
      .filter(function (account) { return String(account).charAt(0) === '@'; });
    const known = (state.groupsData || []).map(function (group) { return '@' + group.name; });
    const groupNames = Array.from(new Set(referenced.concat(known))).sort();
    const accountOptions = ['<option value="*"></option>']
      .concat((users || []).map(function (user) { return '<option value="' + esc(user) + '"></option>'; }))
      .concat(groupNames.map(function (group) { return '<option value="' + esc(group) + '"></option>'; }))
      .join('');

    const form = editable
      ? '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">添加 / 更新规则</h2>' +
          '<span class="panel-sub">同一路径与账户重复添加会覆盖原权限</span></div></div>' +
        '<div class="panel-body"><form id="access-rule-form" class="access-rule-form" autocomplete="off">' +
          '<div class="field"><label class="field-label" for="access-path">路径</label>' +
            '<input id="access-path" class="input mono" value="/" placeholder="/ 或 /trunk" spellcheck="false"></div>' +
          '<div class="field"><label class="field-label" for="access-account">账户或组</label>' +
            '<input id="access-account" class="input mono" list="access-account-options" ' +
              'placeholder="账户、* 或 @组" autocomplete="off" spellcheck="false">' +
            '<datalist id="access-account-options">' + accountOptions + '</datalist>' +
            '<p class="field-hint">支持个人账户、<code>*</code>（所有人）和 <code>@组</code>（模板中的部门组）。</p></div>' +
          '<div class="field"><label class="field-label" for="access-access">权限</label>' +
            '<select id="access-access" class="input"><option value="rw">读写 rw</option><option value="r">只读 r</option>' +
              '<option value="none">禁止 none</option></select></div>' +
          '<div class="form-submit"><button type="submit" class="btn btn-primary">' + ico('plus') + ' 保存规则</button></div>' +
        '</form></div></section>'
      : '';

    const advanced = editable
      ? '<details class="advanced-box"><summary>' + ico('edit') + ' 高级：直接编辑 authz 文本</summary>' +
          '<div class="advanced-body"><p class="authz-note">格式：<code>[路径]</code> 开头为一个节，每行 <code>账户 = 权限</code>；' +
            '权限支持 <code>r</code>（只读）、<code>rw</code>（读写）、<code>none</code>（禁止）。保存后立即写入该仓库的 VisualSVN-SvnAuthz.ini。</p>' +
          '<textarea id="authz-editor" class="code-editor authz-editor" spellcheck="false" aria-label="authz 文本">' + esc(renderAuthzText(sections)) + '</textarea>' +
          '<div class="authz-actions"><button type="button" class="btn btn-primary btn-sm" data-act="access-save" data-name="' + esc(name) + '">保存 authz 文本</button>' +
            '<button type="button" class="btn btn-subtle btn-sm" data-act="authz-reset" data-name="' + esc(name) + '">还原修改</button></div></div></details>'
      : '';

    return '<div class="callout callout-info">' + ico('info') +
        '<div><strong>修改立即生效，无需重启服务</strong><p>规则写入该仓库的授权配置文件，VisualSVN 会即时读取。' +
        (editable ? '' : ' 当前角色无修改权限，仅可查看。') + '</p></div></div>' +
      explainPanelHTML(explain) +
      '<section class="panel">' + panelHead('授权规则矩阵', rows.length + ' 条规则',
        '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-subscribe" data-name="' + esc(name) + '">订阅权限变更</button>' +
        '<button type="button" class="btn btn-sm btn-subtle" data-act="request-apply" data-name="' + esc(name) + '" data-path="/">申请权限</button>' +
        (editable ? '<button type="button" class="btn btn-sm btn-subtle" data-act="explain-user" data-name="' + esc(name) + '">解释某账户权限</button>' : '') +
        (editable ? '<button type="button" class="btn btn-sm btn-subtle" data-act="authz-history" data-name="' + esc(name) + '">变更历史</button>' : '')) +
        '<div class="panel-body flush" id="access-rules">' + table + '</div></section>' +
      form + advanced;
  }

  async function showAuthzHistoryDrawer(name) {
    const seq = ++drawerSeq;
    openDrawer({ title: name, subtitle: '权限变更历史', icon: 'clock', body: drawerLoading('正在加载变更历史…') });
    let data = null;
    try {
      data = await api('/repos/' + enc(name) + '/authz/history');
    } catch (err) {
      const body = drawerBody();
      if (body) body.innerHTML = inlineError(err);
      return;
    }
    if (seq !== drawerSeq) return;
    const body = drawerBody();
    if (!body) return;
    const versions = Array.isArray(data.versions) ? data.versions : [];
    if (!versions.length) {
      body.innerHTML = emptyState({ icon: 'archive', title: '还没有历史版本', desc: '此后的每次权限修改都会记录在这里，可一键恢复。' });
      return;
    }
    body.innerHTML = '<p class="drawer-note">每次权限修改前的版本都会保留（最多 50 个）。恢复会先记录当前版本，因此可以再恢复回来。</p>' +
      versions.map(function (item) {
        const diff = (item.added.length ? '<div class="perm-diff"><span class="diff-add">+' + item.added.length + '</span> ' +
            esc(item.added.join('；')) + '</div>' : '') +
          (item.removed.length ? '<div class="perm-diff"><span class="diff-del">-' + item.removed.length + '</span> ' +
            esc(item.removed.join('；')) + '</div>' : '');
        return '<div class="perm-version">' +
          '<div class="perm-version-head"><span class="mono">#' + esc(item.id) + '</span><span>' + esc(fmtDateTime(item.created_at)) +
            '</span><span class="muted">' + esc(item.actor || '—') + '</span>' +
            '<button type="button" class="btn btn-sm btn-subtle" data-act="authz-restore" data-name="' + esc(name) +
              '" data-version="' + esc(item.id) + '">恢复此版本</button></div>' +
          (diff ? '<div class="perm-version-diff">' + diff + '</div>' : '<p class="muted small">该版本与当前一致或差异为空。</p>') +
        '</div>';
      }).join('');
  }

  function bindAccessForm(name) {
    const form = document.getElementById('access-rule-form');
    if (!form) return;
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const submit = form.querySelector('button[type="submit"]');
      if (submit.disabled) return;
      let path = String(form.querySelector('#access-path').value || '').trim() || '/';
      if (!path.startsWith('/')) path = '/' + path;
      let account = String(form.querySelector('#access-account').value || '').trim();
      const access = form.querySelector('#access-access').value;
      if (account.charAt(0) === '@') account = '@' + account.slice(1).trim();
      if (!account || account === '@') {
        toast('请填写账户、* 或 @组', 'error');
        return;
      }
      setBusy(submit, true, '保存中…');
      try {
        await api('/repos/' + enc(name) + '/access/rules', { method: 'POST', body: { path: path, account: account, access: access } });
        toast('授权规则已保存，立即生效', 'success');
        await loadRepoTab(name, 'access', routeToken);
      } catch (err) {
        toast(failMessage(err), 'error');
        setBusy(submit, false);
      }
    });
  }

  function confirmDeleteAccessRule(name, path, account) {
    openConfirmModal({
      title: '删除授权规则',
      danger: true,
      message: '<p>确定删除路径 <code class="mono">' + esc(path) + '</code> 上账户 <strong>' + esc(account) + '</strong> 的规则吗？</p>' +
        '<p class="muted small">删除后该账户将回退到父路径或 <code>*</code> 的权限。修改立即生效，无需重启服务。</p>',
      confirmText: '删除规则',
      async onConfirm() {
        await api('/repos/' + enc(name) + '/access/rules', { method: 'DELETE', body: { path: path, account: account } });
        toast('授权规则已删除，立即生效', 'success');
        await loadRepoTab(name, 'access', routeToken);
      },
    });
  }

  async function saveAuthzText(name, button) {
    const editor = document.getElementById('authz-editor');
    if (!editor) return;
    const rules = editor.value;
    if (!rules.trim()) {
      toast('授权规则不能为空；如需清空，请保留至少一个 [路径] 节。', 'error');
      return;
    }
    setBusy(button, true, '保存中…');
    try {
      await api('/repos/' + enc(name) + '/access', { method: 'PUT', body: { rules: rules } });
      toast('授权规则已保存并立即生效', 'success');
      await loadRepoTab(name, 'access', routeToken);
    } catch (err) {
      toast(failMessage(err), 'error');
      setBusy(button, false);
    }
  }

  function resetAuthzEditor() {
    const editor = document.getElementById('authz-editor');
    if (!editor || !state.repoAccess) return;
    editor.value = renderAuthzText(state.repoAccess.sections);
    toast('已还原为服务器上的授权规则', 'info');
  }

  /* ------------------------------------------------------ 详情 · 钩子 tab -- */
  function hookListHTML(name, items) {
    const editable = isSuperadmin();
    return '<div class="hook-list">' + (items || []).map((hook) =>
      '<div class="hook-row' + (hook.enabled ? ' is-enabled' : '') + '">' +
        '<span class="hook-status-dot" aria-hidden="true"></span>' +
        '<div class="hook-main"><span class="hook-name mono">' + esc(hook.name) + '</span>' +
          '<span class="hook-hint">' + esc(HOOK_HINTS[hook.name] || '') + '</span></div>' +
        '<span class="hook-file mono">' + (hook.enabled ? esc(hook.file || '') : '<span class="muted">未启用</span>') + '</span>' +
        '<span class="badge ' + (hook.enabled ? 'badge-ok' : 'badge-muted') + '">' + (hook.enabled ? '已启用' : '未启用') + '</span>' +
        '<button type="button" class="btn btn-sm ' + (hook.enabled ? 'btn-subtle' : 'btn-ghost') + '" data-act="hook-select" ' +
          'data-name="' + esc(name) + '" data-hook="' + esc(hook.name) + '">' +
          (editable ? (hook.enabled ? '编辑' : '启用 / 编辑') : '查看') + '</button>' +
      '</div>'
    ).join('') + '</div>';
  }

  function hooksTabHTML(name, items) {
    const editable = isSuperadmin();
    return '<div class="callout callout-danger">' + ico('alert') +
        '<div><strong>安全警告：钩子脚本会在服务器上以提交者上下文执行</strong><p>钩子可以访问服务器文件系统与网络，错误的脚本会导致提交失败甚至数据风险。' +
        '只有超级管理员可以修改；' + (editable ? '请只粘贴可信内容。' : '当前角色为只读视图。') + '</p></div></div>' +
      '<section class="panel">' + panelHead('钩子状态', '共 9 个钩子 · 每个钩子最多启用一个实现文件', '') +
        '<div class="panel-body flush" id="hooks-list">' + hookListHTML(name, items) + '</div></section>' +
      '<div id="hook-editor"></div>';
  }

  function hookEditorHTML(name, hook) {
    const editable = isSuperadmin();
    return '<section class="panel hook-editor"><div class="panel-head">' +
        '<div class="panel-head-main"><h2 class="panel-title mono">' + esc(hook.name) + '</h2>' +
          '<span class="panel-sub">' + esc(hook.file || '尚未创建实现文件') + '</span></div>' +
        '<div class="panel-tools"><span class="badge ' + (hook.enabled ? 'badge-ok' : 'badge-muted') + '">' +
          (hook.enabled ? '已启用' : '未启用') + '</span></div></div>' +
      '<div class="panel-body">' +
        '<div class="callout callout-danger">' + ico('alert') + '<div><strong>脚本会以提交者上下文在服务器上执行</strong>' +
          '<p>保存后立即写入 <code>hooks/' + esc(hook.name) + '.bat</code> 并生效。取消勾选「启用」会禁用并移除当前实现文件。</p></div></div>' +
        '<textarea id="hook-content" class="code-editor hook-editor-area" spellcheck="false" aria-label="钩子脚本内容" ' +
          (editable ? '' : 'readonly') + '>' + esc(hook.content || '') + '</textarea>' +
        '<label class="check"><input type="checkbox" id="hook-enabled" ' + (hook.enabled ? 'checked' : '') + (editable ? '' : ' disabled') +
          '><span>启用该钩子（保存后写入 <code>hooks/' + esc(hook.name) + '.bat</code>）</span></label>' +
        '<div class="authz-actions">' +
          '<button type="button" class="btn btn-primary" data-act="hook-save" data-name="' + esc(name) + '" data-hook="' + esc(hook.name) + '"' +
            (editable ? '' : ' disabled') + '>保存钩子</button>' +
          '<button type="button" class="btn btn-subtle" data-act="hook-select" data-name="' + esc(name) + '" data-hook="' + esc(hook.name) + '">重新加载</button>' +
          '<span class="muted small">' + (editable ? '保存操作会记录审计日志。' : '只有超级管理员可以修改钩子，当前为只读视图。') + '</span>' +
        '</div>' +
      '</div></section>';
  }

  async function openHookEditor(name, hookName) {
    const box = document.getElementById('hook-editor');
    if (!box) return;
    box.innerHTML = '<section class="panel"><div class="panel-body">' + drawerLoading('正在读取钩子内容…') + '</div></section>';
    try {
      const data = await api('/repos/' + enc(name) + '/hooks/' + enc(hookName));
      if (!document.getElementById('hook-editor') || state.repoHooks.name !== name) return;
      state.repoHooks.selected = hookName;
      box.innerHTML = hookEditorHTML(name, data.hook || {});
      const hookArea = document.getElementById('hook-content');
      const hookToggle = document.getElementById('hook-enabled');
      if (hookArea && hookToggle) {
        hookArea.addEventListener('input', function () {
          if (!hookToggle.checked && hookArea.value.trim()) {
            hookToggle.checked = true;
            toast('内容不为空，已自动勾选「启用」，保存后立即生效', 'info', 4000);
          }
        });
      }
      try { box.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch (err) { /* ignore */ }
    } catch (err) {
      if (!document.getElementById('hook-editor')) return;
      box.innerHTML = '<section class="panel"><div class="panel-body">' + inlineError(err) + '</div></section>';
    }
  }

  async function refreshHooksList(name) {
    const data = await api('/repos/' + enc(name) + '/hooks');
    if (state.repoHooks.name !== name) return;
    state.repoHooks.items = Array.isArray(data.items) ? data.items : [];
    const list = document.getElementById('hooks-list');
    if (list) list.innerHTML = hookListHTML(name, state.repoHooks.items);
  }

  async function saveHook(name, hookName, button) {
    const area = document.getElementById('hook-content');
    const enabledInput = document.getElementById('hook-enabled');
    if (!area) return;
    if (enabledInput && !enabledInput.checked && area.value.trim()) {
      enabledInput.checked = true;
      toast('内容不为空，已自动启用该钩子', 'info', 4000);
    }
    setBusy(button, true, '保存中…');
    try {
      await api('/repos/' + enc(name) + '/hooks/' + enc(hookName), {
        method: 'PUT',
        body: { content: area.value, enabled: Boolean(enabledInput && enabledInput.checked) },
      });
      toast('钩子「' + hookName + '」已保存', 'success');
      await refreshHooksList(name);
      const data = await api('/repos/' + enc(name) + '/hooks/' + enc(hookName));
      const box = document.getElementById('hook-editor');
      if (box && state.repoHooks.name === name) box.innerHTML = hookEditorHTML(name, data.hook || {});
    } catch (err) {
      toast(failMessage(err), 'error');
      setBusy(button, false);
    }
  }

  /* ------------------------------------------------------ 详情 · 运维 tab -- */
  function backupTableHTML(items) {
    const rows = Array.isArray(items) ? items : [];
    if (!rows.length) {
      return emptyState({ icon: 'archive', title: '暂无备份', desc: '为该仓库创建 hotcopy 或 dump 备份后，会显示在这里。' });
    }
    const superadmin = isSuperadmin();
    return '<div class="table-wrap"><table class="data compact"><thead><tr>' +
      '<th scope="col">备份 ID</th><th scope="col">仓库</th><th scope="col">类型</th><th class="num">大小</th><th scope="col">创建时间</th><th scope="col">创建人</th><th scope="col">状态</th>' +
      (superadmin ? '<th class="cell-actions">操作</th>' : '') +
      '</tr></thead><tbody>' + rows.map((item) =>
        '<tr><td class="mono nowrap">' + esc(item.id) + '</td><td class="mono">' + esc(item.repo) + '</td>' +
        '<td><span class="badge badge-info">' + esc(item.kind) + '</span></td>' +
        '<td class="num nowrap">' + esc(item.size_text || humanSize(item.size_bytes)) + '</td>' +
        '<td class="nowrap">' + esc(fmtDateTime(item.created_at)) + '</td>' +
        '<td>' + esc(item.created_by || '—') + '</td>' +
        '<td>' + (item.available !== false ? '<span class="badge badge-ok">可用</span>' : '<span class="badge badge-danger">缺失</span>') + '</td>' +
        (superadmin ? '<td class="cell-actions"><button type="button" class="btn btn-sm btn-danger" data-act="backup-delete" data-id="' + esc(item.id) + '">删除</button></td>' : '') +
      '</tr>').join('') + '</tbody></table></div>';
  }

  function opsTabHTML(name) {
    const admin = isAdminPlus();
    const superadmin = isSuperadmin();
    const verifyPanel = '<section class="panel">' +
      panelHead('完整性校验', 'svnadmin verify · 只读检查', '') +
      '<div class="panel-body">' +
        '<p class="section-desc">扫描仓库的仓库结构，检查是否存在损坏。校验不会修改数据，大型仓库可能需要几十秒，请耐心等待。</p>' +
        (admin
          ? '<div class="ops-actions"><button type="button" class="btn btn-primary" data-act="repo-verify" data-name="' + esc(name) + '">' +
              ico('play') + ' 开始校验</button><span class="muted small">校验期间请勿关闭页面</span></div>'
          : '<p class="muted small">需要管理员或超级管理员权限。</p>') +
        '<div id="verify-result" class="verify-result"></div>' +
      '</div></section>';
    const canBackup = superadmin || admin;
    const backupButtons = canBackup
      ? '<div class="ops-actions">' +
          '<button type="button" class="btn" data-act="backup-create" data-name="' + esc(name) + '" data-kind="hotcopy">' + ico('archive') + ' 创建 hotcopy 备份</button>' +
          '<button type="button" class="btn" data-act="backup-create" data-name="' + esc(name) + '" data-kind="dump">' + ico('download') + ' 创建 dump 备份</button>' +
          (superadmin
            ? '<button type="button" class="btn btn-subtle" data-act="dump-job" data-name="' + esc(name) + '">' + ico('download') + ' 导出 dump</button>'
            : '') +
        '</div>'
      : '<p class="muted small">需要管理员权限。</p>';
    const backupPanel = '<section class="panel">' +
      panelHead('备份与导出', 'hotcopy 为完整副本，dump 为可移植转储', '') +
      '<div class="panel-body">' +
        '<div class="callout callout-info">' + ico('info') +
          '<div><strong>备份写入控制台备份目录</strong><p>hotcopy 备份体积与仓库接近；dump 生成单个转储文件，便于迁移。备份创建后可在下方列表中删除。</p></div></div>' +
        backupButtons +
      '</div>' +
      '<div id="ops-backups">' + (admin ? skeletonTable(2) : '<div class="panel-body"><p class="muted small">需要管理员权限才能查看备份列表。</p></div>') + '</div>' +
    '</section>';
    const notes = '<section class="panel"><div class="panel-body">' +
      '<div class="callout callout-warn">' + ico('alert') + '<div><strong>运维操作注意</strong>' +
        '<p>校验与备份只读取仓库数据；删除备份会从磁盘移除对应目录且不可恢复。所有操作都会写入审计日志。</p></div></div>' +
    '</div></section>';
    return verifyPanel + backupPanel + notes;
  }

  async function loadOpsBackups(token, seq) {
    const box = document.getElementById('ops-backups');
    if (!box || !isAdminPlus()) return;
    const result = await settle(api('/backups'));
    if (token !== routeToken || seq !== state.repoSeq || !document.getElementById('ops-backups')) return;
    box.innerHTML = result.ok ? backupTableHTML(result.data.items) : inlineError(result.error);
  }

  async function refreshOpsBackups() {
    const box = document.getElementById('ops-backups');
    if (!box) return;
    const result = await settle(api('/backups'));
    if (!document.getElementById('ops-backups')) return;
    box.innerHTML = result.ok ? backupTableHTML(result.data.items) : inlineError(result.error);
  }


  async function waitJob(jobId, onUpdate, timeoutMs) {
    const deadline = Date.now() + (timeoutMs || 15 * 60 * 1000);
    let last = null;
    while (Date.now() < deadline) {
      const data = await api('/jobs/' + enc(jobId));
      last = data.job || null;
      if (onUpdate) onUpdate(last);
      if (!last || last.status !== 'running') return last;
      await new Promise(function (resolve) { setTimeout(resolve, 900); });
    }
    return last;
  }

  async function runRepoVerify(name, button) {
    const box = document.getElementById('verify-result');
    if (!box) return;
    const started = Date.now();
    box.innerHTML = '<div class="verify-running"><span class="spinner"></span>' +
      '<span id="verify-status">正在提交校验任务…</span>' +
      '<p class="muted small">校验在后台执行，可以离开本页面，稍后回来看结果。</p></div>';
    setBusy(button, true, '校验中…');
    try {
      const data = await api('/repos/' + enc(name) + '/verify', { method: 'POST' });
      const jobId = data.job && data.job.id;
      if (!jobId) throw new Error('服务端没有返回任务编号');
      const job = await waitJob(jobId, function (current) {
        const status = document.getElementById('verify-status');
        if (!status || !current) return;
        const seconds = Math.floor((Date.now() - started) / 1000);
        status.textContent = '正在校验仓库完整性… 已用时 ' + seconds + ' 秒' +
          (current.progress ? '（' + current.progress + '%）' : '');
      });
      if (!job || job.status === 'error') {
        throw new Error((job && job.error) || '校验任务失败');
      }
      const result = job.result || {};
      box.innerHTML = '<div class="verify-head">' +
        (result.ok ? '<span class="badge badge-ok">校验通过</span>' : '<span class="badge badge-danger">校验失败</span>') +
        '<span class="muted small">耗时 ' + esc(result.seconds || 0) + ' 秒</span></div>' +
        (result.output
          ? '<pre class="code-block">' + esc(result.output) + '</pre>'
          : '<p class="muted small">svnadmin verify 没有输出：仓库结构正常。</p>');
      toast(result.ok ? '仓库完整性校验通过' : '仓库完整性校验发现问题', result.ok ? 'success' : 'error');
    } catch (err) {
      box.innerHTML = '<p class="muted small">校验失败：' + esc(failMessage(err)) + '</p>';
      toast(failMessage(err), 'error');
    } finally {
      setBusy(button, false);
    }
  }

  async function createBackup(name, kind, button) {
    setBusy(button, true, '备份中…');
    try {
      const data = await api('/backups', { method: 'POST', body: { repo: name, kind: kind } });
      const jobId = data.job && data.job.id;
      if (!jobId) throw new Error('服务端没有返回任务编号');
      toast('备份任务已提交，正在后台执行', 'info');
      const job = await waitJob(jobId, null);
      if (!job || job.status === 'error') throw new Error((job && job.error) || '备份失败');
      const record = job.result || {};
      toast('已创建 ' + kind + ' 备份' + (record.id ? '：' + record.id : ''), 'success');
      await refreshOpsBackups();
    } catch (err) {
      toast(failMessage(err), 'error');
    } finally {
      setBusy(button, false);
    }
  }

  function confirmDeleteBackup(backupId) {
    openConfirmModal({
      title: '删除备份',
      danger: true,
      message: '<p>确定删除备份 <code class="mono">' + esc(backupId) + '</code> 吗？</p>' +
        '<p class="muted small">备份目录会从磁盘永久移除，且不可恢复。该操作会记录审计日志。</p>',
      confirmText: '删除备份',
      async onConfirm() {
        await api('/backups/' + enc(backupId), { method: 'DELETE' });
        toast('备份已删除', 'success');
        await refreshOpsBackups();
      },
    });
  }

  /* ======================================================================
   * 区块 15：回收站
   * ==================================================================== */
  async function viewRecycle(token) {
    setView(loadingView('正在加载回收站…', { cards: false }));
    const data = await api('/recycle');
    if (token !== routeToken) return;
    const items = Array.isArray(data.items) ? data.items : [];
    const totalSize = items.reduce((sum, item) => sum + (Number(item.size_bytes) || 0), 0);
    const head = pageHead(
      '回收站',
      '已删除的仓库会保留在这里，可随时恢复；只有手动「彻底删除」才会释放磁盘空间。',
      refreshButton()
    );
    let body;
    if (!items.length) {
      body = emptyState({
        icon: 'recycle',
        title: '回收站是空的',
        desc: '删除的仓库会在这里保留，可随时恢复。删除操作不会立即销毁数据。',
      });
    } else {
      body = '<div class="summary-strip">' +
          '<span>' + ico('recycle') + ' 共 ' + items.length + ' 个已删除仓库</span>' +
          '<span class="muted">占用 ' + esc(humanSize(totalSize)) + '</span>' +
        '</div>' +
        '<div class="table-wrap"><table class="data"><thead><tr>' +
          '<th scope="col">仓库名称</th><th class="num">大小</th><th scope="col">删除时间</th><th scope="col">删除人</th><th scope="col">原因</th><th scope="col">可恢复性</th><th class="cell-actions">操作</th>' +
        '</tr></thead><tbody>' + items.map((item) => {
          const available = item.available !== false;
          const actions = can('delete')
            ? '<button type="button" class="btn btn-sm btn-primary" data-act="recycle-restore" data-id="' + esc(item.id) +
                '" data-name="' + esc(item.name) + '" data-size="' + esc(item.size_text || humanSize(item.size_bytes)) + '"' +
                (available ? '' : ' disabled') + '>恢复</button>' +
              '<button type="button" class="btn btn-sm btn-danger" data-act="recycle-purge" data-id="' + esc(item.id) +
                '" data-name="' + esc(item.name) + '" data-size="' + esc(item.size_text || humanSize(item.size_bytes)) + '">彻底删除</button>'
            : '<span class="muted small">仅超级管理员可操作</span>';
          return '<tr>' +
            '<td class="cell-name"><span class="repo-name">' + ico('recycle') + ' ' + esc(item.name) + '</span></td>' +
            '<td class="nowrap num">' + esc(item.size_text || humanSize(item.size_bytes)) + '</td>' +
            '<td class="nowrap">' + esc(fmtDateTime(item.deleted_at)) + '</td>' +
            '<td class="nowrap">' + esc(item.deleted_by || '—') + '</td>' +
            '<td><div class="cell-detail" title="' + esc(item.reason || '') + '">' + esc(item.reason || '—') + '</div></td>' +
            '<td>' + (available ? '<span class="badge badge-ok">可恢复</span>' : '<span class="badge badge-danger">文件缺失</span>') + '</td>' +
            '<td class="cell-actions">' + actions + '</td>' +
          '</tr>';
        }).join('') + '</tbody></table></div>' +
        '<div class="table-note">仓库会一直保留在回收站，直到你手动执行「彻底删除」。彻底删除要求输入仓库名确认，且数据不可恢复。</div>';
    }
    setView(head + '<section class="panel"><div class="panel-body flush">' + body + '</div></section>');
  }

  function confirmRestoreRecycle(item) {
    if (!item || !item.id) return;
    openConfirmModal({
      title: '恢复仓库',
      message: '<p>将仓库 <strong>' + esc(item.name) + '</strong>（' + esc(item.size) + '）恢复到 <code class="mono">' + esc(svnPath(item.name)) + '</code>？</p>' +
        '<p class="muted small">如果同名仓库已存在，恢复会失败。授权规则与钩子文件会随仓库目录一起恢复。</p>',
      confirmText: '恢复仓库',
      async onConfirm() {
        await api('/recycle/' + enc(item.id) + '/restore', { method: 'POST' });
        toast('仓库「' + item.name + '」已恢复', 'success');
        onRoute();
      },
    });
  }

  // 彻底删除是“高危复核”强制项：被拦截时只弹一个 toast，用户不知道去哪个页面
  // 批准、也不知道“没有可用复核人”时该加谁。这里换成带入口的说明弹窗，复用
  // 既有「高危复核」页与「管理员」页；复核通过后回回收站重试即可。
  function showHighriskGateHint(item, message) {
    openModal({
      title: '需要高危复核后才能执行',
      danger: true,
      body:
        '<div class="callout callout-warn">' + ico('shield') +
          '<div><strong>需管理员在「高危复核」中批准后重试</strong><p>' + esc(message) + '</p>' +
          '<p class="muted small">目标：' + esc(item && item.name || '') +
          '。复核通过后回到「回收站」再执行彻底删除。' +
          '若提示“没有可用复核人”，说明当前只有一名超级管理员，需先在「管理员」页添加第二名。</p></div></div>',
      footer:
        '<button type="button" class="btn btn-subtle" data-act="modal-close">知道了</button>' +
        '<button type="button" class="btn btn-subtle" data-act="highrisk-gate-admins">去管理员页添加复核人</button>' +
        '<button type="button" class="btn btn-primary" data-act="highrisk-gate-review">去高危复核页</button>',
    });
  }

  function openPurgeRecycleModal(item) {
    if (!item || !item.id) return;
    openModal({
      title: '彻底删除回收站项目',
      danger: true,
      body:
        '<div class="callout callout-danger">' + ico('alert') +
          '<div><strong>此操作不可恢复！</strong><p>仓库文件将从磁盘永久删除，无法再通过回收站找回。</p></div></div>' +
        '<dl class="confirm-list">' +
          '<dt>仓库名称</dt><dd class="mono">' + esc(item.name) + '</dd>' +
          '<dt>占用大小</dt><dd>' + esc(item.size) + '</dd>' +
          '<dt>回收站 ID</dt><dd class="mono">' + esc(item.id) + '</dd>' +
        '</dl>' +
        '<div class="field"><label class="field-label" for="purge-name">输入仓库名 <span class="mono">' + esc(item.name) + '</span> 以确认</label>' +
          '<input id="purge-name" class="input mono" autocomplete="off" spellcheck="false" placeholder="' + esc(item.name) + '">' +
          '<p class="field-hint">输入必须与仓库名完全一致。</p></div>' +
        '<label class="check"><input type="checkbox" id="purge-ack">' +
          '<span>我确认永久删除 <strong>' + esc(item.name) + '</strong>，并理解该操作不可恢复。</span></label>',
      footer:
        '<button type="button" class="btn btn-subtle" data-act="modal-close">取消</button>' +
        '<button type="button" class="btn btn-danger-solid" id="purge-confirm" disabled>彻底删除</button>',
      onMount(root) {
        const nameInput = root.querySelector('#purge-name');
        const checkbox = root.querySelector('#purge-ack');
        const button = root.querySelector('#purge-confirm');
        const sync = () => {
          button.disabled = !(checkbox.checked && nameInput.value.trim() === item.name);
        };
        nameInput.addEventListener('input', sync);
        checkbox.addEventListener('change', sync);
        button.addEventListener('click', async () => {
          if (button.disabled) return;
          setBusy(button, true, '正在删除…');
          try {
            await api('/recycle/' + enc(item.id), { method: 'DELETE' });
            closeModal(true);
            toast('已彻底删除「' + item.name + '」', 'success');
            onRoute();
          } catch (err) {
            const message = failMessage(err);
            if (/高危|复核/.test(message)) {
              closeModal(true);
              showHighriskGateHint(item, message);
            } else {
              toast(message, 'error');
              setBusy(button, false);
              sync();
            }
          }
        });
        sync();
      },
    });
  }

  function diffLineClass(line) {
    if (/^\+\+\+ |^--- |^Index: |^diff --git /.test(line)) return 'diff-file-line';
    if (line.indexOf('@@') === 0 || line.indexOf('## ') === 0 ||
        line.indexOf('Property changes on:') === 0) return 'diff-hunk';
    if (line.indexOf('\\ No newline') === 0 || line.indexOf('Cannot display:') === 0) return 'diff-note';
    if (line.charAt(0) === '+') return 'diff-ins';
    if (line.charAt(0) === '-') return 'diff-del';
    return '';
  }

  function diffLinesHTML(lines) {
    return lines.map(function (line) {
      const extra = diffLineClass(line);
      return '<span class="diff-line' + (extra ? ' ' + extra : '') + '">' +
        (line === '' ? '&#8203;' : esc(line)) + '</span>';
    }).join('');
  }

  function parseDiffFiles(text) {
    // SVN unified diff -> one entry per file. Index:/---/+++ become the group
    // header; the body keeps hunks and +/- lines (including a brand-new file's
    // entire content, which is all "+" lines).
    const lines = String(text || '').replace(/\r\n/g, '\n').split('\n');
    const files = [];
    let current = null;
    const start = function (path) {
      current = { path: path || '', lines: [], added: 0, removed: 0,
        isNew: false, isDeleted: false, binary: false, property: false };
      files.push(current);
    };
    const isFileHeader = function (line) {
      // SVN writes "--- path\t(revision N)" / "+++ path\t(nonexistent)".
      // A removed line whose content starts with "-- " is also "--- ...", so
      // only the tab + revision suffix may be treated as a header.
      return /^(---|\+\+\+) .*\t\((nonexistent|revision \d+|working copy)\)$/.test(line);
    };
    lines.forEach(function (line) {
      if (line.indexOf('Index: ') === 0) {
        start(line.slice(7).trim());
        return;
      }
      if (!current) {
        if (line.trim() === '') return;
        start('');
      }
      if (/^=+$/.test(line) || /^_+$/.test(line)) return;
      if (isFileHeader(line)) {
        if (line.indexOf('--- ') === 0) {
          current.isNew = /\(nonexistent\)/.test(line);
          if (!current.path) current.path = line.slice(4).replace(/\t.*$/, '');
        } else {
          current.isDeleted = /\(nonexistent\)/.test(line);
          if (!current.path) current.path = line.slice(4).replace(/\t.*$/, '');
        }
        return;
      }
      if (line.indexOf('Cannot display:') === 0) current.binary = true;
      if (line.indexOf('Property changes on:') === 0) current.property = true;
      if (line.charAt(0) === '+') current.added += 1;
      if (line.charAt(0) === '-') current.removed += 1;
      current.lines.push(line);
    });
    return files.filter(function (file) { return file.lines.length || file.path; });
  }

  function renderDiffFiles(files) {
    if (!files.length) {
      return '<pre class="diff-block">（该版本没有文本差异）</pre>';
    }
    const totalAdd = files.reduce(function (sum, file) { return sum + file.added; }, 0);
    const totalDel = files.reduce(function (sum, file) { return sum + file.removed; }, 0);
    const toolbar =
      '<div class="diff-toolbar">' +
        '<span>共 ' + files.length + ' 个文件</span>' +
        '<span class="diff-stat"><span class="diff-stat-add">+' + totalAdd + '</span>' +
          '<span class="diff-stat-del">-' + totalDel + '</span></span>' +
        '<span class="diff-toolbar-actions">' +
          '<button type="button" class="btn btn-sm btn-ghost" data-act="diff-expand-all">全部展开</button>' +
          '<button type="button" class="btn btn-sm btn-ghost" data-act="diff-collapse-all">全部折叠</button>' +
        '</span>' +
      '</div>';
    const blocks = files.map(function (file) {
      const badges = [];
      if (file.isNew) badges.push('<span class="diff-badge diff-badge-new">新增</span>');
      if (file.isDeleted) badges.push('<span class="diff-badge diff-badge-del">删除</span>');
      if (file.property) badges.push('<span class="diff-badge diff-badge-prop">属性</span>');
      if (file.binary) badges.push('<span class="diff-badge diff-badge-bin">二进制</span>');
      return '<details class="diff-file"' + (file.lines.length <= 2000 ? ' open' : '') + '>' +
        '<summary class="diff-file-head">' +
          '<span class="diff-file-path">' + esc(file.path || '(未知文件)') + '</span>' +
          badges.join('') +
          '<span class="diff-stat"><span class="diff-stat-add">+' + file.added + '</span>' +
            '<span class="diff-stat-del">-' + file.removed + '</span></span>' +
        '</summary>' +
        '<pre class="diff-block">' + diffLinesHTML(file.lines) + '</pre>' +
      '</details>';
    }).join('');
    return toolbar + blocks;
  }

  async function openCommitDiffDrawer(repo, revision) {
    const seq = ++drawerSeq;
    openDrawer({ title: '提交差异 · ' + repo + ' r' + revision,
      subtitle: '按文件分组，仅显示该版本的变更，不需要 SVN 客户端认证', icon: 'commit',
      body: drawerLoading('正在读取差异…') });
    try {
      const data = await api('/repos/' + enc(repo) + '/commits/' + Number(revision) + '/diff');
      if (seq !== drawerSeq) return;
      const body = drawerBody();
      if (!body) return;
      const text = String(data.diff || '');
      const files = parseDiffFiles(text);
      const quality = data.quality || {};
      const binary = data.binary_files || [];
      const fields = quality.fields || {};
      const fieldParts = [];
      if (fields.object) fieldParts.push('对象：' + fields.object);
      if (fields.change_before || fields.change_after) {
        fieldParts.push('变更：' + (fields.change_before || '?') + ' → ' + (fields.change_after || '?'));
      }
      if (fields.reason) fieldParts.push('原因：' + fields.reason);
      if (fields.version_hint) fieldParts.push('版本：' + fields.version_hint);
      const summary = fieldParts.length ? fieldParts.join('；') : '说明未写清改动内容';
      let notice = '';
      if (binary.length) {
        notice += '<div class="notice">本次提交含 ' + binary.length + ' 个二进制文件（' +
          esc(binary.map(function (path) { return String(path).split('.').pop(); }).join('、')) +
          '），无法逐行比对。改动内容以提交说明为准：「' + esc(data.message || '（空）') + '」</div>';
        notice += '<p class="drawer-note">模型抽取摘要：' + esc(summary) + '</p>';
        if (quality.verdict === 'low') {
          notice += '<div class="notice notice-warn">本条说明未写清改动内容，已计入提交规范问题。</div>';
        }
      }
      body.innerHTML = '<p class="drawer-note">仓库 <code class="mono">' + esc(repo) +
        '</code> · r' + esc(revision) + (data.truncated ? ' · 内容较大，已截断展示' : '') + '</p>' +
        notice +
        renderDiffFiles(files);
    } catch (err) {
      if (seq !== drawerSeq) return;
      const body = drawerBody();
      if (body) body.innerHTML = inlineError(err);
    }
  }

  /* ======================================================================
   * 区块 15b：提交规范（提交日志质量判定 + 公示 + 申诉/核销，D13）
   *
   * 判定分三层：规则红线（确定性）→ 分类器（预留）→ 模型复核（worker 离线跑）。
   * 控制台进程不直接调模型，这里只读 worker 回写的判定结果；`unknown` 单列为
   * “待人工复核”，既不算低质量也不算合格（宁可漏判，不可误杀）。
   * 统计口径固定：基线日之后、只统计已确认判定，比率 = 低质量数 ÷ 基线后总提交数。
   * ==================================================================== */
  const QUALITY_PAGE_DAYS = [7, 30, 90];
  const QUALITY_JUDGE_LABELS = {
    rules: '规则',
    classifier: '分类器',
    llm: '模型',
    'rules-fallback': '仅规则（降级）',
    'llm-failed': '模型失败',
    'wipe-rules': '核销复核',
  };
  const QUALITY_STATUS_LABELS = {
    pending: '挂账',
    improved: '已改善',
    escalated: '已升级',
    written_off: '已核销',
  };
  let qualityReport = null;
  let qualityFilters = null;

  function qualityFiltersFromRoute(route) {
    const query = (route && route.query) || new URLSearchParams();
    const days = Number(query.get('days') || 30);
    return {
      days: QUALITY_PAGE_DAYS.indexOf(days) >= 0 ? days : 30,
      repo: String(query.get('repo') || '').trim().slice(0, 80),
      author: String(query.get('author') || '').trim().slice(0, 80),
      mine: query.get('mine') === '1',
    };
  }

  function qualityHash(filters) {
    // mine=1 与作者过滤互斥：只看我的时作者就是当前登录用户，URL 不再单写 author。
    return hashFor('quality', {
      days: filters.days !== 30 ? filters.days : '',
      repo: filters.repo,
      author: filters.mine ? '' : filters.author,
      mine: filters.mine ? '1' : '',
    });
  }

  function qualityApiPath(filters) {
    const params = new URLSearchParams({ days: String(filters.days) });
    if (filters.repo) params.set('repo', filters.repo);
    // 后端 /commit-quality 已支持 author（普通账户会被强制成本人）；「只看我的」
    // 即 author=当前登录用户，与时间范围/仓库条件叠加，由服务端一次性过滤。
    const mineAuthor = String((state.me && state.me.user) || '').trim();
    const author = filters.mine ? mineAuthor : filters.author;
    if (author) params.set('author', author);
    return '/commit-quality?' + params.toString();
  }

  function qualityBackendLabel(config) {
    const cfg = config || {};
    if (cfg.backend === 'classifier') {
      return cfg.classifier_available ? 'classifier（分类器）'
        : 'classifier（模型缺失，当前按规则回退）';
    }
    if (cfg.backend === 'llm') {
      const models = Array.isArray(cfg.judge_models) ? cfg.judge_models : [];
      return cfg.judge_configured
        ? 'llm（' + esc(models.join(' / ') || '?') + ' @ ' + esc(cfg.judge_base_url || '?') +
          '，模式 ' + esc(cfg.mode || 'auto') + '）'
        : 'llm（未配置，当前按规则降级）';
    }
    return 'rules（仅规则）';
  }

  function qualityBackendState(data) {
    const state = (data && data.backend_state) || {};
    const cfg = (data && data.config) || {};
    return {
      configured: state.configured || cfg.backend || 'rules',
      task: state.task || '',
      effective: state.effective || state.configured || cfg.backend || 'rules',
      source: state.source || 'config',
      mismatch: !!state.mismatch
    };
  }

  function qualityBannerHTML(data) {
    const histories = Number(data.prelaunch_count) || 0;
    const backend = qualityBackendState(data);
    const backendLabel = qualityBackendLabel(
      Object.assign({}, data.config || {}, { backend: backend.effective }));
    const backendNote = backend.mismatch
      ? ' ｜ 任务参数 -Backend ' + esc(backend.task) + ' 覆盖了配置文件 ' + esc(backend.configured) +
        '，请去掉任务参数里的 -Backend'
      : (backend.source === 'task' ? '（由任务参数指定）' : '（跟随配置文件）');
    return '<div class="quality-banner">' +
      '<strong>判定后端：' + backendLabel + esc(backendNote) + '</strong>' +
      (Number((((data.last_run || {}).stats) || {}).failed) > 0
        ? '<span class="badge badge-danger">上轮判定失败 ' +
          Number(data.last_run.stats.failed) + ' 条</span>' : '') +
      (Number((((data.last_run || {}).stats) || {}).rate_limited) > 0
        ? '<span class="badge badge-warn">限流 ' +
          Number(data.last_run.stats.rate_limited) + ' 条</span>' : '') +
      '<span>统计口径：最近 ' + esc(data.window_days || 7) + ' 天提交（滚动窗口，默认 7 天）</span>' +
      '<span>团队公示只从上线日 ' + esc(data.publish_from || '—') +
        ' 起；更早历史只读展示，不予改写</span>' +
      '<span>比率 = 低质量数 ÷（合格 + 低质量），待复核不计入</span>' +
      (histories ? '<span class="muted">上线前历史（窗口内）：' + esc(histories) + ' 条</span>' : '') +
      (Number(data.pending_judgement) ? '<span class="badge badge-warn">待判定 ' +
        esc(data.pending_judgement) + ' 条（跑 worker 后更新）</span>' : '') +
      '</div>';
  }

  function qualitySummaryHTML(data, filters) {
    const waivedNote = Number(data.waived) > 0
      ? '已豁免 ' + data.waived + ' 条（不计入低质量）' : '命中规则或模型判定，已确认';
    return '<div class="metric-grid">' +
      metricCard('近 ' + (data.window_days || filters.days || 7) + ' 天提交',
        String(data.total_in_window || 0), 'commit',
        '滚动窗口；其中已判定 ' + (data.judged || 0) + ' 条') +
      metricCard('低质量条数', String(data.low || 0), 'alert', waivedNote) +
      metricCard('低质量占比', (Number(data.low_percent) || 0).toFixed(1) + '%', 'chart',
        '低质量 ÷（合格 + 低质量），待复核不计入') +
      metricCard('待人工复核', String(data.unknown || 0), 'audit',
        '模型失败/置信度不足，既不算低质量也不算合格') +
      '</div>';
  }

  function qualityJudgeBadge(item) {
    const key = String(item.judged_by || '');
    const label = QUALITY_JUDGE_LABELS[key] || key || '规则';
    const tone = key === 'llm' ? 'badge-info' : (key === 'rules' ? 'badge-muted'
      : (key === 'llm-failed' || key === 'rules-fallback' ? 'badge-warn' : 'badge-muted'));
    return '<span class="badge ' + tone + '">' + esc(label) + '</span>';
  }

  function qualityStatusBadge(item) {
    const status = String((item && item.status) || 'pending');
    const label = QUALITY_STATUS_LABELS[status] || status;
    const tone = status === 'escalated' ? 'badge-danger'
      : (status === 'improved' ? 'badge-ok' : (status === 'written_off' ? 'badge-info' : 'badge-warn'));
    return '<span class="badge ' + tone + '">' + esc(label) + '</span>';
  }

  function qualityReasonBadges(item) {
    const reasons = Array.isArray(item.reasons) ? item.reasons : [];
    if (!reasons.length) return '<span class="muted small">—</span>';
    return reasons.slice(0, 4).map(function (reason) {
      return '<span class="badge badge-warn">' + esc(reason) + '</span>';
    }).join(' ');
  }

  function qualityFieldsSummary(item) {
    const fields = item.fields || {};
    const parts = [];
    if (fields.object) parts.push('对象：' + fields.object);
    if (fields.change_before || fields.change_after) {
      parts.push('变更：' + (fields.change_before || '?') + ' → ' + (fields.change_after || '?'));
    }
    if (fields.reason) parts.push('原因：' + fields.reason);
    if (fields.version_hint) parts.push('版本：' + fields.version_hint);
    return parts.length ? parts.join('；') : '说明未写清改动内容';
  }

  function qualityFixText(item) {
    const suggestion = String(item.suggestion || '').trim();
    const reasons = (Array.isArray(item.reasons) ? item.reasons : []).join('、');
    const source = (QUALITY_JUDGE_LABELS[item.judged_by] || item.judged_by || '规则');
    return [
      suggestion ? ('建议：' + suggestion) : '建议：修复：<具体对象/型号> —— <改了什么、为什么>',
      '原信息：' + (String(item.message || '').trim() || '（空）'),
      '判定来源：' + source + '；命中问题：' + (reasons || '—'),
    ].join('\n');
  }

  function qualityFindItem(repo, revision) {
    if (!qualityReport) return null;
    const pools = [qualityReport.low_items || [], qualityReport.debts || [],
                   qualityReport.unknown_items || []];
    const wantedRepo = String(repo || '');
    const wantedRev = Number(revision);
    for (let index = 0; index < pools.length; index += 1) {
      const found = pools[index].find(function (item) {
        return item.repo === wantedRepo && Number(item.revision) === wantedRev;
      });
      if (found) return found;
    }
    return null;
  }

  // 提交行统一入口：真 <a href> 让新标签/右键复制可用；左键由 data-act
  // ="commit-diff" 走既有差异抽屉。href 是 #/quality?repo=..&rev=.. 深链，
  // 在新标签打开时会自动展开同一条提交差异。
  function qualityCommitDiffLink(item, extraClass) {
    const repo = String(item.repo || '');
    const rev = Number(item.revision) || 0;
    if (!repo || !rev) return '';
    const filters = qualityFilters || { days: 30 };
    const href = hashFor('quality', {
      days: filters.days !== 30 ? filters.days : '',
      repo: repo,
      rev: rev,
    });
    return '<a class="btn btn-sm btn-ghost' + (extraClass ? ' ' + extraClass : '') + '" href="' + href +
      '" data-act="commit-diff" data-repo="' + esc(repo) + '" data-rev="' + esc(rev) + '">查看差异</a>';
  }

  function qualityCommitCopyBtn(item) {
    const repo = String(item.repo || '');
    const rev = Number(item.revision) || 0;
    if (!repo || !rev) return '';
    return '<button type="button" class="btn btn-sm btn-subtle" data-act="commit-review-copy" ' +
      'data-repo="' + esc(repo) + '" data-rev="' + esc(rev) + '">复制评审链接</button>';
  }

  /* ======================================================================
   * rc36：提交日志「怎么改」+ 网页改写 svn:log
   * ==================================================================== */
  function qualityProblemsOf(item) {
    const fields = item.fields || {};
    const problems = Array.isArray(fields.problems) ? fields.problems : [];
    if (problems.length) return problems;
    const reasons = Array.isArray(item.reasons) ? item.reasons : [];
    return reasons.map(function (label) {
      return { rule: '', label: String(label), why: '命中红线规则', fix: '补充具体对象、动作与影响' };
    });
  }

  function qualityFixPanelHTML(item) {
    const problems = qualityProblemsOf(item);
    const suggestion = String(item.suggestion || '').trim();
    const template = String((item.fields || {}).template || '').trim();
    if (!problems.length && !suggestion && !template) return '';
    const list = problems.map(function (problem) {
      return '<li><strong>' + esc(problem.label || problem.rule || '问题') + '</strong>' +
        '<div class="muted small">为什么：' + esc(problem.why || '') + '</div>' +
        '<div class="small">怎么改：' + esc(problem.fix || '') + '</div></li>';
    }).join('');
    const copyBtn = '<button type="button" class="btn btn-sm btn-subtle" data-act="quality-copy-suggestion" ' +
      'data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) + '">复制建议</button>';
    const rewriteBtn = qualityRewriteBtn(item, String((state.me && state.me.user) || '').toLowerCase());
    const historyBtn = qualityHistoryBtn(item);
    return '<details class="quality-fix" data-repo="' + esc(item.repo) + '" data-rev="' +
      esc(item.revision) + '"><summary>怎么改' + (problems.length ? '（' + problems.length + ' 项）' : '') +
      '</summary><div class="quality-fix-body">' +
      (list ? '<ul class="quality-problem-list">' + list + '</ul>' : '') +
      (suggestion ? '<div class="quality-fix-suggestion"><span class="quality-fix-label">建议改写（可复制）</span>' +
        '<code class="mono">' + esc(suggestion) + '</code> ' + copyBtn + '</div>' : '') +
      (template ? '<p class="muted small">要素模板：' + esc(template) + '</p>' : '') +
      (rewriteBtn || historyBtn ? '<div class="btn-row" style="margin-top:6px">' + rewriteBtn + historyBtn + '</div>' : '') +
      '</div></details>';
  }

  function qualityHistoryBtn(item) {
    const repo = String(item.repo || '');
    const rev = Number(item.revision) || 0;
    if (!repo || !rev) return '';
    return '<button type="button" class="btn btn-sm btn-subtle" data-act="quality-rewrite-history" ' +
      'data-repo="' + esc(repo) + '" data-rev="' + esc(rev) + '">改写记录</button>';
}

async function openQualityRewriteHistory(repo, revision) {
    let data;
    try {
      data = await api('/quality/rewrite-history?repo=' + enc(repo) + '&revision=' + esc(revision));
    } catch (err) {
      toast(failMessage(err), 'error', 6000);
      return;
    }
    const rows = data.records || [];
    if (!rows.length) { toast('该提交暂无可查的改写记录（只有 rc55 之后的改写会留痕）', 'info', 6000); return; }
    const body = '<div class="small muted" style="margin-bottom:8px">共 ' + rows.length + ' 条改写记录（只读，内容截断上限 4096 字）</div>' +
      '<div class="table-wrap"><table class="table"><thead><tr><th scope="col">时间</th><th scope="col">改写人</th><th scope="col">权限</th><th scope="col">截断</th><th scope="col"></th></tr></thead><tbody>' +
      rows.map(function (row) {
        return '<tr><td class="mono small">' + esc(fmtDateTime(row.at)) + '</td><td>' + esc(row.actor || '') +
          '</td><td>' + esc(row.authz || '') + '</td><td>' + (row.truncated ? '是' : '否') +
          '</td><td><button type="button" class="btn btn-sm btn-subtle" data-act="quality-rewrite-diff" data-id="' +
          esc(row.id) + '">查看差异</button></td></tr>';
      }).join('') + '</tbody></table></div>';
    openModal({ title: '日志改写记录 · ' + repo + ' r' + revision, subtitle: '旧值只存在于改写时的留痕中（SVN 不保留 revprop 历史）',
      body: body, xl: true });
}

async function openQualityRewriteDiff(id) {
    let data;
    try {
      data = await api('/quality/rewrite-diff?id=' + esc(id));
    } catch (err) {
      toast(failMessage(err), 'error', 6000);
      return;
    }
    const diffText = String(data.diff || '').trim();
    const body = '<div class="small muted" style="margin-bottom:8px">' +
      esc(data.repo || '') + ' r' + esc(data.revision || '') + ' · ' + esc(data.at || '') +
      (data.truncated ? ' · 内容已截断' : '') + '</div>' +
      '<pre class="mono small" style="max-height:60vh;overflow:auto;white-space:pre-wrap">' +
      esc(diffText || '（无差异）') + '</pre>';
    openModal({ title: '改写前后差异', body: body, xl: true });
}

function qualityRewriteBtn(item, me, extraClass) {
    const repo = String(item.repo || '');
    const rev = Number(item.revision) || 0;
    if (!repo || !rev) return '';
    const own = String(item.author || '').toLowerCase() === String(me || '');
    if (!isAdminPlus() && !own) return '';
    return '<button type="button" class="btn btn-sm btn-subtle' + (extraClass ? ' ' + extraClass : '') +
      '" data-act="quality-rewrite" data-repo="' + esc(repo) + '" data-rev="' + esc(rev) +
      '">改写日志</button>';
  }

  async function applyQualityRewrite(repo, revision, message) {
    const result = await api('/commit-quality/rewrite-log', {
      method: 'POST',
      body: { repo: repo, revision: revision, message: message },
    });
    const judged = result.judged || null;
    toast('日志已改写' + (judged ? '，已重判：' + (judged.verdict === 'low' ? '仍低质量' : '合格')
      : (result.rejudged === false ? '（重判未完成）' : '')), 'success', 3200);
    await loadCommitQuality();
    return result;
  }

  async function openQualityRewriteModal(item) {
    const repo = String(item.repo || '');
    const rev = Number(item.revision) || 0;
    if (!repo || !rev) return;
    let original = String(item.message || '');
    if (isAdminPlus()) {
      try {
        const data = await api('/commit-quality/log?repo=' + encodeURIComponent(repo) +
          '&revision=' + rev);
        original = String(data.message || original);
      } catch (err) {
        /* 读不到就退回列表里的原文，不阻塞改写 */
      }
    }
    const prefill = String(item.suggestion || (item.fields || {}).template || '').trim();
    openFormModal({
      title: '改写提交日志',
      subtitle: repo + ' · r' + rev + '（作者：' + (item.author || '—') + '）',
      submitText: '应用改写',
      body:
        '<div class="field"><label class="field-label">当前日志（只读）</label>' +
        '<pre class="quality-original mono" id="quality-rewrite-original">' +
        esc(original || '（空）') + '</pre></div>' +
        '<div class="field"><label class="field-label" for="quality-rewrite-input">新日志（可编辑，≤4000 字）</label>' +
        '<textarea id="quality-rewrite-input" class="input code-editor" rows="6" maxlength="4000" ' +
        'spellcheck="false">' + esc(prefill) + '</textarea>' +
        '<p class="field-hint"><span id="quality-rewrite-count">0</span> / 4000 字；' +
        '仍命中红线时会黄字提示，二次确认后仍可提交（会再判一次）。</p></div>' +
        '<div id="quality-rewrite-hint" class="callout callout-warn" hidden></div>',
      async onSubmit({ form }) {
        const input = form.querySelector('#quality-rewrite-input');
        const message = String((input || {}).value || '');
        if (!message.trim()) { toast('新日志不能为空', 'warn'); return; }
        if (message.length > 4000) { toast('超过 4000 字上限', 'warn'); return; }
        let lint = null;
        try {
          lint = await api('/commit-quality/lint', { method: 'POST', body: { message: message } });
        } catch (err) { lint = null; }
        const run = async function () {
          await applyQualityRewrite(repo, rev, message);
          closeModal(true);
        };
        if (lint && lint.verdict === 'low') {
          const reasons = (lint.reasons || []).join('、') || (lint.rules || []).join('、');
          closeModal(true);
          openConfirmModal({
            title: '新日志仍命中红线',
            message: '仍不通过：' + esc(reasons) + '<br>可以提交，但提交后仍会判低质量；要再改吗？',
            confirmText: '仍然应用',
            async onConfirm() { await run(); },
          });
          return;
        }
        await run();
      },
      onMount(root) {
        const input = root.querySelector('#quality-rewrite-input');
        const count = root.querySelector('#quality-rewrite-count');
        const hint = root.querySelector('#quality-rewrite-hint');
        if (!input) return;
        const update = function () {
          if (count) count.textContent = String(input.value.length);
        };
        update();
        input.addEventListener('input', update);
        let timer = null;
        input.addEventListener('input', function () {
          window.clearTimeout(timer);
          timer = window.setTimeout(async function () {
            try {
              const lint = await api('/commit-quality/lint', { method: 'POST',
                body: { message: String(input.value || '') } });
              if (!hint) return;
              if (lint.verdict === 'low') {
                hint.hidden = false;
                hint.innerHTML = '<strong>仍命中红线</strong>：' +
                  esc((lint.reasons || []).join('、') || '规则校验未通过') +
                  '。可以提交，但会再判一次低质量，建议先按「怎么改」补全。';
              } else {
                hint.hidden = true;
              }
            } catch (err) { /* 黄字提示失败不影响提交 */ }
          }, 350);
        });
      },
    });
  }

  function qualityActionsHTML(item, me) {
    const own = String(item.author || '').toLowerCase() === me;
    let actions = qualityCommitDiffLink(item) + ' ' + qualityCommitCopyBtn(item) + ' ' +
      '<button type="button" class="btn btn-sm btn-subtle" data-act="quality-copy-fix" ' +
      'data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) + '">复制整改建议</button>' +
      ' ' + qualityRewriteBtn(item, me);
    if (own) {
      actions += item.appeal
        ? ' <span class="badge badge-muted" title="' + esc(item.appeal.reason || '') + '">待管理员确认</span>'
        : ' <button type="button" class="btn btn-sm btn-subtle" data-act="quality-appeal" ' +
          'data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) + '">这是合理的</button>';
    }
    if (item.wipe_capable && (own || isAdminPlus())) {
      actions += ' <button type="button" class="btn btn-sm btn-subtle" data-act="quality-wipe" ' +
        'data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) +
        '" title="修改 svn:log 后点这里重扫并复核">申请核销</button>';
    }
    return actions;
  }

  function qualityDebtsHTML(data, me) {
    const items = Array.isArray(data.debts) ? data.debts : [];
    if (!items.length) {
      return emptyState({
        icon: 'commit',
        title: '没有挂账的低质量提交',
        desc: '基线日之后没有未改善的低质量提交；已改善的不在榜单里。',
      });
    }
    return '<div class="table-wrap cards-wrap"><table class="data cards quality-debt-table"><thead><tr>' +
      '<th scope="col">状态</th><th scope="col">最近低质量时间</th><th scope="col">仓库</th><th scope="col">提交号</th><th scope="col">作者</th><th scope="col">原文</th>' +
      '<th scope="col">判定</th><th class="cell-actions">操作</th>' +
      '</tr></thead><tbody>' + items.map(function (item) {
        return '<tr>' +
          '<td data-label="状态">' + qualityStatusBadge(item) + '</td>' +
          '<td class="nowrap" data-label="最近低质量时间">' + esc(fmtDateTime(item.date)) + '</td>' +
          '<td data-label="仓库">' + esc(item.repo) + '</td>' +
          '<td class="mono" data-label="提交号">r' + esc(item.revision) + '</td>' +
          '<td data-label="作者">' + esc(item.author) + '</td>' +
          '<td class="quality-msg" data-label="原文" title="' + esc(item.message || '') + '">' +
            esc(String(item.message || '').trim() || '（空）') + '</td>' +
          '<td data-label="判定">' + qualityJudgeBadge(item) + ' ' + qualityReasonBadges(item) +
            '<div class="muted small">' + esc(qualityFieldsSummary(item)) + '</div>' +
            qualityFixPanelHTML(item) + '</td>' +
          '<td class="cell-actions" data-label="操作">' + qualityActionsHTML(item, me) + '</td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>' +
      '<div class="table-note">榜单只显示“挂账 / 已升级”：连续 5 条合规或连续 14 天无新增低质量即转“已改善”，' +
      '超过 14 天仍未改善转“已升级”。排序先已升级、再按最近一次低质量时间倒序，不按条数排名。</div>';
  }

  function qualityUnknownHTML(data) {
    const items = Array.isArray(data.unknown_items) ? data.unknown_items : [];
    if (!items.length) {
      return emptyStateInline('没有待人工复核的提交', 'audit');
    }
    return '<div class="table-wrap cards-wrap"><table class="data cards"><thead><tr>' +
      '<th scope="col">时间</th><th scope="col">仓库</th><th scope="col">提交号</th><th scope="col">作者</th><th scope="col">原文</th><th scope="col">原因</th><th scope="col">判定来源</th>' +
      '<th class="cell-actions">操作</th>' +
      '</tr></thead><tbody>' + items.map(function (item) {
        return '<tr>' +
          '<td class="nowrap" data-label="时间">' + esc(fmtDateTime(item.date)) + '</td>' +
          '<td data-label="仓库">' + esc(item.repo) + '</td>' +
          '<td class="mono" data-label="提交号">r' + esc(item.revision) + '</td>' +
          '<td data-label="作者">' + esc(item.author) + '</td>' +
          '<td class="quality-msg" data-label="原文">' + esc(String(item.message || '').trim() || '（空）') + '</td>' +
          '<td data-label="原因">' + qualityReasonBadges(item) + qualityFixPanelHTML(item) + '</td>' +
          '<td data-label="判定来源">' + qualityJudgeBadge(item) + '</td>' +
          '<td class="cell-actions" data-label="操作">' + qualityCommitDiffLink(item) + ' ' +
            qualityCommitCopyBtn(item) + ' ' +
            qualityRewriteBtn(item, String((state.me && state.me.user) || '').toLowerCase()) +
            (can('manage_users')
              ? ' <button type="button" class="btn btn-sm btn-subtle" data-act="quality-adjudicate"' +
                ' data-verdict="ok" data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) +
                '">判为合格</button>' +
                ' <button type="button" class="btn btn-sm btn-subtle" data-act="quality-adjudicate"' +
                ' data-verdict="low" data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) +
                '">判为低质量</button>'
              : '') +
          '</td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>';
  }

  function qualitySourcePanelHTML(data) {
    const counts = data.judged_by_counts || {};
    const models = Array.isArray(data.model_stats) ? data.model_stats : [];
    const run = data.last_run || {};
    const modelRows = models.length
      ? '<div class="table-wrap"><table class="data compact"><thead><tr><th scope="col">判定模型</th>' +
        '<th class="num">已判定</th><th class="num">低质量</th><th class="num">low 率</th></tr></thead><tbody>' +
        models.map(function (item) {
          return '<tr><td class="mono">' + esc(item.model) + '</td>' +
            '<td class="num">' + esc(item.total) + '</td>' +
            '<td class="num">' + esc(item.low) + '</td>' +
            '<td class="num">' + (Number(item.low_percent) || 0).toFixed(1) + '%</td></tr>';
        }).join('') + '</tbody></table></div>'
      : '<p class="muted small">还没有模型判定记录（当前后端可能只跑规则）。</p>';
    return '<section class="panel" style="margin-top:16px"><div class="panel-head"><div class="panel-head-main">' +
      '<h2 class="panel-title">判定来源分布</h2><span class="panel-sub">用来发现某个兜底模型判得过严</span>' +
      '</div></div><div class="panel-body">' +
      '<div class="metric-grid" style="margin-bottom:10px">' +
      metricCard('规则判定', String(counts.rules || 0), 'commit', '红线命中，不调模型') +
      metricCard('分类器判定', String(counts.classifier || 0), 'chart', '字符分类器') +
      metricCard('模型判定', String(counts.llm || 0), 'shield', '含双模型共识') +
      metricCard('人工复核', String(counts.manual || 0), 'audit', '管理员人工结论') +
      metricCard('降级/待复核', String(counts.degraded || 0), 'alert', '模型失败或结论不一致') +
      '</div>' +
      (run.updated_at ? '<p class="muted small">最近一次判定运行：' +
        esc(run.updated_at) + ' · 后端 ' + esc(run.backend || '—') + ' · 耗时 ' +
        esc(run.elapsed_seconds || '—') + 's</p>' : '') +
      modelRows + '</div></section>';
  }

  function qualityTrendHTML(data) {
    const rows = Array.isArray(data.trend) ? data.trend : [];
    if (!rows.length) {
      return emptyStateInline('还没有每日低质量记录（攒满 30 天更有参考意义）', 'chart');
    }
    const max = Math.max(1, ...rows.map(function (item) { return Number(item.low) || 0; }));
    return '<div class="table-wrap"><table class="data compact"><thead><tr>' +
      '<th scope="col">日期</th><th class="num">低质量</th><th scope="col">趋势</th><th class="cell-actions">提交</th></tr></thead><tbody>' +
      rows.map(function (item) {
        const width = Math.max(2, Math.round((Number(item.low) || 0) / max * 100));
        const day = String(item.day || '');
        // 趋势行按天聚合，没有单一提交可 diff；给当天的提交审计入口，不编造差异。
        const dayLink = day
          ? '<a class="btn btn-sm btn-ghost" href="' + hashFor('commits', { date: day }) + '">查看当日提交</a>'
          : '<span class="muted small">—</span>';
        return '<tr><td class="mono">' + esc(day) + '</td>' +
          '<td class="num">' + esc(item.low) + '</td>' +
          '<td><span class="trend-bar" style="width:' + width + '%;max-width:160px"></span></td>' +
          '<td class="cell-actions">' + dayLink + '</td></tr>';
      }).join('') + '</tbody></table></div>' +
      '<p class="muted small">每日低质量条数为累积记录，不随统计窗口裁剪；先只做累加。</p>';
  }

  function qualityAuthorsHTML(data) {
    const rows = Array.isArray(data.authors) ? data.authors : [];
    if (!rows.length) {
      return emptyState({
        icon: 'users',
        title: '还没有可统计的提交',
        desc: '基线日之后没有提交记录，或判定结果还没回写。',
      });
    }
    return '<div class="table-wrap cards-wrap"><table class="data cards quality-author-table"><thead><tr>' +
      '<th scope="col">作者</th><th class="num">提交数</th><th class="num">低质量</th><th class="num">占比</th>' +
      '<th class="num">待复核</th>' +
      '</tr></thead><tbody>' + rows.map(function (row) {
        return '<tr>' +
          '<td data-label="作者"><span class="user-cell"><span class="avatar">' + esc(avatarText(row.author)) +
            '</span><span>' + esc(row.author) + '</span></span></td>' +
          '<td class="num" data-label="提交数">' + esc(row.total) + '</td>' +
          '<td class="num" data-label="低质量">' + esc(row.low) + '</td>' +
          '<td data-label="占比">' + (row.low_percent === null || row.low_percent === undefined
            ? '<span class="muted small" title="样本不足 ' + esc(data.min_sample || 10) +
              ' 条，不显示百分比">' + esc(row.sample_label || '样本不足') + '</span>'
            : '<span class="quality-ratio' + (Number(row.low_percent) >= 50 ? ' is-bad' : '') +
              '">' + (Number(row.low_percent) || 0).toFixed(1) + '%</span>') + '</td>' +
          '<td class="num" data-label="待复核">' + esc(row.unknown) + '</td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>';
  }

  function qualityLowHTML(data, me) {
    const items = Array.isArray(data.low_items) ? data.low_items : [];
    if (!items.length) {
      return emptyState({
        icon: 'commit',
        title: '没有低质量提交',
        desc: '基线日之后没有已确认的低质量提交；待人工复核的不在此列。',
      });
    }
    return '<div class="table-wrap cards-wrap"><table class="data cards"><thead><tr>' +
      '<th scope="col">状态</th><th scope="col">时间</th><th scope="col">仓库</th><th scope="col">提交号</th><th scope="col">作者</th><th scope="col">原文</th><th scope="col">判定</th>' +
      '<th class="cell-actions">操作</th>' +
      '</tr></thead><tbody>' + items.map(function (item) {
        const binary = (item.binary_suffixes || []).length
          ? ' <span class="badge badge-muted" title="本次提交含 PCB/原理图/Office 等二进制文件，属正常变更，不参与日志质量判定">含二进制文件</span>' : '';
        return '<tr>' +
          '<td data-label="状态">' + qualityStatusBadge(item) + '</td>' +
          '<td class="nowrap" data-label="时间">' + esc(fmtDateTime(item.date)) + '</td>' +
          '<td data-label="仓库">' + esc(item.repo) + '</td>' +
          '<td class="mono" data-label="提交号">r' + esc(item.revision) + '</td>' +
          '<td data-label="作者">' + esc(item.author) + '</td>' +
          '<td class="quality-msg" data-label="原文" title="' + esc(item.message || '') + '">' +
            esc(String(item.message || '').trim() || '（空）') + binary + '</td>' +
          '<td data-label="判定">' + qualityJudgeBadge(item) + ' ' + qualityReasonBadges(item) +
            (item.prelaunch ? ' <span class="badge badge-muted" title="上线前历史，只读展示，不予改写">上线前历史</span>' : '') +
            '<div class="muted small">' + esc(qualityFieldsSummary(item)) + '</div>' +
            (item.suggestion ? '<div class="quality-suggestion">建议：' + esc(item.suggestion) + '</div>' : '') +
            qualityFixPanelHTML(item) +
          '</td>' +
          '<td class="cell-actions" data-label="操作">' + qualityActionsHTML(item, me) + '</td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>' +
      (Number(data.low_items_total) > items.length
        ? '<p class="muted small">仅显示最近 ' + items.length + ' 条，共 ' + data.low_items_total + ' 条。</p>'
        : '');
  }

  function qualityAppealsHTML(data) {
    const items = Array.isArray(data.appeals) ? data.appeals : [];
    if (!items.length) {
      return emptyStateInline('没有待确认的申诉', 'commit');
    }
    return '<div class="table-wrap cards-wrap"><table class="data cards"><thead><tr>' +
      '<th scope="col">申诉时间</th><th scope="col">仓库</th><th scope="col">提交号</th><th scope="col">作者</th><th scope="col">原文</th><th scope="col">理由</th>' +
      '<th scope="col">判定</th><th class="cell-actions">操作</th>' +
      '</tr></thead><tbody>' + items.map(function (item) {
        return '<tr>' +
          '<td class="nowrap" data-label="申诉时间">' + esc(fmtDateTime(item.created_at)) + '</td>' +
          '<td data-label="仓库">' + esc(item.repo) + '</td>' +
          '<td class="mono" data-label="提交号">r' + esc(item.revision) + '</td>' +
          '<td data-label="作者">' + esc(item.author) + '</td>' +
          '<td class="quality-msg" data-label="原文">' + esc(String(item.message || '').trim() || '（空）') + '</td>' +
          '<td data-label="理由">' + esc(item.reason || '') + '</td>' +
          '<td data-label="判定">' + qualityJudgeBadge(item) + ' ' + qualityReasonBadges(item) + '</td>' +
          '<td class="cell-actions" data-label="操作">' + qualityCommitDiffLink(item) + ' ' +
            '<button type="button" class="btn btn-sm btn-primary" data-act="quality-waive" data-id="' +
              esc(item.id) + '">确认豁免</button> ' +
            '<button type="button" class="btn btn-sm btn-subtle" data-act="quality-reject" data-id="' +
              esc(item.id) + '">驳回</button></td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>';
  }

  function qualityResultsHTML(filters, data) {
    const admin = isAdminPlus();
    const me = String((state.me && state.me.user) || '').toLowerCase();
    const hint = data.empty_index ? '<div class="panel"><div class="panel-body">' +
      emptyState({ icon: 'refresh', title: '基线日之后还没有提交数据',
                   desc: data.hint || '等后台索引扫描完成后再看。' }) +
      '</div></div>' : '';
    const viewerNote = data.viewer
      ? '<p class="muted small">普通账户只统计本人提交；管理员可看全部可见仓库并按占比排名。</p>' : '';
    const waivedNote = Number(data.waived) > 0
      ? '<span class="badge badge-muted">已豁免 ' + esc(data.waived) + ' 条</span>' : '';
    const mineNote = (filters && filters.mine)
      ? '<span class="badge badge-info">只看我的：作者 = ' +
        esc(String((state.me && state.me.user) || '')) + '</span>' : '';
    return hint + qualityBannerHTML(data) +
      qualitySummaryHTML(data, filters) + viewerNote + mineNote + waivedNote +
      (admin ? qualitySourcePanelHTML(data) : '') +
      (admin ? '<section class="panel" style="margin-top:16px"><div class="panel-head"><div class="panel-head-main">' +
          '<h2 class="panel-title">按作者</h2><span class="panel-sub">按低质量占比降序，占比相同再按条数降序</span>' +
        '</div></div><div class="panel-body flush">' + qualityAuthorsHTML(data) + '</div></section>' : '') +
      '<section class="panel" style="margin-top:16px"><div class="panel-head">' +
        '<div class="panel-head-main"><h2 class="panel-title">每日低质量趋势（累积）</h2>' +
        '<span class="panel-sub">不随窗口裁剪；攒满 30 天后更有参考意义</span></div></div>' +
        '<div class="panel-body flush">' + qualityTrendHTML(data) + '</div></section>' +
      '<section class="panel" style="margin-top:16px"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">欠账榜单</h2><span class="panel-sub">只显示挂账/已升级；' +
        (data.debts_total ? '共 ' + data.debts_total + ' 条' : '空') + '</span>' +
      '</div></div><div class="panel-body flush">' + qualityDebtsHTML(data, me) + '</div></section>' +
      '<section class="panel" style="margin-top:16px"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">待人工复核</h2><span class="panel-sub">unknown：不计入低质量，也不计入合格</span>' +
      '</div></div><div class="panel-body flush">' + qualityUnknownHTML(data) + '</div></section>' +
      '<section class="panel" style="margin-top:16px"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">全部低质量</h2><span class="panel-sub">基线日之后、已确认判定的低质量提交</span>' +
      '</div></div><div class="panel-body flush">' + qualityLowHTML(data, me) + '</div></section>' +
      (admin ? '<section class="panel" style="margin-top:16px"><div class="panel-head"><div class="panel-head-main">' +
          '<h2 class="panel-title">待确认申诉</h2><span class="panel-sub">确认后进入白名单，不再计入低质量</span>' +
        '</div></div><div class="panel-body flush">' + qualityAppealsHTML(data) + '</div></section>' : '');
  }

  function bindQualityResults() {
    // 目前页面上的动作都走全局 data-act 委托，这里保留钩子便于以后加交互控件
  }

  async function loadCommitQuality() {
    const box = document.getElementById('quality-results');
    if (!box || !qualityFilters) return;
    box.innerHTML = skeletonTable(5);
    const token = routeToken;
    try {
      const data = await api(qualityApiPath(qualityFilters));
      if (token !== routeToken) return;
      qualityReport = data;
      box.innerHTML = qualityResultsHTML(qualityFilters, data);
      bindQualityResults();
      const retryBtn = document.getElementById('quality-retry-btn');
      if (retryBtn) {
        const failed = Number((data.judged_by_counts || {}).failed) || 0;
        retryBtn.hidden = failed <= 0 || !!data.viewer;
        retryBtn.textContent = '重判失败条目（' + failed + '）';
        retryBtn.disabled = false;
      }
    } catch (err) {
      if (token !== routeToken) return;
      box.innerHTML = inlineError(err);
    }
  }

  function qualityMineState() {
    return !!(document.getElementById('quality-mine') || {}).checked;
  }

  function syncQualityMineControls() {
    const author = document.getElementById('quality-author');
    if (author) author.disabled = !!(qualityFilters && qualityFilters.mine);
  }

  function bindQualityFilters() {
    const form = document.getElementById('quality-filter-form');
    if (!form) return;
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      qualityFilters = {
        days: Number((document.getElementById('quality-days') || {}).value) || qualityFilters.days,
        repo: String((document.getElementById('quality-repo') || {}).value || '').trim(),
        author: String((document.getElementById('quality-author') || {}).value || '').trim(),
        mine: qualityMineState(),
      };
      replaceHash(qualityHash(qualityFilters));
      syncQualityMineControls();
      loadCommitQuality();
    });
    // 开关切换即时生效，不做“改了还要再点查询”的二次操作。
    const mineBox = document.getElementById('quality-mine');
    if (mineBox) {
      mineBox.addEventListener('change', function () {
        qualityFilters = Object.assign({}, qualityFilters, { mine: mineBox.checked });
        syncQualityMineControls();
        replaceHash(qualityHash(qualityFilters));
        loadCommitQuality();
      });
    }
    syncQualityMineControls();
  }

  async function viewCommitQuality(route, token) {
    qualityFilters = qualityFiltersFromRoute(route);
    const viewer = !isAdminPlus();
    if (viewer) qualityFilters.mine = true; // 普通账户后端本来就只返回本人数据
    const mine = !!qualityFilters.mine;
    const days = QUALITY_PAGE_DAYS.map(function (value) {
      return '<option value="' + value + '"' + (qualityFilters.days === value ? ' selected' : '') +
        '>近 ' + value + ' 天</option>';
    }).join('');
    setView(
      pageHead('提交规范',
        '检查最近 7 天（默认 7 天，可配 7/30/90 滚动窗口）的提交日志是否写清了“改了什么对象、改成了什么、为什么改”。' +
        '统计含窗口内历史，团队公示默认只从上线提交开始（更早历史只读展示）。判定分三层：' +
        '规则红线（确定性）→ 分类器（预留）→ 模型复核（worker 离线跑）；模型不可用时降级为规则判定，' +
        '无法判定则记“待人工复核”，既不判低也不判合格（宁可漏判，不可误杀）。' +
        '<strong>统计口径：基线日之后、只统计已确认判定；比率 = 低质量数 ÷ 基线后总提交数</strong>，' +
        '不按条数排名。') +
      '<section class="panel"><div class="panel-body">' +
        '<form id="quality-filter-form" class="filter-form" autocomplete="off">' +
          '<div class="field"><label class="field-label" for="quality-days">时间范围</label>' +
            '<select id="quality-days" class="input">' + days + '</select></div>' +
          '<div class="field"><label class="field-label" for="quality-repo">仓库</label>' +
            '<input id="quality-repo" class="input" value="' + esc(qualityFilters.repo) +
              '" placeholder="全部可见仓库" spellcheck="false"></div>' +
          (viewer ? '' : '<div class="field"><label class="field-label" for="quality-author">作者</label>' +
              '<input id="quality-author" class="input" value="' + esc(qualityFilters.author) +
                '" placeholder="全部作者" spellcheck="false"' + (mine ? ' disabled' : '') + '></div>') +
          '<label class="check small quality-mine"><input type="checkbox" id="quality-mine"' +
            (mine ? ' checked' : '') + (viewer ? ' disabled' : '') + '> 只看我的' +
            (viewer ? '<span class="muted small">（普通账户固定只看本人）</span>' : '') + '</label>' +
          '<div class="field form-submit"><button type="submit" class="btn btn-primary">查询</button></div>' +
        '<div class="field form-submit"><button type="button" class="btn btn-subtle" data-act="quality-export">导出 CSV</button></div>' +
        '<div class="field form-submit"><button type="button" class="btn btn-warn" id="quality-retry-btn"' +
          ' data-act="quality-retry-failed" hidden>重判失败条目</button></div>' +
        '</form>' +
      '</div></section>' +
      '<div id="quality-results"></div>'
    );
    bindQualityFilters();
    await loadCommitQuality();
    if (token !== routeToken) return;
    // 行内「查看差异」链接本身是深链：新标签/右键复制打开
    // #/quality?repo=<repo>&rev=<rev> 时，载入后自动展开该提交差异抽屉。
    const query = route.query || new URLSearchParams();
    const autoRev = Number(query.get('rev') || 0);
    const autoRepo = String(query.get('repo') || '');
    if (autoRev > 0 && autoRepo) openCommitDiffDrawer(autoRepo, autoRev);
  }

  function openQualityAppeal(item) {
    openFormModal({
      title: '申诉这条提交：' + item.repo + ' r' + item.revision,
      subtitle: '仅当这条提交信息确实合理时使用；管理员确认后该提交进入白名单，不再计入低质量。',
      submitText: '提交申诉',
      body: '<div class="field"><label class="field-label" for="quality-appeal-reason">理由（一句话）</label>' +
        '<textarea id="quality-appeal-reason" class="input" rows="3" maxlength="200" ' +
          'placeholder="例如：该提交是历史数据迁移脚本生成的，原始信息已丢失"></textarea>' +
        '<p class="muted small">原信息：' + esc(String(item.message || '').trim() || '（空）') + '</p>' +
        '<p class="muted small">命中问题：' + esc((Array.isArray(item.reasons) ? item.reasons : []).join('、') || '—') + '</p></div>',
      async onSubmit({ form }) {
        const reason = String(form.querySelector('#quality-appeal-reason').value || '').trim();
        if (!reason) throw new Error('请填写申诉理由');
        await api('/commit-quality/appeal', {
          method: 'POST',
          body: { repo: item.repo, revision: Number(item.revision) || 0, reason: reason },
        });
        toast('已提交申诉，等待管理员确认', 'success');
        await loadCommitQuality();
      },
    });
  }

  function openQualityDecision(item, waive) {
    openConfirmModal({
      title: (waive ? '确认豁免：' : '驳回申诉：') + item.repo + ' r' + item.revision,
      message: '<p>作者：' + esc(item.author) + '</p>' +
        '<p>原信息：' + esc(String(item.message || '').trim() || '（空）') + '</p>' +
        '<p>申诉理由：' + esc(item.reason || '—') + '</p>' +
        (waive ? '<p>确认后这条提交进入白名单，统计里不再计为低质量。</p>'
               : '<p>驳回后该提交仍计入低质量统计。</p>'),
      confirmText: waive ? '确认豁免' : '驳回申诉',
      danger: !waive,
      async onConfirm() {
        await api('/commit-quality/waive', {
          method: 'POST',
          body: { id: item.id, decision: waive ? 'waive' : 'reject' },
        });
        toast(waive ? '已豁免该提交' : '已驳回该申诉', 'success');
        await loadCommitQuality();
      },
    });
  }

  function openQualityWipe(item) {
    openConfirmModal({
      title: '申请核销：' + item.repo + ' r' + item.revision,
      message: '<p>核销前请先修改该提交的 svn:log（修改历史日志需要仓库开启 pre-revprop-change）。</p>' +
        '<p>系统会重扫该提交并重新判定：合格则从欠账中扣除，不合格会提示原因。</p>' +
        '<p>原信息：' + esc(String(item.message || '').trim() || '（空）') + '</p>',
      confirmText: '重扫并核销',
      async onConfirm() {
        try {
          await api('/commit-quality/wipe', {
            method: 'POST',
            body: { repo: item.repo, revision: Number(item.revision) || 0 },
          });
          toast('核销成功：该提交已从欠账中扣除', 'success');
        } catch (err) {
          throw new Error(failMessage(err));
        }
        await loadCommitQuality();
      },
    });
  }

  /* ======================================================================
   * 区块 15c：提交卫生（rc19 规则脚本公示 + rc20 语义评审提示）
   *
   * 公示层一律规则脚本（可复现、可申诉）；语义评审只提示，不进分数/公示。
   * 三阶段公示：self（默认，仅本人+管理员）→ aggregate（公示账户聚合）→ detail。
   * ==================================================================== */
  let auditReport = null;
  let auditFilters = null;

  // 注意：不要和「审计日志」页的 auditFiltersFromRoute/auditHash/auditApiPath
  // 重名——JS 函数提升会让后定义的审计日志版本覆盖这里，提交卫生页就会去请求
  // 管理员端点 /audit，普通账户直接吃 403（两个红块的根因之一）。
  function hygieneFiltersFromRoute(route) {
    const query = (route && route.query) || new URLSearchParams();
    return {
      repo: String(query.get('repo') || '').trim().slice(0, 80),
      author: String(query.get('author') || '').trim().slice(0, 80),
      mine: query.get('mine') === '1',
    };
  }

  function hygieneHash(filters) {
    return hashFor('hygiene', {
      repo: filters.repo,
      author: filters.author,
      mine: filters.mine ? '1' : '',
    });
  }

  function hygieneApiPath(filters) {
    const params = new URLSearchParams();
    if (filters.repo) params.set('repo', filters.repo);
    if (filters.author && !filters.mine) params.set('author', filters.author);
    if (filters.mine) params.set('scope', 'mine');
    const qs = params.toString();
    return '/commit-audit' + (qs ? '?' + qs : '');
  }

  function auditBannerHTML(data) {
    const run = data.last_audit_run || {};
    return '<div class="quality-banner">' +
      '<strong>公示模式：' + esc(data.publish_mode_label || data.publish_mode) + '</strong>' +
      '<span>基线日：' + esc(data.baseline || '—') + '（只扫基线日之后的增量）</span>' +
      '<span>分数 = 100 − Σ权重（P0=5 / P1=2 / P2=0）；"无需整改"的条目不计分</span>' +
      '<span class="muted">线上线前的历史只读展示，不予改写；统计可含历史，团队公示默认只从上线提交开始</span>' +
      (Number(data.pending_audit) ? '<span class="badge badge-warn">待审计 ' +
        esc(data.pending_audit) + ' 条</span>' : '') +
      (run.at ? '<span class="muted">最近扫描 ' + esc(fmtDateTime(run.at)) +
        '（' + esc(run.scanned || 0) + ' 条 / ' + esc(run.findings || 0) + ' 命中）</span>' : '') +
      '</div>';
  }

  function auditSummaryHTML(data) {
    const summary = data.summary || {};
    const mine = {
      score: summary.score, p0: summary.p0, p1: summary.p1, p2: summary.p2,
      actionable: (data.issues || []).filter(function (item) {
        return item.actionable && !item.waived && String(item.author).toLowerCase() ===
          String((state.me && state.me.user) || '').toLowerCase();
      }).length,
    };
    const cards = [
      metricCard('我的卫生分', String(mine.score === undefined ? '—' : mine.score), 'shield',
        '100 − 权重和，下限 0'),
      metricCard('我的 P0', String(mine.p0 || 0), 'alert', '泄密/产物入库，必须清零'),
      metricCard('我的待整改', String(mine.actionable || 0), 'audit', '不含“无需整改”条目'),
      metricCard('团队命中', String(summary.team_total || 0), 'commit',
        'P0 ' + (summary.team_p0 || 0) + ' / P1 ' + (summary.team_p1 || 0) +
        ' / P2 ' + (summary.team_p2 || 0)),
    ];
    return '<div class="metric-grid">' + cards.join('') + '</div>';
  }

  function auditAuthorsHTML(data) {
    const rows = Array.isArray(data.by_author) ? data.by_author : [];
    if (!rows.length) return emptyStateInline('没有可聚合的规则命中', 'users');
    return '<div class="table-wrap"><table class="data compact"><thead><tr>' +
      '<th scope="col">账户</th><th class="num">卫生分</th><th class="num">P0</th><th class="num">P1</th>' +
      '<th class="num">P2</th><th class="num">命中</th></tr></thead><tbody>' +
      rows.map(function (row) {
        return '<tr><td>' + esc(row.author) + '</td>' +
          '<td class="num"><span class="quality-ratio' + (Number(row.score) < 80 ? ' is-bad' : '') +
            '">' + esc(row.score) + '</span></td>' +
          '<td class="num">' + esc(row.p0) + '</td>' +
          '<td class="num">' + esc(row.p1) + '</td>' +
          '<td class="num">' + esc(row.p2) + '</td>' +
          '<td class="num">' + esc(row.total) + '</td></tr>';
      }).join('') + '</tbody></table></div>';
  }

  function auditRulesHTML(data) {
    const rows = Array.isArray(data.by_rule) ? data.by_rule : [];
    if (!rows.length) return emptyStateInline('没有规则命中', 'audit');
    return '<div class="table-wrap"><table class="data compact"><thead><tr>' +
      '<th scope="col">规则</th><th scope="col">中文标题</th><th scope="col">严重度</th><th class="num">命中</th></tr></thead><tbody>' +
      rows.map(function (row) {
        return '<tr><td class="mono">' + esc(row.rule_id) + '</td>' +
          '<td>' + esc(row.title || '') + '</td>' +
          '<td><span class="badge ' + (row.severity === 'P0' ? 'badge-danger'
            : (row.severity === 'P1' ? 'badge-warn' : 'badge-muted')) + '">' +
            esc(row.severity) + '</span></td>' +
          '<td class="num">' + esc(row.count) + '</td></tr>';
      }).join('') + '</tbody></table></div>';
  }

  function auditIssuesHTML(data, isAdmin) {
    const items = Array.isArray(data.issues) ? data.issues : [];
    const me = String((state.me && state.me.user) || '').toLowerCase();
    if (!items.length) {
      return emptyState({
        icon: 'audit',
        title: '没有规则命中',
        desc: '基线日之后没有扫到代码卫生问题；换仓库/账户过滤或先扫描待审计提交。',
      });
    }
    return '<div class="table-wrap cards-wrap"><table class="data cards"><thead><tr>' +
      '<th scope="col">时间</th><th scope="col">仓库</th><th scope="col">提交号</th><th scope="col">作者</th><th scope="col">规则</th><th scope="col">目录/依据</th>' +
      '<th scope="col">路径</th><th class="num">行</th><th scope="col">片段</th><th scope="col">状态</th><th class="cell-actions">操作</th>' +
      '</tr></thead><tbody>' + items.map(function (item) {
        const own = String(item.author || '').toLowerCase() === me;
        let actions = '';
        if (!item.waived) {
          if (own || isAdmin) {
            actions += '<button type="button" class="btn btn-sm btn-subtle" data-act="audit-appeal" ' +
              'data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) +
              '" data-rule="' + esc(item.rule_id) + '" data-path="' + esc(item.path) +
              '">申诉</button>';
          }
          if (isAdmin) {
            actions += ' <button type="button" class="btn btn-sm btn-primary" data-act="audit-waive" ' +
              'data-repo="' + esc(item.repo) + '" data-rev="' + esc(item.revision) +
              '" data-rule="' + esc(item.rule_id) + '" data-path="' + esc(item.path) +
              '">误报核销</button>';
          }
        } else {
          actions = '<span class="badge badge-muted">已核销</span>';
        }
        const note = item.actionable ? ''
          : ' <span class="badge badge-muted" title="工具链/第三方体积由上游决定，作者无法整改">无需整改</span>';
        return '<tr>' +
          '<td class="nowrap" data-label="时间">' + esc(fmtDateTime(item.date)) + '</td>' +
          '<td data-label="仓库">' + esc(item.repo) + '</td>' +
          '<td class="mono" data-label="提交号">r' + esc(item.revision) + '</td>' +
          '<td data-label="作者">' + esc(item.author) + '</td>' +
          '<td data-label="规则"><span class="badge ' + (item.severity === 'P0' ? 'badge-danger'
            : (item.severity === 'P1' ? 'badge-warn' : 'badge-muted')) + '">' +
            esc(item.severity) + '</span> ' + esc(item.rule_title) + note + '</td>' +
          '<td data-label="目录/依据">' +
            '<span class="badge badge-muted" title="目录类别：' + esc(item.category || 'other') +
            '">' + esc(item.category_label || item.category || '其他') + '</span>' +
            (item.why ? '<div class="muted small" title="' + esc(item.why) + '">' +
              esc(String(item.why).slice(0, 64)) +
              (String(item.why).length > 64 ? '…' : '') + '</div>' : '') +
          '</td>' +
          '<td class="mono" data-label="路径">' + esc(item.path || '—') + '</td>' +
          '<td class="num" data-label="行">' + (item.line ? esc(item.line) : '—') + '</td>' +
          '<td class="quality-msg mono" data-label="片段">' + esc(item.snippet || '—') + '</td>' +
          '<td data-label="状态">' + esc(item.status) + '</td>' +
          '<td class="cell-actions" data-label="操作">' + (actions || '—') + '</td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>' +
      (Number(data.issues_total) > items.length
        ? '<p class="muted small">仅显示 ' + items.length + ' / ' + data.issues_total + ' 条。</p>' : '');
  }

  function auditAppealsHTML(data) {
    const items = Array.isArray(data.pending_appeals) ? data.pending_appeals : [];
    if (!items.length) return emptyStateInline('没有待处理申诉', 'commit');
    return '<div class="table-wrap"><table class="data compact"><thead><tr>' +
      '<th scope="col">申诉时间</th><th scope="col">仓库</th><th scope="col">提交号</th><th scope="col">规则</th><th scope="col">作者</th><th scope="col">理由</th>' +
      '<th class="cell-actions">操作</th></tr></thead><tbody>' +
      items.map(function (item) {
        return '<tr>' +
          '<td class="nowrap">' + esc(fmtDateTime(item.created_at)) + '</td>' +
          '<td>' + esc(item.repo) + '</td>' +
          '<td class="mono">r' + esc(item.revision) + '</td>' +
          '<td>' + esc(item.rule_title || item.rule_id) + '</td>' +
          '<td>' + esc(item.author) + '</td>' +
          '<td class="quality-msg">' + esc(item.reason || '') + '</td>' +
          '<td class="cell-actions">' +
            '<button type="button" class="btn btn-sm btn-primary" data-act="audit-waive" ' +
              'data-id="' + esc(item.id) + '">确认误报</button> ' +
            '<button type="button" class="btn btn-sm btn-subtle" data-act="audit-reject" ' +
              'data-id="' + esc(item.id) + '">驳回</button></td></tr>';
      }).join('') + '</tbody></table></div>';
  }

  function auditReviewsHTML(data) {
    if (!data.review_enabled) return '';
    const reviews = Array.isArray(data.reviews) ? data.reviews : [];
    let body = '';
    if (!data.review_configured) {
      body = emptyStateInline('语义评审未配置（review 段缺 base_url/model/api_key），当前不调用模型', 'audit');
    } else if (!reviews.length) {
      body = emptyStateInline('还没有语义评审意见（只对关键模块提交调用模型）', 'commit');
    } else {
      body = reviews.map(function (review) {
        const issues = Array.isArray(review.issues) ? review.issues : [];
        const rows = issues.length ? issues.map(function (issue) {
          return '<li><code class="mono">' + esc(issue.path) + ':' + esc(issue.line) + '</code> ' +
            '<span class="badge badge-muted">' + esc(issue.severity) + '</span> ' +
            esc(issue.issue || '') + (issue.suggestion ? ' <span class="muted">建议：' +
              esc(issue.suggestion) + '</span>' : '') + '</li>';
        }).join('') : '<li class="muted">本次评审没有给出意见。</li>';
        return '<details class="diff-file"' + (reviews.length === 1 ? ' open' : '') + '>' +
          '<summary class="diff-file-head"><span class="diff-file-path">' +
            esc(review.repo) + ' r' + esc(review.revision) + '</span>' +
            '<span class="muted small">' + esc(review.model || '') +
            (review.truncated ? ' · 已截断' : '') +
            (review.error ? ' · 降级：' + esc(review.error) : '') + '</span></summary>' +
          '<ul class="review-issues">' + rows + '</ul></details>';
      }).join('');
    }
    return '<section class="panel" style="margin-top:16px"><div class="panel-head">' +
      '<div class="panel-head-main"><h2 class="panel-title">AI 评审意见（提示）</h2>' +
      '<span class="panel-sub">"AI 评审意见，不作判定依据"——不进入分数、不进入公示、不进入 commit_issue</span>' +
      '</div></div><div class="panel-body">' + body + '</div></section>';
  }

  function auditResultsHTML(data) {
    const isAdmin = !data.viewer;
    const mine = (auditFilters && auditFilters.mine) ? ' checked' : '';
    return auditBannerHTML(data) + auditSummaryHTML(data) +
      (isAdmin
        ? '<div class="filter-form" style="margin:12px 0">' +
          '<div class="field"><label class="field-label" for="audit-mode">公示模式</label>' +
          '<select id="audit-mode" class="input" data-audit-mode="1">' +
          (data.publish_modes || []).map(function (item) {
            return '<option value="' + esc(item.value) + '"' +
              (item.value === data.publish_mode ? ' selected' : '') + '>' +
              esc(item.label) + '</option>';
          }).join('') + '</select></div>' +
          '<div class="field form-submit"><button type="button" class="btn btn-subtle" ' +
            'data-act="audit-scan">扫描待审计提交（最多 10 条）</button></div></div>'
        : '') +
      '<label class="check small" style="margin:0 0 12px"><input type="checkbox" id="audit-mine"' +
        mine + '> 只看我的</label>' +
      (isAdmin || (data.by_author || []).length > 1
        ? '<section class="panel" style="margin-top:12px"><div class="panel-head">' +
          '<div class="panel-head-main"><h2 class="panel-title">按账户聚合</h2>' +
          '<span class="panel-sub">按 P0 数优先、分数升序排列；不按命中条数排名</span></div></div>' +
          '<div class="panel-body flush">' + auditAuthorsHTML(data) + '</div></section>' : '') +
      '<section class="panel" style="margin-top:16px"><div class="panel-head">' +
        '<div class="panel-head-main"><h2 class="panel-title">按规则聚合</h2>' +
        '<span class="panel-sub">用于发现高频问题类型</span></div></div>' +
        '<div class="panel-body flush">' + auditRulesHTML(data) + '</div></section>' +
      '<section class="panel" style="margin-top:16px"><div class="panel-head">' +
        '<div class="panel-head-main"><h2 class="panel-title">问题明细</h2>' +
        '<span class="panel-sub">规则脚本判定（可复现、可申诉）；敏感片段已脱敏</span></div></div>' +
        '<div class="panel-body flush">' + auditIssuesHTML(data, isAdmin) + '</div></section>' +
      (isAdmin ? '<section class="panel" style="margin-top:16px"><div class="panel-head">' +
          '<div class="panel-head-main"><h2 class="panel-title">待处理申诉</h2>' +
          '<span class="panel-sub">确认误报后该条命中不再计分（写审计）</span></div></div>' +
          '<div class="panel-body flush">' + auditAppealsHTML(data) + '</div></section>' : '') +
      auditReviewsHTML(data);
  }

  async function loadCommitAudit() {
    const box = document.getElementById('audit-results');
    if (!box || !auditFilters) return;
    box.innerHTML = skeletonTable(5);
    const token = routeToken;
    try {
      const data = await api(hygieneApiPath(auditFilters));
      if (token !== routeToken) return;
      auditReport = data;
      box.innerHTML = auditResultsHTML(data);
      const mode = document.getElementById('audit-mode');
      if (mode) {
        mode.addEventListener('change', async function () {
          try {
            await api('/commit-audit/publish-mode', { method: 'PUT', body: { mode: mode.value } });
            toast('公示模式已切换并写审计', 'success');
          } catch (err) {
            toast(failMessage(err), 'error');
          }
          await loadCommitAudit();
        });
      }
      const mineBox = document.getElementById('audit-mine');
      if (mineBox) {
        mineBox.addEventListener('change', function () {
          auditFilters = Object.assign({}, auditFilters, { mine: mineBox.checked });
          replaceHash(hygieneHash(auditFilters));
          loadCommitAudit();
        });
      }
    } catch (err) {
      if (token !== routeToken) return;
      box.innerHTML = inlineError(err);
    }
  }

  async function viewHygiene(route, token) {
    auditFilters = hygieneFiltersFromRoute(route);
    // 普通账户：只看本人数据（公示 self 阶段仅本人+管理员；aggregate/detail 也只展示自己的明细）。
    // 管理员专属区块（公示模式、扫描、待处理申诉、提交拦截统计）由 auditResultsHTML 的
    // data.viewer 与 loadPrecommitAudit 的 isAdminPlus 守卫隐藏，不会对普通账户发管理员请求。
    const viewer = !isAdminPlus();
    const subtitle = viewer
      ? '对提交内容本身做确定性体检：命中规则才有结论，每条都能看到路径、行号、脱敏片段与中文规则名。' +
        '你只能看到自己的命中明细；团队公示范围由管理员设置（当前公示模式见下方横幅）。'
      : '对提交内容本身做确定性体检：命中规则才有结论，每条都能看到路径、行号、脱敏片段与中文规则名，' +
        '可申诉、管理员可核销。<strong>语义评审只作提示，不作判定依据</strong>。' +
        '基线日之前的存量不追溯；分数 = 100 − Σ(P0=5/P1=2/P2=0)，"无需整改"条目不计分。';
    setView(
      pageHead('提交卫生', subtitle, refreshButton()) +
      '<div id="audit-results"></div>' +
      (viewer ? '' : '<div id="precommit-audit-panel"></div>')
    );
    await loadCommitAudit();
    if (!viewer) await loadPrecommitAudit();
  }

  function meHygienePanelHTML(data) {
    const summary = data.summary || {};
    const issues = (data.issues || []).filter(function (item) { return !item.waived; });
    const latest = issues[0];
    return '<section class="panel" style="margin-top:16px"><div class="panel-head">' +
      '<div class="panel-head-main"><h2 class="panel-title">我的提交卫生</h2>' +
      '<span class="panel-sub">规则脚本判定；语义评审只作提示</span></div>' +
      // 本人始终可看自己的提交卫生（self/aggregate/detail 三阶段都成立），不再是管理员专属入口。
      '<div class="panel-tools">' +
        '<a class="btn btn-sm btn-subtle" href="' +
          hashFor('hygiene', isAdminPlus() ? {} : { mine: '1' }) + '">' +
          (isAdminPlus() ? '查看全部' : '查看我的') + '</a>' +
      '</div></div>' +
      '<div class="panel-body"><div class="metric-grid">' +
      metricCard('卫生分', String(summary.score === undefined ? '—' : summary.score), 'shield',
        '100 − Σ权重') +
      metricCard('P0', String(summary.p0 || 0), 'alert', '必须清零') +
      metricCard('P1', String(summary.p1 || 0), 'audit', '当期整改') +
      metricCard('待整改', String(issues.filter(function (item) { return item.actionable; }).length),
        'commit', '不含“无需整改”') +
      '</div>' +
      (latest
        ? '<p class="small">最近一次问题提交：' + esc(latest.repo) + ' r' + esc(latest.revision) +
          ' · ' + esc(latest.rule_title || latest.rule_id) + ' · ' +
          esc(fmtDateTime(latest.date)) + '</p>'
        : '<p class="muted small">基线日之后本人没有代码卫生问题。</p>') +
      '</div></section>';
  }

  function openAuditAppeal(dataset) {
    const item = {
      repo: dataset.repo || '',
      revision: Number(dataset.rev) || 0,
      ruleId: dataset.rule || '',
      path: dataset.path || '',
    };
    openFormModal({
      title: '申诉规则命中：' + item.repo + ' r' + item.revision,
      subtitle: '误报/目录豁免/安全样例/历史遗留都可以申诉；管理员确认误报后该条不再计分。',
      submitText: '提交申诉',
      body: '<div class="field"><label class="field-label" for="audit-appeal-reason">理由（一句话）</label>' +
        '<textarea id="audit-appeal-reason" class="input" rows="3" maxlength="200" ' +
          'placeholder="例如：docs 下的示例密钥是文档样例，不是真实凭据"></textarea>' +
        '<p class="muted small">规则：' + esc(item.ruleId) + ' · 路径：' + esc(item.path || '—') + '</p></div>',
      async onSubmit({ form }) {
        const reason = String(form.querySelector('#audit-appeal-reason').value || '').trim();
        if (!reason) throw new Error('请填写申诉理由');
        await api('/commit-audit/appeal', {
          method: 'POST',
          body: { repo: item.repo, revision: item.revision, rule_id: item.ruleId,
                  path: item.path, reason: reason },
        });
        toast('已提交申诉，等待管理员处理', 'success');
        await loadCommitAudit();
      },
    });
  }

  function openAuditDecision(node, waive) {
    const isAppeal = Boolean(node.dataset.id);
    const message = isAppeal
      ? (waive ? '<p>确认后该条申诉通过，对应命中不再计分（写审计）。</p>'
               : '<p>驳回后该命中仍计入卫生分，作者可补充材料再申诉一次。</p>')
      : '<p>规则：' + esc(node.dataset.rule || '') + ' · 路径：' +
        esc(node.dataset.path || '—') + '</p><p>确认误报后该条命中不再计分（写审计）。</p>';
    openConfirmModal({
      title: (waive ? '确认误报核销' : '驳回申诉'),
      message: message,
      confirmText: waive ? '确认核销' : '驳回申诉',
      danger: !waive,
      async onConfirm() {
        await api('/commit-audit/waive', {
          method: 'POST',
          body: isAppeal
            ? { id: node.dataset.id, decision: waive ? 'waive' : 'reject' }
            : { repo: node.dataset.repo || '', revision: Number(node.dataset.rev) || 0,
                rule_id: node.dataset.rule || '', path: node.dataset.path || '',
                decision: waive ? 'waive' : 'reject' },
        });
        toast(waive ? '已核销该命中' : '已驳回申诉', 'success');
        await loadCommitAudit();
      },
    });
  }

  /* ======================================================================
   * rc21：权限变更预览（只读）
   *
   * 账户/组入口 → 抽屉：先看“现在能访问什么”（矩阵：repo × path × rw/ro/none + 命中来源），
   * 再填写拟变更（grant/revoke）→ 预览 before/after diff 与影响统计。
   * 只读：本页不落库、不写 authz；应用变更仍走现有授权流程。
   * ==================================================================== */
  const permPreviewState = { kind: 'user', name: '', data: null, grants: [], revokes: [], diff: null };

  function permAccessLabel(value) {
    return { rw: '读写', ro: '只读', none: '无权限' }[value] || value || '—';
  }

  function permLevelLabel(level, key) {
    if (key) return key + '（' + ({ user: '账户', group: '组', wildcard: '所有人' }[level] || level) + '）';
    return { inherit: '无显式规则', user: '账户规则', group: '组规则', wildcard: '通配规则' }[level] || (level || '—');
  }

  function permMatrixHTML(data) {
    const repos = Array.isArray(data.repos) ? data.repos : [];
    if (!repos.length) return emptyStateInline('没有可计算的仓库（或可管理范围为空）', 'repo');
    return repos.map(function (repo) {
      const counts = { rw: 0, ro: 0, none: 0 };
      (repo.paths || []).forEach(function (item) { counts[item.access] = (counts[item.access] || 0) + 1; });
      const rows = (repo.paths || []).map(function (item) {
        return '<tr><td class="mono small">' + esc(item.path) + '</td>' +
          '<td><span class="perm-access perm-' + esc(item.access) + '">' + esc(permAccessLabel(item.access)) + '</span></td>' +
          '<td class="small">' + esc(permLevelLabel(item.level, item.key)) + '</td>' +
          '<td class="mono small">' + esc(item.section || '—') + '</td></tr>';
      }).join('');
      return '<details class="diff-file"><summary class="diff-file-head">' +
        '<span class="diff-file-path">' + esc(repo.repo) + '</span>' +
        '<span class="muted small">读写 ' + counts.rw + ' / 只读 ' + counts.ro + ' / 无权限 ' + counts.none +
        '</span></summary><div class="table-wrap"><table class="data compact"><thead><tr>' +
        '<th scope="col">路径</th><th scope="col">生效权限</th><th scope="col">命中来源</th><th scope="col">规则 section</th></tr></thead><tbody>' +
        rows + '</tbody></table></div></details>';
    }).join('');
  }

  function permDiffHTML(diff) {
    if (!diff) return '';
    const stats = diff.stats || {};
    const items = diff.items || {};
    const kindLabel = { added: '新增可访问', removed: '移除可访问', upgraded: '权限提升', downgraded: '权限降低' };
    const sections = ['added', 'removed', 'upgraded', 'downgraded'].map(function (kind) {
      const rows = items[kind] || [];
      if (!rows.length) return '';
      return '<div class="perm-diff-group"><h3 class="perm-diff-title perm-' + kind + '">' +
        kindLabel[kind] + '（' + rows.length + '）</h3>' +
        '<div class="table-wrap"><table class="data compact"><thead><tr>' +
        '<th scope="col">仓库</th><th scope="col">路径</th><th scope="col">改前</th><th scope="col">改后</th><th scope="col">改后命中</th></tr></thead><tbody>' +
        rows.slice(0, 200).map(function (row) {
          return '<tr class="perm-diff-' + kind + '"><td>' + esc(row.repo) + '</td>' +
            '<td class="mono small">' + esc(row.path) + '</td>' +
            '<td>' + esc(permAccessLabel(row.before)) + '</td>' +
            '<td>' + esc(permAccessLabel(row.after)) + '</td>' +
            '<td class="small">' + esc(permLevelLabel(row.after_level, row.after_key)) + '</td></tr>';
        }).join('') + '</tbody></table></div></div>';
    }).join('');
    const unchanged = Number(stats.unchanged || 0);
    return '<div class="perm-diff-summary">影响仓库 <strong>' + esc(stats.repos || 0) +
      '</strong> 个、路径 <strong>' + esc(stats.paths || 0) + '</strong> 条；新增 ' +
      esc(stats.added || 0) + ' / 移除 ' + esc(stats.removed || 0) + ' / 提升 ' +
      esc(stats.upgraded || 0) + ' / 降低 ' + esc(stats.downgraded || 0) +
      (unchanged ? '；无变化 ' + unchanged + ' 条已折叠' : '') + '</div>' +
      (sections || '<p class="muted small">本次拟变更没有造成任何权限变化。</p>');
  }

  function permImpactHTML(diff) {
    const impact = (permPreviewState.data && permPreviewState.data.impact) || {};
    if (!diff) return '';
    const members = (impact.members || []).filter(function (item) { return item.changed_paths; });
    return '<div class="perm-impact">' +
      '<p>连带影响的其他账户：<strong>' + esc(impact.other_accounts || 0) + '</strong> 人</p>' +
      (members.length
        ? '<div class="table-wrap"><table class="data compact"><thead><tr><th scope="col">账户</th>' +
          '<th class="num">变化路径</th><th class="num">新增</th><th class="num">移除</th></tr></thead><tbody>' +
          members.slice(0, 20).map(function (item) {
            return '<tr><td>' + esc(item.user) + '</td><td class="num">' + esc(item.changed_paths) +
              '</td><td class="num">' + esc(item.added) + '</td><td class="num">' + esc(item.removed) + '</td></tr>';
          }).join('') + '</tbody></table></div>' : '') + '</div>';
  }

  function permDraftHTML(data) {
    const firstRepo = (data.repos && data.repos[0] && data.repos[0].repo) || '';
    return '<div class="perm-draft"><h3 class="perm-section-title">拟变更（只预览，不写入）</h3>' +
      '<div class="form-grid">' +
      '<div class="field"><label class="field-label" for="perm-repo">仓库</label><select id="perm-repo" class="input">' +
        (data.repos || []).map(function (repo) {
          return '<option value="' + esc(repo.repo) + '"' + (repo.repo === firstRepo ? ' selected' : '') + '>' +
            esc(repo.repo) + '</option>';
        }).join('') + '</select></div>' +
      '<div class="field"><label class="field-label" for="perm-path">路径（可手填新路径）</label>' +
      '<input id="perm-path" class="input mono" list="perm-path-options" value="/">' +
      '<datalist id="perm-path-options">' +
        ((data.repos && data.repos[0] && data.repos[0].paths) || []).map(function (item) {
          return '<option value="' + esc(item.path) + '"></option>';
        }).join('') + '</datalist></div>' +
      '<div class="field"><label class="field-label" for="perm-access">权限</label><select id="perm-access" class="input">' +
        '<option value="rw">读写</option><option value="r">只读</option><option value="none">拒绝（none）</option>' +
      '</select></div>' +
      '<div class="field form-submit"><button type="button" class="btn btn-primary btn-sm" data-act="perm-draft-add">加入拟变更</button>' +
        '<button type="button" class="btn btn-subtle btn-sm" data-act="perm-draft-clear">清空</button></div>' +
      '</div>' +
      '<div id="perm-draft-list" class="perm-draft-list">' +
        permDraftListHTML() + '</div>' +
      '<div class="btn-row" style="margin-top:8px">' +
        '<button type="button" class="btn btn-primary btn-sm" data-act="perm-preview-run">计算变更 diff</button>' +
        '<span class="muted small">只读预览：不会写入 authz，不落库</span></div></div>';
  }

  function permDraftListHTML() {
    const changes = permPreviewState.grants.concat(permPreviewState.revokes);
    if (!changes.length) return '<p class="muted small">还没有拟变更条目。选择仓库/路径/权限后点“加入拟变更”。</p>';
    return '<ul class="perm-draft-items">' + changes.map(function (item, index) {
      const isRevoke = item.__revoke;
      return '<li><code class="mono">' + esc(item.repo) + ' ' + esc(item.path) + '</code> ' +
        (isRevoke ? '移除规则' : '设为 ' + esc(permAccessLabel(item.access))) +
        ' <button type="button" class="link-btn" data-act="perm-draft-remove" data-index="' + index + '">移除</button></li>';
    }).join('') + '</ul>';
  }

  function permDrawerHTML(data) {
    const groups = (data.groups || []).length ? data.groups.map(function (g) { return '@' + g; }).join('、') : '（未加入任何组）';
    return '<div class="quality-banner"><strong>只读权限影响预览</strong>' +
      '<span>口径：空值=继承、显式 none=拒绝、账户 &gt; 组 &gt; 通配、最近 section 优先</span>' +
      (data.truncated ? '<span class="badge badge-warn">仓库超过 ' + esc(data.limit || 200) +
        ' 个，已截断（本次计算 ' + esc(data.computed_repos) + ' / ' + esc(data.total_repos) + '）</span>' : '') +
      '</div>' +
      '<p class="small">' + (permPreviewState.kind === 'group'
        ? '组级规则矩阵（' + esc(data.group || permPreviewState.name) + '，成员 ' +
          esc((data.members || []).length) + ' 人）；只算 @组 规则与通配，成员个人规则不计入。'
        : '账户 <strong>' + esc(permPreviewState.name) + '</strong> 的组：' + esc(groups) + '。') + '</p>' +
      '<h3 class="perm-section-title">生效权限矩阵（现在）</h3>' +
      permMatrixHTML(data) + permDraftHTML(data) + '<div id="perm-preview-result"></div>';
  }

  async function openPermissionPreview(kind, name) {
    permPreviewState.kind = kind;
    permPreviewState.name = name;
    permPreviewState.grants = [];
    permPreviewState.revokes = [];
    permPreviewState.diff = null;
    openDrawer({
      title: '权限影响预览：' + name,
      subtitle: '只读预览：看清“现在能访问什么、改完变成什么”，不会写入 authz',
      icon: 'shield',
      body: '<p class="muted" style="padding:16px">正在计算生效权限…</p>',
    });
    const path = kind === 'group'
      ? '/groups/' + enc(name) + '/effective-permissions'
      : '/accounts/' + enc(name) + '/effective-permissions';
    try {
      const data = await api(path);
      permPreviewState.data = data;
      const drawer = document.querySelector('#drawer-root .drawer-body');
      if (drawer) drawer.innerHTML = permDrawerHTML(data);
    } catch (err) {
      const drawer = document.querySelector('#drawer-root .drawer-body');
      if (drawer) drawer.innerHTML = inlineError(err);
    }
  }

  function refreshPermDraftList() {
    const box = document.getElementById('perm-draft-list');
    if (box) box.innerHTML = permDraftListHTML();
  }

  function addPermDraft() {
    const repo = (document.getElementById('perm-repo') || {}).value || '';
    const path = (document.getElementById('perm-path') || {}).value || '/';
    const access = (document.getElementById('perm-access') || {}).value || 'rw';
    if (!repo) { toast('请选择仓库', 'warn'); return; }
    permPreviewState.grants.push({ repo: repo, path: path.trim() || '/', access: access });
    refreshPermDraftList();
  }

  function removePermDraft(index) {
    const total = permPreviewState.grants.length;
    if (index < total) permPreviewState.grants.splice(index, 1);
    else permPreviewState.revokes.splice(index - total, 1);
    refreshPermDraftList();
  }

  function previewBasePath() {
    return permPreviewState.kind === 'group'
      ? '/groups/' + enc(permPreviewState.name) + '/permission-preview'
      : '/accounts/' + enc(permPreviewState.name) + '/permission-preview';
  }

  async function runPermissionPreview() {
    const result = document.getElementById('perm-preview-result');
    if (!result) return;
    if (!permPreviewState.grants.length && !permPreviewState.revokes.length) {
      toast('先加入至少一条拟变更', 'warn');
      return;
    }
    result.innerHTML = '<p class="muted" style="padding:12px">正在计算 diff…</p>';
    try {
      const data = await api(previewBasePath(), {
        method: 'POST',
        body: { grants: permPreviewState.grants,
                revokes: permPreviewState.revokes.map(function (item) {
                  return { repo: item.repo, path: item.path };
                }) },
      });
      permPreviewState.data = data;
      permPreviewState.diff = data.diff;
      result.innerHTML = '<h3 class="perm-section-title">变更 diff（改后）</h3>' +
        permDiffHTML(data.diff) + permImpactHTML(data.diff) +
        '<div class="btn-row" style="margin-top:10px">' +
        '<button type="button" class="btn btn-primary btn-sm" data-act="perm-preview-confirm">确认变更摘要</button></div>';
    } catch (err) {
      result.innerHTML = inlineError(err);
    }
  }

  function confirmPermissionSummary() {
    const diff = permPreviewState.diff;
    if (!diff) return;
    const stats = diff.stats || {};
    const peers = (permPreviewState.data && permPreviewState.data.impact || {}).other_accounts || 0;
    openConfirmModal({
      title: '变更摘要（只读预览）',
      message: '<p>本次拟变更影响 <strong>' + esc(stats.repos || 0) + '</strong> 个仓库、' +
        '<strong>' + esc(stats.paths || 0) + '</strong> 条路径：新增 ' + esc(stats.added || 0) +
        '、移除 ' + esc(stats.removed || 0) + '、提升 ' + esc(stats.upgraded || 0) +
        '、降低 ' + esc(stats.downgraded || 0) + '；连带影响其他账户 <strong>' +
        esc(peers) + '</strong> 人。</p><p class="muted small">这是只读预览，不会写入 authz；' +
        '正式变更请走仓库授权流程（保存前会再次显示该摘要）。</p>',
      confirmText: '知道了（未写入）',
      async onConfirm() {
        toast('只读预览：未写入 authz', 'success');
      },
    });
  }

  /* ======================================================================
   * rc23：提交前置拦截（只读）——守卫 JSONL 审计聚合 + 规范入口
   * ==================================================================== */
  async function loadPrecommitAudit() {
    const box = document.getElementById('precommit-audit-panel');
    if (!box) return;
    // 该聚合来自管理员端点；guard 之外再兜一层，避免任何路径对普通账户发起 403。
    if (!isAdminPlus()) { box.innerHTML = ''; return; }
    let data;
    try {
      data = await api('/precommit-audit/summary?days=7');
    } catch (err) {
      box.innerHTML = inlineError(err);
      return;
    }
    const summary = data.summary || {};
    const status = data.status || {};
    const rules = summary.rules || [];
    const recent = summary.recent || [];
    const ruleText = rules.length
      ? rules.map(function (item) { return '<span class="badge badge-muted">' + esc(item.rule) +
          '：' + esc(item.count) + '</span>'; }).join(' ')
      : '<span class="muted small">近 7 天没有命中记录</span>';
    const rows = recent.length
      ? '<div class="table-wrap"><table class="data compact"><thead><tr><th scope="col">时间</th><th scope="col">动作</th>' +
        '<th scope="col">仓库</th><th scope="col">模式</th><th scope="col">命中</th></tr></thead><tbody>' +
        recent.map(function (item) {
          const labels = (item.violations || []).map(function (v) { return v.rule; }).join('、');
          const badge = item.action === 'block' ? 'badge-danger'
            : (item.action === 'warn' ? 'badge-warn' : 'badge-muted');
          return '<tr><td class="small mono">' + esc(fmtDateTime(item.ts)) + '</td>' +
            '<td><span class="badge ' + badge + '">' + esc(item.action || '') + '</span></td>' +
            '<td class="mono small">' + esc(item.repo || '') + '</td>' +
            '<td class="small">' + esc(item.mode || '') + '</td>' +
            '<td class="small">' + esc(labels || '—') + '</td></tr>';
        }).join('') + '</tbody></table></div>'
      : '<p class="muted small" style="padding:10px">还没有守卫审计记录。安装并触发一次提交后这里会出现。</p>';
    box.innerHTML = '<section class="panel" style="margin-top:18px">' +
      '<div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">提交前置拦截（近 7 天）</h2>' +
      '<span class="panel-sub">只读聚合 · 默认 warn 只警告不阻断 · 规范见 docs/commit-message-guide.md</span></div></div>' +
      '<div class="panel-body"><div class="metric-grid">' +
      metricCard('拦截', String(summary.block || 0), 'shield', 'mode=block 命中') +
      metricCard('警告', String(summary.warn || 0), 'alert', 'warn 或 block 模式下的命中') +
      metricCard('放行', String(summary.pass || 0), 'check', '无命中') +
      metricCard('守卫异常', String(summary['fail-open'] || 0), 'activity', '已 fail-open 放行') +
      '</div><p class="small" style="margin:10px 0 4px">Top 规则：' + ruleText + '</p>' +
      '<p class="muted small">审计文件：' + esc(status.path || '') +
      (status.exists ? '' : '（不存在；尚未安装/触发前置拦截）') + '</p>' +
      rows + '</div></section>';
  }

  /* ======================================================================
   * rc24：仓库标签（自动推断待确认 / 人工确认·纠正·锁定）
   * ==================================================================== */
  const REPO_TAG_STATUS_LABEL = { pending: '待确认', confirmed: '已确认', deleted: '已删除' };

  function repoTagChipHTML(item, options) {
    const opts = options || {};
    const status = item.status || 'confirmed';
    const classes = ['repo-tag-chip', 'tag-cat-' + (item.category || '')];
    if (status === 'pending') classes.push('is-pending');
    if (item.locked) classes.push('is-locked');
    const label = status === 'pending' && opts.showPending !== false
      ? '待确认' : '';
    return '<span class="' + classes.join(' ') + '" title="' +
      esc((item.explain || '') + (item.locked ? '（已锁定，自动重算不覆盖）' : '')) + '">' +
      (item.locked ? ico('lock') + ' ' : '') + esc(item.tag) +
      (label ? ' <em class="tag-pending">' + label + '</em>' : '') + '</span>';
  }

  function repoTagChipsHTML(tags, options) {
    const list = Array.isArray(tags) ? tags.filter(function (item) { return item.status !== 'deleted'; }) : [];
    if (!list.length) return '<span class="muted small">暂无标签</span>';
    return list.map(function (item) { return repoTagChipHTML(item, options); }).join(' ');
  }

  async function loadRepoTagsForList() {
    const holders = Array.from(document.querySelectorAll('[data-repo-tags]'));
    if (!holders.length) return;
    let data;
    try {
      data = await api('/repo-tags');
    } catch (err) {
      holders.forEach(function (box) { box.innerHTML = ''; });
      return;
    }
    const grouped = data.grouped || {};
    const byRepo = {};
    Object.keys(grouped).forEach(function (category) {
      (grouped[category] || []).forEach(function (row) {
        if (row.status === 'deleted') return;
        (byRepo[row.repo] = byRepo[row.repo] || []).push(row);
      });
    });
    holders.forEach(function (box) {
      const name = box.dataset.repoTags || '';
      box.innerHTML = repoTagChipsHTML(byRepo[name] || []);
    });
  }

  async function loadRepoTagsPanel(repoName) {
    const panel = document.getElementById('repo-tags-panel');
    if (!panel) return;
    let data;
    try {
      data = await api('/repo-tags?repo=' + encodeURIComponent(repoName));
    } catch (err) {
      panel.innerHTML = inlineError(err);
      return;
    }
    const labels = data.category_labels || {};
    const tags = data.tags || [];
    const grouped = {};
    tags.filter(function (item) { return item.status !== 'deleted'; }).forEach(function (item) {
      (grouped[item.category] = grouped[item.category] || []).push(item);
    });
    const admin = can('manage_users');
    const groups = Object.keys(labels).map(function (category) {
      const list = grouped[category] || [];
      return '<div class="repo-tag-group"><span class="repo-tag-group-label">' + esc(labels[category]) +
        '</span><div class="repo-tag-group-body">' +
        (list.length ? list.map(function (item) { return repoTagChipHTML(item); }).join(' ') :
          '<span class="muted small">待推断/未设置</span>') +
        (admin || (category === 'customer' && can('create'))
          ? '<button type="button" class="link-btn" data-act="repo-tag-add" data-repo="' +
            esc(repoName) + '" data-category="' + esc(category) + '">+ 添加</button>' : '') +
        '</div></div>';
    }).join('');
    const actions = tags.filter(function (item) { return item.status !== 'deleted'; }).map(function (item) {
      return '<li class="repo-tag-manage"><span class="mono small">' + esc(labels[item.category] || item.category) +
        '：' + esc(item.tag) + '</span> <span class="badge ' +
        (item.status === 'pending' ? 'badge-warn' : 'badge-ok') + '">' +
        esc(REPO_TAG_STATUS_LABEL[item.status] || item.status) + '</span> ' +
        (item.locked ? '<span class="badge badge-muted">已锁定</span> ' : '') +
        (admin ? [
          item.status === 'pending' ? '<button type="button" class="link-btn" data-act="repo-tag-confirm" data-repo="' + esc(repoName) + '" data-tag="' + esc(item.tag) + '" data-category="' + esc(item.category) + '">确认</button>' : '',
          '<button type="button" class="link-btn" data-act="repo-tag-lock" data-repo="' + esc(repoName) + '" data-tag="' + esc(item.tag) + '" data-category="' + esc(item.category) + '" data-locked="' + (item.locked ? '1' : '0') + '">' + (item.locked ? '解锁' : '锁定') + '</button>',
          '<button type="button" class="link-btn" data-act="repo-tag-edit" data-repo="' + esc(repoName) + '" data-tag="' + esc(item.tag) + '" data-category="' + esc(item.category) + '">纠正</button>',
          '<button type="button" class="link-btn" data-act="repo-tag-delete" data-repo="' + esc(repoName) + '" data-tag="' + esc(item.tag) + '" data-category="' + esc(item.category) + '">删除</button>',
        ].join(' ') : '') + '</li>';
    }).join('');
    panel.innerHTML = '<section class="panel" id="repo-tags-panel-inner"><div class="panel-head"><div class="panel-head-main">' +
      '<h2 class="panel-title">标签</h2><span class="panel-sub">自动推断默认「待确认」；确认/锁定后重算不覆盖；客户标签只能人工添加</span></div>' +
      (can('manage_users') ? '<button type="button" class="btn btn-subtle btn-sm" data-act="repo-tag-rebuild">重算标签</button>' : '') +
      '</div><div class="panel-body">' + groups +
      '<details class="repo-tag-manage-box"><summary>管理标签（确认/纠正/锁定/删除）</summary><ul class="repo-tag-manage-list">' +
      (actions || '<li class="muted small">暂无自动标签（等待后台重算或手动添加）</li>') +
      '</ul></details></div></section>';
  }

  async function repoTagAction(repoName, action, tag, category, extra) {
    const body = { repo: repoName, action: action, tag: tag || '', category: category || '' };
    if (extra) Object.assign(body, extra);
    try {
      await api('/repo-tags', { method: 'POST', body: body });
      toast('标签已更新：' + action, 'success');
      await loadRepoTagsPanel(repoName);
    } catch (err) {
      toast(err.message || '标签更新失败', 'error');
    }
  }

  function openRepoTagPrompt(repoName, category, options) {
    const opts = options || {};
    openFormModal({
      title: opts.title || '添加标签',
      subtitle: '仓库：' + repoName + ' · 类别：' + category,
      submitText: '保存',
      body: '<div class="field"><label class="field-label" for="repo-tag-input">标签值</label>' +
        '<input id="repo-tag-input" class="input" maxlength="40" value="' + esc(opts.value || '') + '" placeholder="例如 客户名称 / 更正后的系列型号"></div>' +
        '<p class="field-hint">人工添加/纠正的标签为「已确认」；可再锁定，防止自动重算覆盖。</p>',
      async onSubmit({ form }) {
        const value = String((form.querySelector('#repo-tag-input') || {}).value || '').trim();
        if (!value) { toast('标签值不能为空', 'warn'); return; }
        await repoTagAction(repoName, opts.correct ? 'correct' : 'add', value, category,
          opts.correct ? { old_tag: opts.value || '' } : {});
        closeModal(true);
      },
    });
  }

  function repoTagRebuild() {
    api('/repo-tags/rebuild', { method: 'POST', body: {} }).then(function (data) {
      toast(data.started ? '已开始重算标签（后台）' : '标签重算已在运行', data.started ? 'success' : 'warn');
    }).catch(function (err) { toast(err.message || '重算失败', 'error'); });
  }

  /* ======================================================================
   * rc25：质量周报（站内，无外部推送）
   * ==================================================================== */
  function qualityPct(value, sampleOk) {
    if (value === null || value === undefined) return '—';
    if (sampleOk === false) return '<span class="muted small">样本不足</span>';
    return Number(value).toFixed(1) + '%';
  }

  function qualityWeekParam(route) {
    return String(route.query.get('week') || 'this');
  }

  async function viewQualityReport(route, token) {
    const week = qualityWeekParam(route);
    setView(pageHead('质量周报', '每周一 0 点生成上一周快照；站内公示，无邮件/钉钉推送。', refreshButton()) +
      loadingView('正在计算质量周报…', { cards: false }));
    let data;
    try {
      data = await api('/quality-report?week=' + encodeURIComponent(week));
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('质量周报') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const totals = data.totals || {};
    const cmp = data.comparison || {};
    const prev = cmp.previous || {};
    const authors = data.per_author || [];
    const rules = data.per_rule || [];
    const delta = Number(cmp.low_delta || 0);
    const trend = delta > 0 ? '▲ +' + delta : (delta < 0 ? '▼ ' + delta : '持平');
    const trendClass = delta > 0 ? 'badge-danger' : (delta < 0 ? 'badge-ok' : 'badge-muted');
    const weekSelector = '<div class="btn-row" style="margin-bottom:12px">' +
      '<button type="button" class="btn btn-sm ' + (week === 'this' ? 'btn-primary' : 'btn-subtle') +
        '" data-act="quality-week" data-week="this">本周</button>' +
      '<button type="button" class="btn btn-sm ' + (week === 'last' ? 'btn-primary' : 'btn-subtle') +
        '" data-act="quality-week" data-week="last">上周</button>' +
      '<input id="quality-week-date" class="input" type="date" style="max-width:180px" value="' +
        esc(String(data.week_start || '')) + '" aria-label="选择周">' +
      '<button type="button" class="btn btn-sm btn-subtle" data-act="quality-week-date">查看该周</button>' +
      '<button type="button" class="btn btn-sm btn-subtle" data-act="quality-report-export">导出 CSV</button>' +
      (can('manage_users')
        ? '<button type="button" class="btn btn-sm btn-subtle" data-act="quality-generate" data-week="' +
          esc(week) + '">立即生成快照</button>' : '') +
      '<span class="muted small">' + esc(data.week_label || '') +
      ' · ' + (data.source === 'snapshot' ? '快照（历史只读）' : '实时计算') + '</span></div>';
    const authorRows = authors.length ? authors.map(function (item) {
      return '<tr><td>' + esc(item.author) + '</td><td class="num">' + esc(item.judged) +
        '</td><td class="num">' + esc(item.low) + '</td><td class="num">' +
        qualityPct(item.judged_low_percent, item.judged >= 10) + '</td></tr>';
    }).join('') : '<tr><td colspan="4" class="muted small">本周没有按作者数据</td></tr>';
    const ruleRows = rules.length ? rules.map(function (item) {
      return '<tr><td class="mono small">' + esc(item.rule_id) + '</td><td>' +
        esc(item.severity || '') + '</td><td class="num">' + esc(item.count) + '</td></tr>';
    }).join('') : '<tr><td colspan="3" class="muted small">本周没有规则命中</td></tr>';
    setView(pageHead('质量周报', '每周一 0 点生成上一周快照；站内公示，无邮件/钉钉推送。', refreshButton()) +
      weekSelector +
      '<div class="metric-grid">' +
      metricCard('判定样本', String(totals.judged || 0), 'check', '本周已判定提交数') +
      metricCard('低质量', String(totals.low || 0) +
        (totals.low_percent === null ? ' <span class="muted small">样本不足</span>'
                                     : ' <span class="muted small">' + Number(totals.low_percent).toFixed(1) + '%</span>'),
        'alert', '与上周 <span class="badge ' + trendClass + '">' + esc(trend) + '</span>', true) +
      metricCard('误报率', qualityPct(totals.false_positive_rate, true),
        'shield', '确认误报 ' + esc(totals.appeal_waived) + ' / 已处理 ' + esc(totals.appeal_handled) + '（分母 0 显示 —）') +
      metricCard('申诉处理率', qualityPct(totals.appeal_handled_rate, true),
        'activity', '已处理 ' + esc(totals.appeal_handled) + ' / 已提交 ' + esc(totals.appeal_submitted)) +
      metricCard('当前挂账', String(totals.pending_total || 0), 'clock',
        '本周新增 ' + esc(totals.pending_added) + '（上周 ' + esc(prev.low || 0) + '）') +
      '</div>' +
      '<p class="muted small">与上周对比：低质量 ' + esc(prev.low || 0) + ' → ' +
        esc(totals.low || 0) + '（' + trend + '）；低质量占比 ' +
        qualityPct(totals.low_percent, totals.sample_sufficient) + '，上周 ' +
        qualityPct(prev.low_percent, true) + '</p>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main">' +
      '<h2 class="panel-title">按作者 Top</h2><span class="panel-sub">只给计数与占比；样本 &lt;10 不显示百分比</span></div></div>' +
      '<div class="panel-body flush"><div class="table-wrap"><table class="data compact"><thead><tr>' +
      '<th scope="col">作者</th><th class="num">判定</th><th class="num">低质量</th><th class="num">占比</th></tr></thead><tbody>' +
      authorRows + '</tbody></table></div></div></section>' +
      '<section class="panel" style="margin-top:16px"><div class="panel-head"><div class="panel-head-main">' +
      '<h2 class="panel-title">按规则 Top</h2><span class="panel-sub">来自提交卫生规则引擎的命中</span></div></div>' +
      '<div class="panel-body flush"><div class="table-wrap"><table class="data compact"><thead><tr>' +
      '<th scope="col">规则</th><th scope="col">级别</th><th class="num">次数</th></tr></thead><tbody>' + ruleRows +
      '</tbody></table></div></div></section>');
  }

  async function loadHomeInspectCard() {
    // 巡检接口只对 admin/superadmin 开放：普通账户直接跳过，避免首页触发 403 管理员接口
    if (!isAdminPlus()) return;
    const view = document.getElementById('view');
    if (!view) return;
    let data;
    try {
      data = await api('/system/inspect');
    } catch (err) {
      return;
    }
    if (!data || !data.available) return;
    const badge = data.ok
      ? '<span class="badge badge-ok">正常</span>'
      : '<span class="badge badge-danger">有异常</span>';
    const sum = data.checks_summary || {};
    const card = '<section class="panel" style="margin-bottom:14px"><div class="panel-head">' +
      '<div class="panel-head-main"><h2 class="panel-title">最近巡检</h2>' +
      '<span class="panel-sub">' + esc(data.checked_at || '') + ' · 每日 08:00 只读巡检</span></div>' +
      '<button type="button" class="panel-link" data-act="nav" data-nav="system">系统健康 ' +
      ico('chevron-right') + '</button></div><div class="panel-body"><div class="metric-grid">' +
      metricCard('结论', badge, 'shield', '失败项 ' + esc(data.failure_count || 0) + ' 个') +
      metricCard('钩子守卫', String((sum.hooks_guard_current || 0) + '/' + (sum.hooks_total || 0)),
        'check', '当前版本守卫覆盖') +
      metricCard('审计', String(sum.audit_total || 0), 'audit', '近 24h ' + esc(sum.audit_24h || 0) + ' 条') +
      metricCard('巡检版本', esc(data.version || '—'), 'commit', '巡检时控制台版本') +
      '</div>' +
      ((data.failures || []).length
        ? '<ul class="small" style="margin:8px 0 0 18px">' + data.failures.slice(0, 5).map(function (item) {
            return '<li>' + esc(item.check || '') + '：' + esc(item.message || '') + '</li>';
          }).join('') + '</ul>'
        : '') +
      '</div></section>';
    view.insertAdjacentHTML('afterbegin', card);
  }

  async function loadHomeQualityCard() {
    const view = document.getElementById('view');
    if (!view) return;
    let data;
    try {
      data = await api('/quality-report/summary');
    } catch (err) {
      return;
    }
    const delta = Number(data.trend || 0);
    const trend = delta > 0 ? '▲ +' + delta : (delta < 0 ? '▼ ' + delta : '持平');
    const card = '<section class="panel" style="margin-bottom:14px"><div class="panel-head">' +
      '<div class="panel-head-main"><h2 class="panel-title">本周质量</h2>' +
      '<span class="panel-sub">' + esc(data.week_start || '') + ' ~ ' + esc(data.week_end || '') +
      ' · 站内周报，无外部推送</span></div>' +
      '<button type="button" class="panel-link" data-act="quality-week" data-week="this">查看周报 ' +
      ico('chevron-right') + '</button></div><div class="panel-body"><div class="metric-grid">' +
      metricCard('低质量', String(data.low || 0) +
        (data.low_percent === null ? ' <span class="muted small">样本不足</span>'
                                   : ' <span class="muted small">' + Number(data.low_percent).toFixed(1) + '%</span>'),
        'alert', '本周判定 ' + esc(data.judged || 0) + ' 条') +
      metricCard('挂账', String(data.pending_total || 0), 'clock', '本周新增 ' + esc(data.pending_added)) +
      metricCard('误报率', qualityPct(data.false_positive_rate, true), 'shield', '分母 0 显示 —') +
      metricCard('趋势', trend, 'activity', '与上周低质量数对比') +
      '</div></div></section>';
    view.insertAdjacentHTML('afterbegin', card);
  }

  async function loadMeQualityPending() {
    const view = document.getElementById('view');
    if (!view) return;
    let data;
    try {
      data = await api('/quality-report/mine?limit=3');
    } catch (err) {
      return;
    }
    const items = data.items || [];
    const rows = items.length ? items.map(function (item) {
      return '<div class="row-line"><span class="mono">' + esc(item.repo) + ' r' + esc(item.revision) +
        '</span><span class="muted small">' + esc(fmtDateTime(item.judged_at)) +
        (item.rules && item.rules.length ? ' · ' + esc(item.rules.join('、')) : '') + '</span></div>';
    }).join('') : '<p class="muted small">无挂账</p>';
    const html = '<section class="panel" style="margin-bottom:16px" id="me-quality-pending">' +
      '<div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">我的提交挂账</h2>' +
      '<span class="panel-sub">本人未核销的低质量提交（近 3 条）</span></div></div>' +
      '<div class="panel-body"><p>当前挂账 <strong>' + esc(data.count || 0) + '</strong> 条</p></div>' +
      '<div class="panel-body flush">' + rows + '</div></section>';
    view.insertAdjacentHTML('afterbegin', html);
  }

  /* ======================================================================
   * rc26：产品资料完整性看板（产品仓 × 7 类，三态可解释）
   * ==================================================================== */
  const DOC_STATUS_CLASS = { '有': 'doc-have', '缺': 'doc-miss', '不适用': 'doc-na' };

  function docCellHTML(repo, key, cell, label) {
    const status = cell.status || '缺';
    return '<button type="button" class="doc-cell ' + (DOC_STATUS_CLASS[status] || '') +
      '" data-act="doc-cell" data-repo="' + esc(repo) + '" data-category="' + esc(key) +
      '" title="' + esc(label + '：' + status +
        (cell.matched && cell.matched.length ? '（匹配 ' + cell.matched.length + ' 个文件）' : '')) +
      '">' + esc(status) + '</button>';
  }

  function docCompletenessMatrixHTML(data) {
    const categories = data.categories || [];
    const repos = data.repos || [];
    const canMarkCert = can('manage_users');
    const rows = repos.map(function (item) {
      const certRequired = !!((item.attributes || {}).cert_required);
      return '<tr data-doc-repo="' + esc(item.repo) + '" data-doc-kind="' + esc(item.kind) +
        '" data-doc-missing="' + esc(item.missing) + '">' +
        '<td class="doc-repo-cell"><strong>' + esc(item.repo) + '</strong>' +
        (item.kind === '模板仓' ? ' <span class="badge badge-muted">模板仓</span>' : '') +
        '<div class="muted small">真实文件 ' + esc(item.real_files) + ' · 缺口 ' + esc(item.missing) + '</div>' +
        (canMarkCert
          ? '<label class="check-inline small" title="认证资料默认不计入完整度；勾选后本仓才统计认证资料"><input type="checkbox" ' +
            'data-act="doc-cert" data-repo="' + esc(item.repo) + '"' + (certRequired ? ' checked' : '') +
            '> 需要认证</label>'
          : '') + '</td>' +
        categories.map(function (category) {
          return '<td>' + docCellHTML(item.repo, category.key,
            (item.categories || {})[category.key] || {}, category.label) + '</td>';
        }).join('') +
        '<td class="num mono">' + (item.completeness === null || item.completeness === undefined
          ? '—' : item.completeness === undefined ? '—' : item.completeness + '%') + '</td></tr>';
    }).join('');
    return '<div class="table-wrap"><table class="data doc-matrix"><thead><tr>' +
      '<th scope="col">仓库</th>' + categories.map(function (item) {
        return '<th class="doc-col">' + esc(item.label) + (item.optional ? '' : '') + '</th>';
      }).join('') + '<th class="num">完整度</th></tr></thead><tbody>' + rows +
      '</tbody></table></div>';
  }

  async function viewDocCompleteness(route, token) {
    setView(pageHead('产品资料完整性', '产品仓 × 7 类资料三态；判定来自文件索引，每格可展开看匹配文件与缺口。',
      '<a class="btn btn-sm btn-subtle" href="' + API_ROOT +
      '/doc-completeness/export" data-act="doc-export">' + ico('download') + ' 导出 CSV</a>') +
      loadingView('正在加载资料完整性…', { cards: false }));
    let data;
    try {
      data = await api('/doc-completeness');
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('产品资料完整性') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    state.docBoard = data;
    const summary = data.summary || {};
    const gaps = (summary.top_gaps || []).map(function (item) {
      return '<span class="badge badge-warn">' + esc(item.label) + ' 缺 ' + esc(item.count) + '</span>';
    }).join(' ') || '<span class="muted small">暂无缺口</span>';
    let body;
    if (!summary.index_ready) {
      body = emptyState({ icon: 'refresh', title: '文件索引构建中',
                          desc: '资料完整性依赖全库文件索引；索引完成后这里会自动有数据。' });
    } else if (!(data.repos || []).length) {
      body = emptyState({ icon: 'folder', title: '没有产品仓',
                          desc: '只统计仓名 ^26\\\\d{3}_ 的产品仓；非产品仓不在看板范围。' });
    } else {
      body = '<section class="panel"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">资料矩阵</h2><span class="panel-sub">有=绿 / 缺=红 / 不适用=灰；点击单元格看匹配明细</span></div>' +
        (can('manage_users') ? '<button type="button" class="btn btn-sm btn-subtle" data-act="doc-recalc">重算</button>' : '') +
        '</div><div class="panel-body"><div class="btn-row" style="margin-bottom:10px">' +
        '<label class="check-inline"><input type="checkbox" id="doc-filter-gap"> 只看有缺口的仓</label>' +
        '<label class="check-inline"><input type="checkbox" id="doc-filter-template"> 只看模板仓</label>' +
        '<span class="muted small" id="doc-filter-count"></span></div>' +
        docCompletenessMatrixHTML(data) + '</div></section>' +
        '<section class="panel" id="doc-cell-detail" style="margin-top:16px"></section>';
    }
    setView(pageHead('产品资料完整性', '产品仓 × 7 类资料三态；判定来自文件索引，每格可展开看匹配文件与缺口。',
      '<a class="btn btn-sm btn-subtle" href="' + API_ROOT +
      '/doc-completeness/export" data-act="doc-export">' + ico('download') + ' 导出 CSV</a>') +
      '<div class="metric-grid">' +
      metricCard('产品仓', String(summary.product_repos || 0), 'repo', '模板仓 ' + esc(summary.template_repos || 0) + ' 个单列') +
      metricCard('平均完整度', summary.average_completeness === null ? '—' : summary.average_completeness + '%', 'check', '有 ÷ 适用类别') +
      metricCard('缺口最多', (summary.top_gaps && summary.top_gaps.length) ? esc(summary.top_gaps[0].label) : '—', 'alert', '按缺类别统计') +
      metricCard('最近重算', summary.last_run ? fmtDateTime(summary.last_run) : '—', 'clock', '每日随文件索引增量') +
      '</div><div class="chip-row" style="margin:8px 0">' + gaps + '</div>' + body);
    const applyFilter = function () {
      const onlyGap = !!(document.getElementById('doc-filter-gap') || {}).checked;
      const onlyTemplate = !!(document.getElementById('doc-filter-template') || {}).checked;
      let shown = 0;
      Array.from(document.querySelectorAll('tr[data-doc-repo]')).forEach(function (row) {
        const gap = Number(row.dataset.docMissing || 0) > 0;
        const template = row.dataset.docKind === '模板仓';
        const visible = (!onlyGap || gap) && (!onlyTemplate || template);
        row.hidden = !visible;
        if (visible) shown += 1;
      });
      const count = document.getElementById('doc-filter-count');
      if (count) count.textContent = '显示 ' + shown + ' 个仓库';
    };
    Array.from(document.querySelectorAll('#doc-filter-gap, #doc-filter-template')).forEach(function (box) {
      box.addEventListener('change', applyFilter);
    });
    applyFilter();
  }

  function docCellDetailHTML(repoName, categoryKey) {
    const board = state.docBoard || {};
    const repo = (board.repos || []).find(function (item) { return item.repo === repoName; }) || {};
    const category = (board.categories || []).find(function (item) { return item.key === categoryKey; }) || {};
    const cell = (repo.categories || {})[categoryKey] || {};
    const status = cell.status || '缺';
    const matched = cell.matched || [];
    let hint = '';
    if (status === '有') {
      hint = '<p class="muted small">匹配到 ' + matched.length + ' 个文件：</p><ul class="doc-file-list">' +
        matched.map(function (path) { return '<li class="mono small">' + esc(path) + '</li>'; }).join('') + '</ul>';
    } else if (status === '缺') {
      hint = '<p class="muted small">未匹配到该类资料。缺失提示：' +
        esc((category.label || '') ) + '。可展开其他仓库对照，或到该仓补齐后重算。</p>';
    } else {
      hint = '<p class="muted small">该类别被人工标注为「不适用」，不计入完整度。</p>';
    }
    const canOverride = can('manage_users');
    return '<div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">' +
      esc(repoName) + ' · ' + esc(category.label || categoryKey) +
      ' · <span class="badge ' + (status === '有' ? 'badge-ok' : status === '缺' ? 'badge-danger' : 'badge-muted') +
      '">' + esc(status) + '</span></h2><span class="panel-sub">查看匹配明细（不黑箱）</span></div></div>' +
      '<div class="panel-body">' + hint +
      (canOverride && status !== '有'
        ? '<button type="button" class="btn btn-sm btn-subtle" data-act="doc-override" data-repo="' +
          esc(repoName) + '" data-category="' + esc(categoryKey) + '" data-not-applicable="' +
          (status === '不适用' ? '0' : '1') + '">' +
          (status === '不适用' ? '恢复自动判定' : '标为不适用（不计入完整度）') + '</button>'
        : '') + '</div>';
  }

  /* ======================================================================
   * rc27：交付就绪度（复用 rc26 资料规则，只回答能否交付/转生产）
   * ==================================================================== */
  const DELIVERY_BADGE = { '就绪': 'badge-ok', '有缺口': 'badge-warn', '未启动': 'badge-muted' };

  async function viewDeliveryReadiness(route, token) {
    setView(pageHead('交付就绪度', '复用产品资料完整性的 7 类规则：必需资料齐 + 生产 HEX 命名可发布才算就绪。',
      '<a class="btn btn-sm btn-subtle" href="' + API_ROOT +
      '/delivery-readiness/export" data-act="delivery-export">' + ico('download') + ' 导出 CSV</a>') +
      loadingView('正在加载交付就绪度…', { cards: false }));
    let data;
    try {
      data = await api('/delivery-readiness');
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('交付就绪度') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    state.deliveryBoard = data;
    const summary = data.summary || {};
    const repos = data.repos || [];
    const categories = data.categories || [];
    const required = data.required || [];
    let body;
    if (!summary.index_ready) {
      body = emptyState({ icon: 'refresh', title: '文件索引构建中',
                          desc: '交付就绪度依赖全库文件索引；索引完成后这里会自动有数据。' });
    } else if (!repos.length) {
      body = emptyState({ icon: 'folder', title: '没有产品仓',
                          desc: '只统计仓名 ^26\\\\d{3}_ 的产品仓；非产品仓不在范围。' });
    } else {
      const rows = repos.map(function (item) {
        const hexNote = item.hex_total
          ? 'HEX ' + item.hex_total + ' 个，合格 ' + item.hex_ready
          : '无生产 HEX';
        const problems = (item.missing || []).concat(item.hex_problems || []);
        return '<tr data-delivery-repo="' + esc(item.repo) + '" data-delivery-status="' +
          esc(item.status) + '"><td><strong>' + esc(item.repo) + '</strong>' +
          (item.kind === '模板仓' ? ' <span class="badge badge-muted">模板仓</span>' : '') + '</td>' +
          '<td><span class="badge ' + (DELIVERY_BADGE[item.status] || 'badge-muted') + '">' +
          esc(item.status) + '</span></td>' +
          '<td class="small">' + (problems.length
            ? esc(problems.join('；')) : '<span class="muted">无缺口</span>') +
          (item.not_applicable && item.not_applicable.length
            ? '<div class="muted small">不适用：' + esc(item.not_applicable.join('、')) + '</div>' : '') +
          '</td><td class="small">' + esc(hexNote) +
          (item.hex && item.hex.length
            ? '<details><summary class="muted small">解析明细</summary><ul class="doc-file-list">' +
              item.hex.map(function (hex) {
                return '<li class="mono small">' + esc(hex.file) + '<br>HW=' +
                  esc(hex.hw || '—') + ' SW=' + esc(hex.sw || '—') + ' SUM=' +
                  esc(hex.sum || '—') + (hex.date ? ' · ' + esc(hex.date) : '') +
                  (hex.missing && hex.missing.length ? ' · 问题：' + esc(hex.missing.join('、')) : '') +
                  '</li>';
              }).join('') + '</ul></details>' : '') + '</td></tr>';
      }).join('');
      const configBox = can('manage_users')
        ? '<details class="repo-tag-manage-box"><summary>必需类别配置（管理员）</summary>' +
          '<div class="chip-row" style="margin:8px 0">' + categories.map(function (item) {
            return '<label class="check-inline"><input type="checkbox" class="delivery-required" value="' +
              esc(item.key) + '"' + (required.indexOf(item.key) >= 0 ? ' checked' : '') + '> ' +
              esc(item.label) + (item.key === 'hardware' ? '（开发侧）' : '') + '</label>';
          }).join('') + '</div>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="delivery-config-save">保存必需类别并重算</button>' +
          '<p class="field-hint">默认必需：项目/需求/承认书、BOM、生产 HEX、测试标准/记录、异常/变更、认证；' +
          '硬件设计与位号图默认可选。</p></details>'
        : '';
      body = '<section class="panel"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">产品仓交付状态</h2><span class="panel-sub">就绪 = 必需资料齐 + 至少一个 HEX 命名可解析 HW/SW/SUM</span></div>' +
        (can('manage_users') ? '<button type="button" class="btn btn-sm btn-subtle" data-act="delivery-recalc">重算</button>' : '') +
        '</div><div class="panel-body"><div class="btn-row" style="margin-bottom:10px">' +
        '<label class="check-inline"><input type="checkbox" id="delivery-filter-gap"> 只看未就绪</label>' +
        '<span class="muted small" id="delivery-filter-count"></span></div>' +
        '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">仓库</th><th scope="col">状态</th>' +
        '<th scope="col">缺什么 / 问题</th><th scope="col">生产 HEX</th></tr></thead><tbody>' + rows +
        '</tbody></table></div>' + configBox + '</div></section>';
    }
    setView(pageHead('交付就绪度', '复用产品资料完整性的 7 类规则：必需资料齐 + 生产 HEX 命名可发布才算就绪。',
      '<a class="btn btn-sm btn-subtle" href="' + API_ROOT +
      '/delivery-readiness/export" data-act="delivery-export">' + ico('download') + ' 导出 CSV</a>') +
      '<div class="metric-grid">' +
      metricCard('就绪', String(summary.ready || 0), 'check', '可交付/可转生产') +
      metricCard('有缺口', String(summary.gap || 0), 'alert', '至少一类必需缺或 HEX 命名不合格') +
      metricCard('未启动', String(summary.not_started || 0), 'folder', '必需资料一个都没有（含模板仓）') +
      metricCard('产品仓', String(summary.total || 0), 'repo', '模板仓 ' + esc(summary.template_repos || 0) + ' 个') +
      '</div>' + body);
    const applyFilter = function () {
      const onlyGap = !!(document.getElementById('delivery-filter-gap') || {}).checked;
      let shown = 0;
      Array.from(document.querySelectorAll('tr[data-delivery-repo]')).forEach(function (row) {
        const visible = !onlyGap || row.dataset.deliveryStatus !== '就绪';
        row.hidden = !visible;
        if (visible) shown += 1;
      });
      const count = document.getElementById('delivery-filter-count');
      if (count) count.textContent = '显示 ' + shown + ' 个仓库';
    };
    const gapBox = document.getElementById('delivery-filter-gap');
    if (gapBox) gapBox.addEventListener('change', applyFilter);
    applyFilter();
  }

  async function loadDeliveryHomeCard() {
    const view = document.getElementById('view');
    if (!view) return;
    let data;
    try {
      data = await api('/delivery-readiness');
    } catch (err) {
      return;
    }
    const summary = data.summary || {};
    const card = '<section class="panel" style="margin-bottom:14px"><div class="panel-head">' +
      '<div class="panel-head-main"><h2 class="panel-title">交付就绪</h2>' +
      '<span class="panel-sub">必需资料 + 生产 HEX 命名；站内统计，不改仓库</span></div>' +
      '<button type="button" class="panel-link" data-act="delivery-open">查看就绪度 ' +
      ico('chevron-right') + '</button></div><div class="panel-body"><div class="metric-grid">' +
      metricCard('就绪', String(summary.ready || 0), 'check', '可交付/可转生产') +
      metricCard('有缺口', String(summary.gap || 0), 'alert', '缺资料或 HEX 命名不合格') +
      metricCard('未启动', String(summary.not_started || 0), 'folder', '必需资料一个都没有') +
      metricCard('产品仓', String(summary.total || 0), 'repo', '模板仓 ' + esc(summary.template_repos || 0) + ' 个') +
      '</div></div></section>';
    view.insertAdjacentHTML('afterbegin', card);
  }

  /* ======================================================================
   * 区块 16：账户
   * ==================================================================== */
  function accountStateBadge(state) {
    if (state === 'disabled') return '<span class="badge badge-warn">已停用</span>';
    if (state === 'deleted') return '<span class="badge badge-danger">已删除</span>';
    return '<span class="badge badge-ok">正常</span>';
  }

  function userRowsHTML(filter) {
    const data = state.usersData || { rows: [], roleMap: {} };
    const needle = String(filter || '').trim().toLowerCase();
    const wanted = state.usersState || 'all';
    const rows = data.rows.filter((row) =>
      (wanted === 'all' || row.state === wanted) &&
      (!needle || row.name.toLowerCase().indexOf(needle) !== -1));
    const count = document.getElementById('users-count');
    if (count) count.textContent = rows.length + ' 个' +
      (needle || (wanted && wanted !== 'all' && wanted !== 'normal' && wanted !== 'active') ? '（已筛选）' : '');
    if (!rows.length) {
      return emptyState({
        icon: 'users',
        title: needle ? '没有匹配的账户' : '暂无账户',
        desc: needle ? '换个关键字试试，或清空搜索条件。' : 'htpasswd 文件中还没有任何账户，可以点击右上角新建账户。',
        action: needle ? '<button type="button" class="btn btn-subtle" data-act="user-search-clear">清空搜索</button>' : '',
      });
    }
    const me = String(state.me.user || '').toLowerCase();
    const superadmin = isSuperadmin();
    return '<div class="table-wrap cards-wrap"><table class="data cards"><thead><tr>' +
        '<th scope="col">账户名</th><th scope="col">显示名</th><th scope="col">类型/到期</th><th scope="col">安全</th><th scope="col">状态</th><th scope="col">管理台角色</th><th class="cell-actions">操作</th>' +
      '</tr></thead><tbody>' + rows.map((row) => {
        const name = row.name;
        const role = data.roleMap[name.toLowerCase()] || '';
        const isSelf = name.toLowerCase() === me;
        const targetIsAdmin = role === 'admin' || role === 'superadmin';
        const actions = [];
        if (row.state === 'active') {
          actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-access" data-username="' + esc(name) + '">' + ico('repo') + ' 可访问仓库</button>');
          actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-perm-preview" data-username="' + esc(name) + '">' + ico('shield') + ' 权限预览</button>');
          if (can('manage_users')) {
            const blocked = targetIsAdmin && !superadmin;
            actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-reset" data-username="' + esc(name) + '"' +
              (blocked ? ' disabled title="只有超级管理员可以重置管理员账户的密码"' : '') + '>' + ico('key') + ' 重置密码</button>');
            actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-disable" data-username="' + esc(name) + '"' +
              (blocked || isSelf ? ' disabled title="' + (isSelf ? '不能停用自己' : '只有超级管理员可以停用管理员账户') + '"' : '') + '>停用</button>');
          }
          if (can('manage_users') && (!targetIsAdmin || superadmin)) {
            actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-attr" data-username="' + esc(name) + '">属性</button>');
            if (!isSelf) {
              if (superadmin) {
                actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-sessions" data-username="' + esc(name) + '">踢出全部会话</button>');
              }
              actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-offboard" data-username="' + esc(name) + '">离场处置</button>');
              if (superadmin) {
                actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-inherit" data-username="' + esc(name) + '">权限继承</button>');
                actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-handover" data-username="' + esc(name) + '">交接向导</button>');
              }
            }
          }
          if (superadmin && !isSelf) {
            actions.push(row.blocked
              ? '<button type="button" class="btn btn-sm btn-subtle" data-act="user-unblock" data-username="' + esc(name) + '">解封</button>'
              : '<button type="button" class="btn btn-sm btn-subtle" data-act="user-block" data-username="' + esc(name) + '">临时封禁</button>');
          }
          if (can('delete') && !isSelf) {
            actions.push(role
              ? '<button type="button" class="btn btn-sm btn-danger" disabled title="请先在管理员页移除该账户的管理台角色">删除</button>'
              : '<button type="button" class="btn btn-sm btn-danger" data-act="user-delete" data-username="' + esc(name) + '">删除</button>');
          }
        } else if (row.state === 'disabled') {
          actions.push('<button type="button" class="btn btn-sm btn-primary" data-act="user-restore" data-username="' + esc(name) + '">恢复</button>');
          if (superadmin) {
            actions.push('<button type="button" class="btn btn-sm btn-subtle" data-act="user-inherit" data-username="' + esc(name) + '">权限继承</button>');
          }
          if (can('delete')) {
            actions.push('<button type="button" class="btn btn-sm btn-danger" data-act="user-delete" data-username="' + esc(name) + '">删除</button>');
          }
        } else {
          if (superadmin) {
            actions.push('<button type="button" class="btn btn-sm btn-primary" data-act="user-restore" data-username="' + esc(name) + '">恢复</button>');
          } else {
            actions.push('<span class="muted small">由超级管理员恢复</span>');
          }
        }
        return '<tr' + (row.state !== 'active' ? ' class="row-muted"' : '') + '>' +
          '<td data-label="账户名"><span class="user-cell"><span class="avatar">' + esc(avatarText(name)) + '</span><span>' + esc(name) +
            (isSelf ? ' <span class="you-tag">（你）</span>' : '') + '</span></span></td>' +
          '<td data-label="显示名"><span class="display-name">' + (row.display_name ? esc(row.display_name) : '<span class="muted">未设置</span>') + '</span>' +
            (can('manage_users')
              ? ' <button type="button" class="row-edit" data-act="user-display-edit" data-username="' + esc(name) + '" title="设置显示名" aria-label="设置显示名">' + ico('edit') + '</button>'
              : '') + '</td>' +
          '<td data-label="类型/到期">' + accountAttrsHTML(row) + '</td>' +
          '<td class="small" data-label="安全">' +
            (row.blocked ? '<span class="badge badge-danger">已临时封禁</span>' : '') +
            (row.weak_password ? '<span class="badge badge-warn" title="' + esc(row.weak_reason) + '">弱口令</span>' : '') +
            (row.last_login && row.last_login.at
              ? '<div class="muted">最近登录 ' + esc(fmtDateTime(row.last_login.at)) + (row.last_login.ip ? ' · ' + esc(row.last_login.ip) : '') + '</div>'
              : '<span class="muted">从未登录</span>') +
          '</td>' +
          '<td data-label="状态">' + accountStateBadge(row.state) + '</td>' +
          '<td data-label="管理台角色">' + (role ? roleBadge(role) : '<span class="badge badge-muted">普通账户</span>') + '</td>' +
          '<td class="cell-actions" data-label="操作">' + (actions.length
            ? '<details class="actions-menu"><summary class="btn btn-sm btn-subtle" '
                + 'aria-label="更多操作" title="更多操作">⋯</summary>'
                + '<div class="actions-menu-list">' + actions.join('') + '</div></details>'
            : '<span class="muted small">—</span>') + '</td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>' +
      '<div class="table-note">账户来自 VisualSVN 的 htpasswd：停用会移出 htpasswd 并保留密码哈希，启用后原密码仍可用；' +
      '删除同样可恢复。管理员账户的密码重置与停用只允许超级管理员操作。</div>';
  }

function renderUsers(filter) {
    const box = document.getElementById('users-results');
    if (!box) return;
    box.innerHTML = userRowsHTML(filter);
  }

  async function restoreAccount(username, row) {
    const today = new Date().toISOString().slice(0, 10);
    const expired = !!(row && row.expiry && row.expiry <= today);
    const submit = async function (expiry) {
      await api('/users/' + enc(username) + '/restore', { method: 'POST', body: expiry ? { expiry: expiry } : {} });
      toast(expiry ? '已恢复账户，到期日顺延到 ' + expiry : '已恢复账户', 'ok');
      const route = parseRoute();
      await viewUsers(route, routeToken);
    };
    if (!expired) {
      await submit('');
      return;
    }
    const plus30 = new Date(Date.now() + 30 * 86400000).toISOString().slice(0, 10);
    openFormModal({
      title: '恢复账户：' + username,
      subtitle: '该账户已过期，恢复前需要新的到期日，否则会在 15 秒内被到期任务再次停用',
      submitText: '恢复并顺延到期日',
      body: '<div class="field"><label class="field-label" for="restore-expiry">新到期日</label>' +
        '<input id="restore-expiry" class="input" type="date" value="' + plus30 + '"></div>',
      async onSubmit({ form }) {
        const expiry = String(form.querySelector('#restore-expiry').value || '').trim();
        if (!expiry) throw new Error('请选择新的到期日');
        await submit(expiry);
      },
    });
  }

  async function viewUsers(route, token) {
    if (!isAdminPlus()) {
      setView(pageHead('账户') + noPermissionState('查看账户列表'));
      return;
    }
    const initialQuery = String(route.query.get('q') || '').slice(0, 64);
    const wantedState = String(route.query.get('state') || 'active');
    state.usersState = wantedState;
    setView(loadingView('正在加载账户列表…', { cards: false }));
    const results = await Promise.all([
      settle(api('/accounts/directory')),
      settle(api('/accounts/archived')),
    ]);
    if (token !== routeToken) return;
    if (!results[0].ok) throw results[0].error;
    const directory = Array.isArray(results[0].data.items) ? results[0].data.items : [];
    const archived = results[1].ok && Array.isArray(results[1].data.items) ? results[1].data.items : [];
    const roleMap = {};
    directory.forEach((item) => { roleMap[String(item.username).toLowerCase()] = item.role || ''; });
    const rows = directory.map((item) => ({
      name: item.username,
      display_name: item.display_name || '',
      role: item.role || '',
      state: item.state || 'active',
      kind: item.kind || '',
      expiry: item.expiry || '',
      owner: item.owner || '',
      auto_internal: !!item.auto_internal,
      last_login: item.last_login || {},
      weak_password: !!item.weak_password,
      weak_reason: item.weak_reason || '',
      blocked: !!item.blocked,
    }));
    state.usersData = { rows: rows, roleMap: roleMap };
    const activeCount = rows.filter((row) => row.state === 'active').length;
    const disabledCount = rows.filter((row) => row.state === 'disabled').length;
    const deletedCount = rows.filter((row) => row.state === 'deleted').length;
    setView(
      pageHead(
        '账户',
        '管理 VisualSVN 账户：新建、重置密码、停用、启用、删除与恢复。停用和删除都会把密码哈希存档，恢复后可继续用原密码登录。',
        refreshButton() +
        (can('manage_users') ? '<button type="button" class="btn btn-subtle" data-act="user-import">' + ico('download') + ' 批量导入</button>' : '') +
        (can('manage_users') ? '<button type="button" class="btn btn-subtle" data-act="user-batch-disable">批量停用</button>' : '') +
        (isSuperadmin() ? '<button type="button" class="btn btn-subtle" data-act="user-batch-offboard">批量离场</button>' : '') +
        (can('manage_users') ? '<button type="button" class="btn btn-primary" data-act="user-create">' + ico('plus') + ' 新建普通账户</button>' : '')
      ) +
      '<div class="metric-grid">' +
        metricCard('正常账户', String(activeCount), 'users', '可正常登录 SVN 与控制台') +
        metricCard('已停用', String(disabledCount), 'user', '移出 htpasswd，密码保留') +
        metricCard('已删除', String(deletedCount), 'user', '可恢复，原密码有效') +
        metricCard('管理员账户',
          String(directory.filter((item) => item.role === 'admin' || item.role === 'superadmin').length), 'shield',
          '超级管理员 ' + directory.filter((item) => item.role === 'superadmin').length + ' 个') +
      '</div>' +
      '<section class="panel">' +
        '<div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">账户</h2>' +
          '<span class="panel-sub" id="users-count">' + rows.length + ' 个</span></div>' +
          '<div class="panel-tools">' +
            '<select id="users-state" class="input" aria-label="按状态筛选">' +
              '<option value="all"' + (wantedState === 'all' ? ' selected' : '') + '>全部状态</option>' +
              '<option value="active"' + (wantedState === 'active' ? ' selected' : '') + '>正常</option>' +
              '<option value="disabled"' + (wantedState === 'disabled' ? ' selected' : '') + '>已停用</option>' +
              '<option value="deleted"' + (wantedState === 'deleted' ? ' selected' : '') + '>已删除</option>' +
            '</select>' +
            '<div class="list-search">' + ico('search') +
              '<input id="users-search" class="input search-input" type="search" placeholder="搜索账户…" value="' + esc(initialQuery) + '" aria-label="搜索账户" autocomplete="off">' +
            '</div>' +
          '</div></div>' +
        '<div class="panel-body flush" id="users-results"></div>' +
      '</section>'
    );
    renderUsers(initialQuery);
    const search = document.getElementById('users-search');
    if (search) {
      search.addEventListener('input', () => {
        renderUsers(search.value);
        replaceHash(hashFor('users', { q: search.value.trim(), state: wantedState === 'all' ? '' : wantedState }));
      });
    }
    const stateSelect = document.getElementById('users-state');
    if (stateSelect) {
      stateSelect.addEventListener('change', () => {
        state.usersState = stateSelect.value;
        renderUsers(search ? search.value : '');
        replaceHash(hashFor('users', { q: search ? search.value.trim() : '', state: stateSelect.value === 'all' ? '' : stateSelect.value }));
      });
    }
  }

  function accountAttrsHTML(row) {
    const parts = [];
    if (row.kind === 'external') parts.push('<span class="badge badge-warn">外部/外包</span>');
    else if (row.kind === 'internal') parts.push('<span class="badge badge-muted">内部</span>');
    if (row.expiry) {
      const days = Math.ceil((new Date(row.expiry + 'T00:00:00').getTime() - Date.now()) / 86400000);
      const tone = days < 0 ? 'badge-danger' : (days <= 30 ? 'badge-warn' : 'badge-muted');
      parts.push('<span class="badge ' + tone + '">到期 ' + esc(row.expiry) + (days < 0 ? '（已过期）' : (days <= 30 ? '（' + days + ' 天）' : '')) + '</span>');
    }
    if (row.owner) parts.push('<span class="muted small">负责人 ' + esc(row.owner) + '</span>');
    return parts.length ? parts.join(' ') : '<span class="muted small">未设置</span>';
  }

  function openBatchDisableModal() {
    openFormModal({
      title: '批量停用账户',
      keepOpen: true,
      subtitle: '每行一个账户；密码哈希会存档，可在账户页恢复',
      submitText: '停用所选账户',
      submitDanger: true,
      body:
        '<div class="field"><label class="field-label" for="disable-users">账户列表</label>' +
          '<textarea id="disable-users" class="input mono" rows="7" placeholder="zhangsan&#10;lisi"></textarea></div>' +
        '<div class="field"><label class="field-label" for="disable-reason">原因</label>' +
          '<input id="disable-reason" class="input" maxlength="200" placeholder="例如：外包合同结束"></div>' +
        '<div id="disable-result" class="batch-result" hidden></div>',
      async onSubmit({ form }) {
        const users = String(form.querySelector('#disable-users').value || '').split(/\r?\n/).map(function (item) { return item.trim(); }).filter(Boolean);
        if (!users.length) throw new Error('请填写至少一个账户');
        const reason = String(form.querySelector('#disable-reason').value || '').trim();
        const result = await api('/users/batch/disable', { method: 'POST', body: { users: users, reason: reason } });
        const box = form.querySelector('#disable-result');
        if (box) {
          box.hidden = false;
          box.innerHTML = '<p class="grant-ok">已停用 ' + (result.disabled || []).length + ' 个</p>' +
            ((result.failed || []).length ? result.failed.map(function (item) {
              return '<div class="batch-fail">✗ ' + esc(item.username) + ' — ' + esc(item.error) + '</div>';
            }).join('') : '');
        }
        toast('已停用 ' + (result.disabled || []).length + ' 个账户', 'ok');
        const route = parseRoute();
        await viewUsers(route, routeToken);
      },
    });
  }

  function openUserImportModal() {
    openFormModal({
      title: '批量导入账户',
      keepOpen: true,
      subtitle: 'CSV 每行一个账户：账户,密码,显示名,类型(internal/external),到期日,负责人（后四项可留空）',
      submitText: '开始导入',
      wide: true,
      body:
        '<div class="field"><label class="field-label" for="import-csv">CSV 内容</label>' +
          '<textarea id="import-csv" class="input mono" rows="9" placeholder="zhangsan,Pass@12345,张三,internal,2027-01-31,alice&#10;waiwei01,Pass@12345,外包小王,external,2026-12-31,zhangwei"></textarea></div>' +
        '<p class="hint">已存在的账户、非法用户名/密码会逐行报错，不会影响其他行；导入成功写 account-batch 审计。</p>' +
        '<div id="import-result" class="batch-result" hidden></div>',
      async onSubmit({ form }) {
        const csv = String(form.querySelector('#import-csv').value || '').trim();
        if (!csv) throw new Error('请粘贴 CSV 内容');
        const result = await api('/users/import', { method: 'POST', body: { csv: csv } });
        const box = form.querySelector('#import-result');
        if (box) {
          box.hidden = false;
          box.innerHTML = '<p class="grant-ok">成功创建 ' + (result.created || []).length + ' 个账户</p>' +
            ((result.created || []).length ? '<div class="muted small">' + (result.created || []).map(esc).join('、') + '</div>' : '') +
            ((result.failed || []).length
              ? '<p class="text-danger" style="margin-top:8px">失败 ' + result.failed.length + ' 条：</p>' +
                result.failed.map(function (item) {
                  return '<div class="batch-fail">✗ ' + esc(item.username) + ' — ' + esc(item.error) + '</div>';
                }).join('')
              : '');
        }
        toast('导入完成：成功 ' + (result.created || []).length + '，失败 ' + (result.failed || []).length, (result.failed || []).length ? 'warn' : 'ok', 6000);
        const route = parseRoute();
        await viewUsers(route, routeToken);
      },
    });
  }

  function openAccountMetaModal(username, row) {
    const data = row || {};
    openFormModal({
      title: '账户属性：' + username,
      subtitle: '内部/外部、到期日、负责人；外部账户到期后自动停用并回收权限',
      submitText: '保存属性',
      body:
        (isSuperadmin() ? '' : '<div class="callout callout-info">' + ico('info') +
          '<div>账户类型、到期日与自动处置策略只有超级管理员可以设置；你可以维护负责人。</div></div>') +
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="acct-kind">类型</label>' +
            '<select id="acct-kind" class="input"' + (isSuperadmin() ? '' : ' disabled') + '>' +
              '<option value=""' + (!data.kind ? ' selected' : '') + '>未设置</option>' +
              '<option value="internal"' + (data.kind === 'internal' ? ' selected' : '') + '>内部员工</option>' +
              '<option value="external"' + (data.kind === 'external' ? ' selected' : '') + '>外部/外包</option>' +
            '</select></div>' +
          '<div class="field"><label class="field-label" for="acct-expiry">到期日（最后可用日）</label>' +
            '<input id="acct-expiry" class="input" type="date" value="' + esc(data.expiry || '') + '"' +
              (isSuperadmin() ? '' : ' disabled') + '></div>' +
          '<div class="field"><label class="field-label" for="acct-owner">负责人</label>' +
            '<input id="acct-owner" class="input mono" list="users-dl" value="' + esc(data.owner || '') + '" placeholder="账户名"></div>' +
        '</div>' +
        (isSuperadmin() ? '<label class="check"><input type="checkbox" id="acct-auto"' + (data.auto_internal ? ' checked' : '') + '> 内部账户到期也自动处置（默认只提醒、不动权限）</label>' : ''),
      async onSubmit({ form }) {
        const body = {
          kind: form.querySelector('#acct-kind').value,
          expiry: String(form.querySelector('#acct-expiry').value || '').trim(),
          owner: String(form.querySelector('#acct-owner').value || '').trim(),
          auto_internal: !!form.querySelector('#acct-auto').checked,
        };
        await api('/accounts/' + enc(username) + '/meta', { method: 'PUT', body: body });
        toast('账户属性已保存', 'ok');
        const route = parseRoute();
        await viewUsers(route, routeToken);
      },
    });
  }

  async function openInheritModal(username) {
    let data;
    try {
      data = await api('/users?page=1&size=500');
    } catch (err) {
      toast(failMessage(err), 'error');
      return;
    }
    const items = Array.isArray(data.items) ? data.items : [];
    // /users 可能是字符串数组（VisualSVN 账户名）也可能是对象；两种都要兼容
    const active = items.map(function (row) {
      return typeof row === 'string'
        ? { username: row, display_name: '', state: 'active' }
        : { username: String(row.username || ''), display_name: String(row.display_name || ''),
            state: String(row.state || 'active') };
    }).filter(function (row) {
      return row.username && row.state !== 'disabled'
        && row.username.toLowerCase() !== String(username).toLowerCase()
        && row.username.toLowerCase() !== String((state.me && state.me.user) || '').toLowerCase();
    });
    if (!active.length) {
      toast('没有可选的接收账户，请先新建账户', 'error');
      return;
    }
    const options = active.map(function (row) {
      return '<option value="' + esc(row.username) + '">' + esc(row.username)
        + (row.display_name ? '（' + esc(row.display_name) + '）' : '') + '</option>';
    }).join('');
    openFormModal({
      title: '账户权限继承',
      subtitle: '把「' + username + '」的全部权限转给接收账户（用于离职/停用交接）',
      submitText: '执行继承',
      body:
        '<p class="muted small">会继承：该账户在所有仓库的直接授权（读写权限）、所属组关系；' +
          '并在对方没有管理台角色时可选继承控制台管理角色。</p>' +
        '<div class="field"><label class="field-label" for="inherit-target">接收账户 *</label>' +
          '<select id="inherit-target" class="input">' + options + '</select></div>' +
        '<div class="field"><label class="field-label" for="inherit-reason">交接原因</label>' +
          '<input id="inherit-reason" class="input" maxlength="200" placeholder="例如：员工离职 / 转岗"></div>' +
        '<label class="check"><input type="checkbox" id="inherit-disable" checked> 停用源账户（移出 htpasswd，密码存档可恢复）</label>' +
        '<label class="check"><input type="checkbox" id="inherit-role"> 同时继承控制台管理角色（若源账户是管理员，高危）</label>' +
        '<label class="check"><input type="checkbox" id="inherit-approval" checked> 需要另一名超级管理员复核后执行（双人交接，推荐）</label>',
      onSubmit: async function (ctx) {
        const form = ctx.form;
        const target = String((form.querySelector('#inherit-target') || {}).value || '');
        const result = await api('/accounts/' + enc(username) + '/inherit', {
          method: 'POST',
          body: {
            target: target,
            reason: String((form.querySelector('#inherit-reason') || {}).value || '').trim(),
            disable_source: !!((form.querySelector('#inherit-disable') || {}).checked),
            inherit_console_role: !!((form.querySelector('#inherit-role') || {}).checked),
            require_approval: !!((form.querySelector('#inherit-approval') || {}).checked),
          },
        });
        if (result.pending) {
          toast('已提交双人复核，等待另一名超级管理员批准', 'success');
          closeModal(true);
          onRoute();
          return;
        }
        const summary = result.summary || {};
        toast('已把 ' + String(summary.rules ? summary.rules.length : 0) +
              ' 条权限与 ' + String((summary.groups_inherited || []).length) +
              ' 个组继承给 ' + target, 'success');
        closeModal(true);
        onRoute();
      },
    });
  }

  async function openOffboardDrawer(username) {
    openDrawer({ title: '离场处置：' + username, subtitle: '逐条选择撤销或转交，组归属一律移除', icon: 'users', body: drawerLoading('正在加载权限清单…') });
    let data;
    try {
      data = await api('/accounts/' + enc(username) + '/offboarding');
    } catch (err) {
      const body = drawerBody();
      if (body) body.innerHTML = inlineError(err);
      return;
    }
    const body = drawerBody();
    if (!body) return;
    // 后端不同版本把规则表给成数组或 {items:[…]} / {repo:[…]} 两种形状；
    // 不做归一化时标题会显示“直接授权规则（undefined）”。
    function flattenRules(raw) {
      if (Array.isArray(raw)) return raw;
      if (!raw || typeof raw !== 'object') return [];
      if (Array.isArray(raw.items)) return raw.items;
      return Object.keys(raw).reduce(function (acc, key) {
        const value = raw[key];
        if (Array.isArray(value)) value.forEach(function (item) { acc.push(Object.assign({ repo: key }, item)); });
        else if (value && typeof value === 'object') acc.push(Object.assign({ repo: key }, value));
        return acc;
      }, []);
    }
    const rules = flattenRules(data.rules);
    const groups = Array.isArray(data.groups) ? data.groups : flattenRules(data.groups);
    const pending = data.pending || [];
    const approved = data.approved || [];
    const awaiting = data.awaiting || [];
    const meta = data.meta || {};
    const metaLine = [
      meta.kind === 'external' ? '外部/外包' : (meta.kind === 'internal' ? '内部' : '类型未设置'),
      meta.expiry ? '到期 ' + meta.expiry : '',
      meta.owner ? '负责人 ' + meta.owner : '',
    ].filter(Boolean).join(' · ');
    body.innerHTML =
      '<div class="callout callout-warn">' + ico('alert') +
        '<div><strong>' + esc(metaLine) + '</strong><p>提交后会按下方选择撤销或转交直接规则，移除全部组归属，并' +
        '停用账户；该操作生成交接记录，超级管理员可在 24 小时内回滚。</p></div></div>' +
      '<h3 class="drawer-section-title">直接授权规则（' + rules.length + '）</h3>' +
      (rules.length
        ? '<div class="table-wrap"><table class="data compact"><thead><tr><th scope="col">仓库</th><th scope="col">路径</th><th scope="col">权限</th><th scope="col">处理</th><th scope="col">接手人</th></tr></thead><tbody>' +
          rules.map(function (rule, index) {
            return '<tr data-rule="' + index + '">' +
              '<td class="mono">' + esc(rule.repo) + '</td><td class="mono">' + esc(rule.path) + '</td>' +
              '<td>' + esc(rule.access) + '</td>' +
              '<td><select class="input offboard-mode" data-repo="' + esc(rule.repo) + '" data-path="' + esc(rule.path) + '" data-access="' + esc(rule.access) + '">' +
                '<option value="revoke">撤销</option><option value="transfer">转交</option></select></td>' +
              '<td><input class="input mono offboard-to" list="users-dl" placeholder="接手人" style="width:110px"></td>' +
            '</tr>';
          }).join('') + '</tbody></table></div>'
        : '<p class="muted">无</p>') +
      '<h3 class="drawer-section-title">组归属（' + groups.length + '）</h3>' +
      (groups.length
        ? (data.group_details || []).map(function (group) {
            return '<div class="group-detail"><span class="badge badge-muted">' + esc(group.name) + '</span>' +
              ((group.entries || []).length
                ? '<ul class="muted small group-detail-list">' + group.entries.slice(0, 12).map(function (entry) {
                    return '<li><code class="mono">' + esc(entry.repo) + '</code> ' + esc(entry.path) + ' → ' + esc(entry.access) + '</li>';
                  }).join('') + '</ul>'
                : '<span class="muted small"> 无生效路径</span>') +
            '</div>';
          }).join('') || '<p class="muted">无</p>'
        : '<p class="muted">无</p>') +
      '<h3 class="drawer-section-title">申请获得（' + approved.length + '）</h3>' +
      (approved.length ? approved.map(function (item) {
        return '<div class="muted small">' + esc(item.repo) + esc(item.path) + ' · ' + esc(item.access) + ' · 到期 ' + esc(item.expires_at || '永久') + '</div>';
      }).join('') : '<p class="muted">无</p>') +
      '<h3 class="drawer-section-title">待处理申请（' + pending.length + '）</h3>' +
      (pending.length ? pending.map(function (item) {
        return '<div class="muted small">' + esc(item.repo) + esc(item.path) + ' · ' + esc(item.access) + '</div>';
      }).join('') : '<p class="muted">无</p>') +
      '<h3 class="drawer-section-title">待其审批的单（' + awaiting.length + '）</h3>' +
      (awaiting.length ? awaiting.map(function (item) {
        return '<div class="muted small">' + esc(item.repo) + esc(item.path) + '</div>';
      }).join('') : '<p class="muted">无</p>') +
      '<div class="field" style="margin-top:12px"><label class="field-label" for="offboard-reason">离场原因</label>' +
        '<input id="offboard-reason" class="input" maxlength="200" placeholder="例如：外包合同结束 / 转岗"></div>' +
      '<label class="check"><input type="checkbox" id="offboard-cancel" checked> 同时撤销/驳回其待处理申请</label>' +
      (isSuperadmin() ? '<label class="check"><input type="checkbox" id="offboard-disable" checked> 停用账户（移出 htpasswd，密码存档可恢复）</label>' : '') +
      '<div class="form-actions"><button type="button" class="btn btn-danger" data-act="offboard-submit" data-username="' + esc(username) + '">执行离场处置</button></div>' +
      '<div id="offboard-result" class="batch-result" hidden></div>';
  }

  async function submitOffboard(username, button) {
    const drawer = document.querySelector('.drawer');
    if (!drawer) return;
    const rules = Array.from(drawer.querySelectorAll('.offboard-mode')).map(function (select) {
      const row = select.closest('tr');
      const to = row ? row.querySelector('.offboard-to') : null;
      return {
        repo: select.dataset.repo,
        path: select.dataset.path,
        access: select.dataset.access,
        mode: select.value,
        to: select.value === 'transfer' ? String((to && to.value) || '').trim() : '',
      };
    });
    const payload = {
      rules: rules,
      reason: String((document.getElementById('offboard-reason') || {}).value || '').trim(),
      cancel_requests: !!(document.getElementById('offboard-cancel') || {}).checked,
      disable: isSuperadmin(),
    };
    setBusy(button, true, '处置中…');
    try {
      const result = await api('/accounts/' + enc(username) + '/offboard', { method: 'POST', body: payload });
      const summary = result.summary || {};
      const box = document.getElementById('offboard-result');
      if (box) {
        box.hidden = false;
        const allOk = (summary.rules || []).every(function (item) { return item.ok; });
        box.innerHTML = '<p class="' + (allOk ? 'grant-ok' : 'text-danger') + '">' +
          '规则处理 ' + (summary.rules || []).filter(function (item) { return item.ok; }).length + '/' + (summary.rules || []).length +
          '，组移除 ' + (summary.groups_removed || []).length + ' 个，停用：' + (summary.disabled ? '是' : '否') + '</p>' +
          (summary.rules || []).filter(function (item) { return !item.ok; }).map(function (item) {
            return '<div class="batch-fail">✗ ' + esc(item.repo) + esc(item.path) + ' — ' + esc(item.error || '失败') + '</div>' +
              (item.note && item.ok ? '<div class="muted small">' + esc(item.note) + '</div>' : '');
          }).join('') +
          (summary.handover_id && isSuperadmin()
            ? '<p><button type="button" class="btn btn-sm btn-subtle" data-act="handover-rollback" data-id="' + esc(summary.handover_id) + '">回滚本次交接（24 小时内有效）</button></p>'
            : '');
      }
      toast('离场处置完成', 'ok');
      const route = parseRoute();
      await viewUsers(route, routeToken);
    } catch (err) {
      toast(failMessage(err), 'error');
    } finally {
      setBusy(button, false);
    }
  }

function openDisplayNameModal(username, current, self) {
    openFormModal({
      title: self ? '设置我的显示名' : '设置显示名',
      subtitle: '账户：' + username,
      submitText: '保存显示名',
      body:
        '<div class="callout callout-info">' + ico('info') +
          '<div><strong>显示名只保存在管理控制台</strong><p>VisualSVN 的 htpasswd 只存账户名和密码，' +
          '中文名/昵称记录在控制台自己的数据库里，用于列表、审计和门户展示。</p></div></div>' +
        '<div class="field"><label class="field-label" for="display-name-input">显示名</label>' +
          '<input id="display-name-input" class="input" maxlength="32" value="' + esc(current || '') +
            '" placeholder="例如：张三（研发一部）" autocomplete="off">' +
          '<p class="field-hint">最多 32 个字符，留空表示不设置。</p></div>',
      async onSubmit({ form }) {
        const value = String(form.querySelector('#display-name-input').value || '').trim();
        await api('/accounts/' + enc(username) + '/display-name', { method: 'PUT', body: { display_name: value } });
        if (self) state.me.display_name = value;
        toast('显示名已保存', 'ok');
        state.users = null;
        onRoute();
      },
    });
  }

  async function restoreUser(username) {
    if (!username) return;
    try {
      await api('/users/' + enc(username) + '/restore', { method: 'POST', body: {} });
      toast('已恢复 ' + username + '，原密码继续有效', 'ok');
      await viewUsers(parseRoute(), routeToken);
    } catch (err) {
      toast(failMessage(err), 'error');
    }
  }

  function confirmDisableUser(username) {
    openFormModal({
      title: '停用账户',
      subtitle: username + ' 将无法再登录 SVN 与控制台',
      submitText: '停用账户',
      submitDanger: true,
      body:
        '<div class="callout callout-warn">' + ico('alert') +
          '<div><strong>可随时恢复</strong><p>停用会把账户移出 htpasswd，但密码哈希会被保留；' +
          '在账户页点「恢复」即可回到正常状态，原密码继续有效。</p></div></div>' +
        '<div class="field"><label class="field-label" for="user-disable-reason">原因（可选）</label>' +
          '<input id="user-disable-reason" class="input" maxlength="100" placeholder="例如：离职、长期未使用"></div>',
      async onSubmit({ form }) {
        const reason = String((form.querySelector('#user-disable-reason') || {}).value || '').trim();
        await api('/users/' + enc(username) + '/disable', { method: 'POST', body: { reason: reason } });
        toast('已停用 ' + username, 'ok');
        await viewUsers(parseRoute(), routeToken);
      },
    });
  }

  async function showUserAccessDrawer(username) {
    const seq = ++drawerSeq;
    openDrawer({ title: username, subtitle: '可访问仓库', icon: 'users', body: drawerLoading('正在加载仓库权限…') });
    try {
      const data = await api('/users/' + enc(username) + '/access');
      if (seq !== drawerSeq) return;
      const body = drawerBody();
      if (!body) return;
      const items = Array.isArray(data.items) ? data.items : [];
      if (!items.length) {
        body.innerHTML = emptyState({ icon: 'repo', title: '没有可访问的仓库', desc: '当前没有任何仓库，或该账户没有任何授权规则。' });
        return;
      }
      body.innerHTML =
        '<p class="drawer-note">权限来自各仓库根路径（/）的授权规则；未显式配置时回退到 <code>*</code> 或默认策略。</p>' +
        '<div class="perm-list">' + items.map((row) =>
          '<a class="perm-row" href="#/repos/' + enc(row.repo) + '" data-act="drawer-goto-repo" data-name="' + esc(row.repo) + '">' +
            '<span class="perm-repo">' + ico('repo') + ' ' + esc(row.repo) + '</span>' + accessBadge(row.access) +
          '</a>').join('') + '</div>';
    } catch (err) {
      if (seq !== drawerSeq) return;
      const body = drawerBody();
      if (body) body.innerHTML = inlineError(err);
    }
  }

  /* ======================================================================
   * 区块 17：管理员
   * ==================================================================== */
  function adminRoleSelect(admin) {
    if (!can('manage_admins')) return roleBadge(admin.role);
    return '<select class="input role-select" data-act="admin-role" data-username="' + esc(admin.username) + '" ' +
      'data-current="' + esc(admin.role) + '" aria-label="修改 ' + esc(admin.username) + ' 的角色">' +
      ['superadmin', 'admin'].map((role) =>
        '<option value="' + role + '"' + (admin.role === role ? ' selected' : '') + '>' + esc(roleLabel(role)) + '</option>'
      ).join('') + '</select>';
  }

  function adminGroupsCell(admin) {
    const groups = Array.isArray(admin.groups) ? admin.groups : [];
    const chips = groups.length
      ? groups.map((group) => '<span class="chip chip-info">@' + esc(group) + '</span>').join(' ')
      : '<span class="muted small">未分配</span>';
    const edit = can('manage_admins')
      ? ' <button type="button" class="row-edit" data-act="admin-groups-edit" data-username="' + esc(admin.username) +
        '" aria-label="设置 ' + esc(admin.username) + ' 的管理组" title="设置管理组">' + ico('edit') + '</button>'
      : '';
    return chips + edit;
  }

  async function openAdminGroupsModal(admin) {
    if (!admin) return;
    let usage = { items: [], total_repos: 0 };
    try {
      usage = await api('/groups/usage');
    } catch (err) {
      toast('无法读取分组列表：' + failMessage(err), 'error');
    }
    const selected = (admin.groups || []).map((g) => String(g).toLowerCase());
    const items = Array.isArray(usage.items) ? usage.items : [];
    const options = items.map((group) => {
      const scope = group.scope === 'all'
        ? '<span class="chip chip-warn">覆盖全部仓库，等同全局</span>'
        : '<span class="chip chip-info">' + group.repos + ' 个仓库</span>';
      return '<label class="group-option">' +
        '<input type="checkbox" value="' + esc(group.name) + '"' +
          (selected.indexOf(group.name.toLowerCase()) !== -1 ? ' checked' : '') + '>' +
        '<span class="group-name mono">@' + esc(group.name) + '</span>' + scope +
        (group.in_visualsvn ? '' : '<span class="chip">模板引用</span>') +
      '</label>';
    }).join('');
    openFormModal({
      title: '绑定管理组',
      subtitle: admin.username + ' 只能管理这些组名下的仓库',
      submitText: '保存绑定',
      body:
        '<div class="callout callout-info">' + ico('info') +
          '<div><strong>组来自仓库权限配置</strong><p>模板仓库按部门分组（例如 @group1-hard、@group1-soft），' +
          '仓库的 authz 引用哪些组，它就属于哪些组。绑定后该管理员只能看到并操作这些组的仓库。</p></div></div>' +
        (items.length
          ? '<div class="group-options">' + options + '</div>'
          : emptyState({ icon: 'groups', title: '没有可用的组', desc: '模板没有引用任何 @组，VisualSVN 里也还没有建组。' })) +
        '<p class="field-hint">不勾选任何组表示该管理员暂时不能管理仓库。</p>',
      async onSubmit({ form }) {
        const groups = Array.from(form.querySelectorAll('.group-options input[type=checkbox]:checked'))
          .map((input) => input.value);
        await api('/admins', {
          method: 'POST',
          body: { username: admin.username, role: admin.role, note: admin.note || '', groups: groups },
        });
        toast('已更新 ' + admin.username + ' 的管理组', 'ok');
        await viewAdmins(parseRoute(), routeToken);
      },
    });
  }

  function adminRowsHTML(filter) {
    const admins = state.adminsData || [];
    const needle = String(filter || '').trim().toLowerCase();
    const items = admins.filter((admin) =>
      !needle || String(admin.username).toLowerCase().indexOf(needle) !== -1 || String(admin.note || '').toLowerCase().indexOf(needle) !== -1
    );
    const count = document.getElementById('admins-count');
    if (count) count.textContent = items.length + ' 个' + (needle ? '（已筛选）' : '');
    if (!items.length) {
      return emptyState({
        icon: 'shield',
        title: needle ? '没有匹配的管理员' : '暂无管理员',
        desc: needle ? '换个关键字试试。' : '当前还没有配置任何管理台角色。',
        action: needle ? '<button type="button" class="btn btn-subtle" data-act="admin-search-clear">清空搜索</button>' : '',
      });
    }
    const me = String(state.me.user || '').toLowerCase();
    return '<div class="table-wrap"><table class="data"><thead><tr>' +
        '<th scope="col">用户名</th><th scope="col">角色</th><th scope="col">管理组</th><th scope="col">备注</th><th scope="col">创建时间</th><th scope="col">创建人</th><th class="cell-actions">操作</th>' +
      '</tr></thead><tbody>' + items.map((admin) => {
        const isSelf = String(admin.username).toLowerCase() === me;
        const canRemove = can('manage_admins') && !isSelf;
        return '<tr>' +
          '<td><span class="user-cell"><span class="avatar">' + esc(avatarText(admin.username)) + '</span>' +
            '<span>' + esc(admin.username) + (isSelf ? ' <span class="you-tag">（你）</span>' : '') +
              (admin.display_name ? ' <span class="muted">· ' + esc(admin.display_name) + '</span>' : '') + '</span></span></td>' +
          '<td>' + adminRoleSelect(admin) + '</td>' +
          '<td>' + adminGroupsCell(admin) + '</td>' +
          '<td><span class="admin-note">' + esc(admin.note || '—') + '</span>' +
            (can('manage_admins') ? ' <button type="button" class="row-edit" data-act="admin-note-edit" data-username="' + esc(admin.username) +
              '" aria-label="编辑 ' + esc(admin.username) + ' 的备注" title="编辑备注">' + ico('edit') + '</button>' : '') + '</td>' +
          '<td class="nowrap">' + esc(fmtDateTime(admin.created_at)) + '</td>' +
          '<td class="nowrap">' + esc(admin.created_by || '—') + '</td>' +
          '<td class="cell-actions">' + (canRemove
            ? '<button type="button" class="btn btn-sm btn-danger" data-act="admin-remove" data-username="' + esc(admin.username) + '">移除</button>'
            : '<span class="muted small">—</span>') + '</td>' +
        '</tr>';
      }).join('') + '</tbody></table></div>' +
      (can('manage_admins') ? '<div class="table-note">修改角色会立即生效；系统必须保留至少一个超级管理员。备注仅用于管理台标注。</div>' :
        '<div class="table-note">只有超级管理员可以修改角色、备注或移除成员。</div>');
  }

  function renderAdmins(filter) {
    const box = document.getElementById('admins-results');
    if (!box) return;
    box.innerHTML = adminRowsHTML(filter);
  }

  async function viewAdmins(route, token) {
    if (!isSuperadmin()) {
      setView(pageHead('管理员') + noPermissionState('管理管理员', '只有超级管理员可以分配管理员角色。'));
      return;
    }
    const initialQuery = String(route.query.get('q') || '').slice(0, 64);
    setView(loadingView('正在加载管理员列表…', { cards: false }));
    const data = await api('/admins');
    if (token !== routeToken) return;
    state.adminsData = Array.isArray(data.items) ? data.items : [];
    setView(
      pageHead(
        '管理员',
        '管理控制台的角色成员。超级管理员可以修改角色与备注、新增或移除成员。',
        refreshButton() + (can('manage_admins') ? '<button type="button" class="btn btn-primary" data-act="admin-add">' + ico('plus') + ' 新增管理员</button>' : '')
      ) +
      '<section class="panel">' +
        '<div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">角色成员</h2>' +
          '<span class="panel-sub" id="admins-count">' + state.adminsData.length + ' 个</span></div>' +
          '<div class="panel-tools"><div class="list-search">' + ico('search') +
            '<input id="admins-search" class="input search-input" type="search" placeholder="搜索用户名或备注…" value="' + esc(initialQuery) + '" aria-label="搜索管理员" autocomplete="off">' +
          '</div></div></div>' +
        '<div class="panel-body flush" id="admins-results"></div>' +
      '</section>'
    );
    renderAdmins(initialQuery);
    const search = document.getElementById('admins-search');
    if (search) {
      search.addEventListener('input', () => {
        renderAdmins(search.value);
        replaceHash(hashFor('admins', { q: search.value.trim() }));
      });
    }
  }

  /* ======================================================================
   * 区块 18：审计日志
   * ==================================================================== */
  function auditFiltersFromRoute(route) {
    const query = route.query;
    return {
      actor: String(query.get('actor') || '').slice(0, 64),
      action: String(query.get('action') || '').slice(0, 32),
      result: String(query.get('result') || '').slice(0, 16),
      from: String(query.get('from') || '').slice(0, 10),
      to: String(query.get('to') || '').slice(0, 10),
      q: String(query.get('q') || '').slice(0, 120),
      // 默认隐藏 login-scan（生产 95% 是 30 秒一次的自动扫描）；
      // URL 显式参数优先，否则沿用上次偏好（localStorage）。
      hideScan: query.has('hide_scan') ? query.get('hide_scan') !== '0'
        : (function () { try { var saved = localStorage.getItem('vsadmin.audit.hideScan');
            return saved === null ? true : saved !== '0'; } catch (e) { return true; } })(),
      page: clampInt(query.get('page'), 1, 100000, 1),
    };
  }

  function auditApiPath(filters) {
    const search = new URLSearchParams();
    search.set('limit', String(AUDIT_PAGE_SIZE));
    search.set('offset', String((filters.page - 1) * AUDIT_PAGE_SIZE));
    if (filters.actor) search.set('actor', filters.actor);
    if (filters.action) search.set('action', filters.action);
    if (filters.result) search.set('result', filters.result);
    if (filters.from) search.set('from', filters.from);
    if (filters.to) search.set('to', filters.to);
    if (filters.q) search.set('q', filters.q);
    search.set('hide_scan', filters.hideScan ? '1' : '0');
    return '/audit?' + search.toString();
  }

  function auditHash(filters) {
    const params = {
      actor: filters.actor,
      action: filters.action,
      result: filters.result,
      from: filters.from,
      to: filters.to,
      q: filters.q,
      hide_scan: filters.hideScan ? '1' : '0',
      page: filters.page > 1 ? filters.page : '',
    };
    return hashFor('audit', params);
  }

  function auditTableHTML(rows) {
    return '<div class="table-wrap cards-wrap"><table class="data audit-table cards"><thead><tr>' +
      '<th scope="col">时间</th><th scope="col">操作者</th><th scope="col">动作</th><th scope="col">对象</th><th scope="col">详情</th><th scope="col">结果</th>' +
      '</tr></thead><tbody>' + rows.map((item) =>
        '<tr><td class="nowrap num" data-label="时间">' + esc(fmtDateTime(item.ts)) + '</td>' +
        '<td class="nowrap" data-label="操作者">' + esc(item.actor || '—') + '</td>' +
        '<td data-label="动作">' + actionBadge(item.action) + '</td>' +
        '<td class="nowrap mono" data-label="对象">' + esc(item.target || '—') + '</td>' +
        '<td data-label="详情"><div class="cell-detail" title="' + esc(item.detail || '') + '">' + esc(item.detail || '—') + '</div></td>' +
        '<td data-label="结果">' + resultBadge(item.result) + '</td></tr>').join('') + '</tbody></table></div>';
  }

  function renderAuditResults(filters, data) {
    const box = document.getElementById('audit-results');
    if (!box) return;
    const pages = Math.max(1, Math.ceil((Number(data.total) || 0) / AUDIT_PAGE_SIZE));
    state.auditPages = pages;
    const rows = sortAudit(Array.isArray(data.items) ? data.items : []);
    box.innerHTML = (rows.length
      ? auditTableHTML(rows) + paginationHTML({ page: filters.page, pages: pages, total: data.total, act: 'audit-page' })
      : emptyState({
          icon: 'audit',
          title: '没有匹配的审计记录',
          desc: '调整筛选条件，或点击「重置」查看全部记录。',
          action: '<button type="button" class="btn btn-subtle" data-act="audit-reset">重置筛选</button>',
        }));
    const count = document.getElementById('audit-count');
    if (count) count.textContent = '共 ' + (Number(data.total) || 0) + ' 条 · 第 ' + filters.page + ' / ' + pages + ' 页';
  }

  async function loadAuditResults(filters) {
    const box = document.getElementById('audit-results');
    if (!box) return;
    box.innerHTML = skeletonTable(6);
    const token = routeToken;
    try {
      const data = await api(auditApiPath(filters));
      if (token !== routeToken || state.auditFilters !== filters) return;
      if (Array.isArray(data.actions) && data.actions.length) state.auditActions = data.actions;
      if (data.total && filters.page > Math.ceil(data.total / AUDIT_PAGE_SIZE)) {
        filters.page = Math.max(1, Math.ceil(data.total / AUDIT_PAGE_SIZE));
        replaceHash(auditHash(filters));
        return loadAuditResults(filters);
      }
      renderAuditResults(filters, data);
    } catch (err) {
      if (token !== routeToken) return;
      box.innerHTML = inlineError(err);
    }
  }

  function auditFilterFormHTML(filters) {
    const actionOptions = ['<option value="">全部动作</option>'].concat(
      (state.auditActions || []).map((action) =>
        '<option value="' + esc(action) + '"' + (filters.action === action ? ' selected' : '') + '>' +
          esc((ACTION_LABELS[action] || [auditActionLabel(action)])[0]) + '</option>')
    ).join('');
    return '<form id="audit-filter-form" class="filter-form" autocomplete="off">' +
      '<div class="field"><label class="field-label" for="audit-actor">操作者</label>' +
        '<input id="audit-actor" class="input" value="' + esc(filters.actor) + '" placeholder="如 admin" spellcheck="false"></div>' +
      '<div class="field"><label class="field-label" for="audit-action">动作</label>' +
        '<select id="audit-action" class="input">' + actionOptions + '</select></div>' +
      '<div class="field"><label class="field-label" for="audit-result">结果</label>' +
        '<select id="audit-result" class="input">' + RESULT_OPTIONS.map((option) =>
          '<option value="' + option.value + '"' + (filters.result === option.value ? ' selected' : '') + '>' + esc(option.label) + '</option>').join('') +
        '</select></div>' +
      '<div class="field"><label class="field-label" for="audit-from">开始日期</label>' +
        '<input id="audit-from" class="input" type="date" value="' + esc(filters.from) + '"></div>' +
      '<div class="field"><label class="field-label" for="audit-to">结束日期</label>' +
        '<input id="audit-to" class="input" type="date" value="' + esc(filters.to) + '"></div>' +
      '<div class="field filter-wide"><label class="field-label" for="audit-q">关键字</label>' +
        '<input id="audit-q" class="input" value="' + esc(filters.q) + '" placeholder="搜索对象 / 详情 / 操作者" spellcheck="false"></div>' +
      '<div class="field field-wide"><label class="field-label">系统扫描</label>' +
        '<label class="check small"><input type="checkbox" id="audit-hide-scan"' +
          (filters.hideScan ? ' checked' : '') + '> 隐藏 login-scan（每 30 秒的自动扫描）</label></div>' +
      '<div class="filter-quick">' + [[0, '今天'], [7, '近 7 天'], [30, '近 30 天']].map(function (pair) {
        return '<button type="button" class="btn btn-sm btn-subtle" data-act="audit-range" data-days="' +
          pair[0] + '">' + pair[1] + '</button>';
      }).join('') +
        '<span class="muted small" style="margin:0 4px">结果</span>' +
        [['', '全部'], ['ok', '成功'], ['error', '失败'], ['warn', '警告']].map(function (pair) {
          return '<button type="button" class="btn btn-sm btn-subtle" data-act="audit-result-quick" ' +
            'data-result="' + pair[0] + '">' + pair[1] + '</button>';
        }).join('') + '</div>' +
      '<div class="filter-actions">' +
        '<button type="submit" class="btn btn-primary">' + ico('search') + ' 查询</button>' +
        '<button type="button" class="btn btn-subtle" data-act="audit-reset">重置</button>' +
        (isSuperadmin() ? '<button type="button" class="btn btn-ghost" data-act="audit-export" title="按当前筛选条件导出（完整，不截断）">' + ico('download') + ' 导出 CSV</button>' : '') +
      '</div>' +
    '</form>';
  }

  function backupStatusBadge(status) {
    if (status === 'ok') return '<span class="badge badge-ok">成功</span>';
    if (status === 'warn') return '<span class="badge badge-warn">部分失败</span>';
    if (status === 'error') return '<span class="badge badge-danger">失败</span>';
    return '<span class="badge badge-muted">未运行</span>';
  }

  async function viewBackups(route, token) {
    if (!isSuperadmin()) {
      setView(pageHead('备份策略') + noPermissionState('查看备份策略'));
      return;
    }
    setView(loadingView('正在加载备份策略…', { cards: false }));
    const [policiesResult, backupsResult, drillsResult, integrityResult] = await Promise.all([
      settle(api('/backup-policies')),
      settle(api('/backups')),
      settle(api('/backup-drills')),
      settle(api('/backups/integrity')),
    ]);
    if (token !== routeToken) return;
    const policies = policiesResult.ok ? (policiesResult.data.items || []) : [];
    state.backupsData = { policies: policies };
    const backups = backupsResult.ok ? (backupsResult.data.items || []) : [];
    const drills = drillsResult.ok ? (drillsResult.data.items || []) : [];
    const integrity = integrityResult.ok ? (integrityResult.data.integrity || {}) : {};
    const policyRows = policies.map(function (policy) {
      const scope = policy.scope || {};
      const scopeText = scope.all ? '全部仓库'
        : [ (scope.groups || []).length ? '组 ' + scope.groups.join(',') : '',
            (scope.repos || []).length ? '仓库 ' + scope.repos.join(',') : '' ].filter(Boolean).join(' / ') || '未选择';
      return '<tr>' +
        '<td><strong>' + esc(policy.name) + '</strong>' + (policy.enabled ? '' : ' <span class="badge badge-muted">已停用</span>') + '</td>' +
        '<td class="small">' + esc(scopeText) + '</td>' +
        '<td class="small mono">' + esc(policy.schedule) + '</td>' +
        '<td class="small">' + esc((policy.kinds || []).join('/')) + '</td>' +
        '<td class="small">' + esc(policy.keep_count) + ' 份 / ' + esc(policy.keep_days) + ' 天</td>' +
        '<td class="small mono">' + esc(policy.target_dir || '默认') + '</td>' +
        '<td class="small">' + (policy.last_run ? esc(fmtDateTime(policy.last_run)) : '—') + '</td>' +
        '<td>' + backupStatusBadge(policy.last_status) + '</td>' +
        '<td class="cell-actions">' +
          '<button type="button" class="btn btn-sm btn-primary" data-act="backup-policy-run" data-id="' + esc(policy.id) + '">立即执行</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="backup-policy-drill" data-id="' + esc(policy.id) + '">演练</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="backup-policy-edit" data-id="' + esc(policy.id) + '">编辑</button>' +
          '<button type="button" class="btn btn-sm btn-danger" data-act="backup-policy-delete" data-id="' + esc(policy.id) + '">删除</button>' +
        '</td></tr>';
    }).join('');
    const backupRows = backups.slice(0, 20).map(function (item) {
      const integrityBadge = !(item.integrity && item.integrity.status)
        ? '<span class="badge badge-muted">未校验</span>'
        : (item.integrity.status === 'ok'
            ? '<span class="badge badge-ok">通过</span>'
            : '<span class="badge badge-danger" title="' + esc(item.integrity.reason || '') + '">失败</span>');
      return '<tr><td class="mono">' + esc(item.id) + '</td><td>' + esc(item.repo) + '</td>' +
        '<td>' + esc(item.kind) + '</td><td>' + esc(item.size_text) + '</td>' +
        '<td class="small mono">' + esc(item.path) + '</td>' +
        '<td class="small">' + esc(fmtDateTime(item.created_at)) + '</td>' +
        '<td>' + (item.available ? '<span class="badge badge-ok">可用</span>' : '<span class="badge badge-danger">缺失</span>') + '</td>' +
        '<td>' + integrityBadge + '</td></tr>';
    }).join('');
    const drillRows = drills.slice(0, 20).map(function (item) {
      return '<tr><td class="small">' + esc(fmtDateTime(item.created_at)) + '</td>' +
        '<td>' + esc(item.repo) + '</td>' +
        '<td>' + (item.ok ? '<span class="badge badge-ok">通过</span>' : '<span class="badge badge-danger">失败</span>') + '</td>' +
        '<td class="small">' + esc(item.seconds) + 's</td>' +
        '<td class="small">r' + esc(item.source_revision) + ' / r' + esc(item.restored_revision) + '</td>' +
        '<td class="small">' + esc(item.files) + '</td>' +
        '<td class="muted small">' + esc(item.error || '') + '</td></tr>';
    }).join('');
    setView(
      pageHead('备份策略', '按组/仓库定时备份，双保留（份数+天数），并定期校验完整性、恢复到临时仓库验证可恢复性。' +
        helpTip('hotcopy 是整库副本，恢复最快；dump 是单文件转储，便于迁移。目标目录留空则写到默认的 admin\\backups；建议放第二块盘或 NAS。'),
        '<button type="button" class="btn btn-subtle" data-act="backup-integrity-latest">校验最新副本</button>' +
        '<button type="button" class="btn btn-subtle" data-act="backup-integrity-all">全量完整性校验</button>' +
        (can('manage_users') ? '<button type="button" class="btn btn-primary" data-act="backup-policy-create">' + ico('plus') + ' 新建策略</button>' : '') +
        refreshButton()) +
      '<div class="metric-grid" style="margin-bottom:14px">' +
        metricCard('策略', String(policies.length), 'recycle', '启用 ' + policies.filter(function (p) { return p.enabled; }).length + ' 个') +
        metricCard('备份', String(backups.length), 'download', '最新 ' + (backups[0] ? fmtDateTime(backups[0].created_at) : '无')) +
        metricCard('最近演练', drills.length ? (drills[0].ok ? '通过' : '失败') : '无', 'shield', drills[0] ? fmtDateTime(drills[0].created_at) : '尚未演练') +
      '</div>' +
      '<section class="panel" style="margin-bottom:18px"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">备份完整性</h2><span class="panel-sub">L1 全量 sha256 + L2 最新 hotcopy svnadmin verify（每周日 05:00 自动）</span></div></div>' +
        '<div class="panel-body">' + (integrity.last_run
          ? '<p class="small">最近校验：' + esc(fmtDateTime(integrity.last_run)) + ' · scope=' + esc(integrity.scope) +
            ' · 检查 ' + esc(integrity.checked) + ' 份 / 通过 ' + esc(integrity.ok) +
            ' · 失败 ' + esc((integrity.failed || []).length) + '（最新副本失败 ' + esc(integrity.latest_failed) + '）' +
            ' · 深度 ' + esc(integrity.deep_checked) + ' 份 · 覆盖率 ' + esc(integrity.coverage_pct) + '%' +
            (integrity.next_run ? ' · 下次 ' + esc(fmtDateTime(integrity.next_run)) : '') + '</p>' +
            ((integrity.failed || []).length
              ? '<p class="small">失败清单：' + esc((integrity.failed || []).slice(0, 8).map(function (item) {
                  return item.id + ' / ' + item.repo + '：' + item.reason; }).join('；')) + '</p>'
              : '')
          : '<p class="muted">尚未执行完整性校验。可点上方按钮手动执行，或等待每周自动任务。</p>') + '</div></section>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">策略</h2></div></div>' +
        '<div class="panel-body flush">' + (policies.length
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">名称</th><th scope="col">范围</th><th scope="col">计划</th><th scope="col">类型</th><th scope="col">保留</th><th scope="col">目标目录</th><th scope="col">上次运行</th><th scope="col">状态</th><th class="cell-actions">操作</th></tr></thead><tbody>' + policyRows + '</tbody></table></div>'
          : emptyState({ icon: 'recycle', title: '还没有备份策略', desc: '新建策略后，后台会按计划自动备份并校验恢复。' })) +
      '</div></section>' +
      '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">最近备份</h2><span class="panel-sub">最新 20 条</span></div></div>' +
        '<div class="panel-body flush">' + (backups.length
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">ID</th><th scope="col">仓库</th><th scope="col">类型</th><th scope="col">大小</th><th scope="col">路径</th><th scope="col">时间</th><th scope="col">状态</th><th scope="col">完整性</th></tr></thead><tbody>' + backupRows + '</tbody></table></div>'
          : '<p class="muted" style="padding:14px">暂无备份。</p>') +
      '</div></section>' +
      '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">恢复演练</h2><span class="panel-sub">恢复临时仓库 → verify → rev/文件数比对 → 清理</span></div></div>' +
        '<div class="panel-body flush">' + (drills.length
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">时间</th><th scope="col">仓库</th><th scope="col">结果</th><th scope="col">耗时</th><th scope="col">版本</th><th scope="col">文件数</th><th scope="col">错误</th></tr></thead><tbody>' + drillRows + '</tbody></table></div>'
          : '<p class="muted" style="padding:14px">还没有演练记录。可对策略点「演练」，或先执行一次备份。</p>') +
      '</div></section>'
    );
  }

  function openBackupPolicyModal(policy) {
    const data = policy || { scope: {}, kinds: ['hotcopy'], schedule: 'daily 02:00',
      keep_count: 10, keep_days: 30, enabled: true, drill_enabled: false, target_dir: '' };
    const scope = data.scope || {};
    const mode = scope.all ? 'all' : ((scope.groups || []).length ? 'groups' : ((scope.repos || []).length ? 'repos' : 'repos'));
    openFormModal({
      title: policy ? '编辑备份策略' : '新建备份策略',
      subtitle: '后台每 60 秒检查一次计划，单仓失败不会阻断整批',
      submitText: policy ? '保存策略' : '创建策略',
      wide: true,
      body:
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="bp-name">名称</label><input id="bp-name" class="input" maxlength="80" value="' + esc(data.name || '') + '"></div>' +
          '<div class="field"><label class="field-label" for="bp-schedule">计划（daily HH:MM / weekly mon HH:MM）</label><input id="bp-schedule" class="input mono" value="' + esc(data.schedule || 'daily 02:00') + '"></div>' +
          '<div class="field"><label class="field-label" for="bp-count">保留份数</label><input id="bp-count" class="input" type="number" min="1" max="200" value="' + esc(data.keep_count || 10) + '"></div>' +
          '<div class="field"><label class="field-label" for="bp-days">保留天数</label><input id="bp-days" class="input" type="number" min="0" max="3650" value="' + esc(data.keep_days || 30) + '"></div>' +
          '<div class="field"><label class="field-label">类型</label><label class="check"><input type="checkbox" id="bp-hotcopy"' + ((data.kinds || []).indexOf('hotcopy') >= 0 ? ' checked' : '') + '> hotcopy（日常）</label>' +
            '<label class="check"><input type="checkbox" id="bp-dump"' + ((data.kinds || []).indexOf('dump') >= 0 ? ' checked' : '') + '> dump（周备）</label></div>' +
          '<div class="field"><label class="field-label" for="bp-target">目标目录（留空用默认，可填独立盘/UNC）</label><input id="bp-target" class="input mono" value="' + esc(data.target_dir || '') + '"></div>' +
        '</div>' +
        '<div class="field"><label class="field-label" for="bp-scope-mode">范围</label>' +
          '<select id="bp-scope-mode" class="input"><option value="all"' + (mode === 'all' ? ' selected' : '') + '>全部仓库</option>' +
          '<option value="groups"' + (mode === 'groups' ? ' selected' : '') + '>按组</option>' +
          '<option value="repos"' + (mode === 'repos' ? ' selected' : '') + '>指定仓库</option></select></div>' +
        '<div class="field"><label class="field-label" for="bp-groups">组（逗号分隔，scope=按组时用）</label><input id="bp-groups" class="input mono" value="' + esc((scope.groups || []).join(',')) + '"></div>' +
        '<div class="field"><label class="field-label" for="bp-repos">仓库（逗号分隔）</label><input id="bp-repos" class="input mono" value="' + esc((scope.repos || []).join(',')) + '"></div>' +
        '<label class="check"><input type="checkbox" id="bp-enabled"' + (data.enabled ? ' checked' : '') + '> 启用策略</label>' +
        '<label class="check"><input type="checkbox" id="bp-drill"' + (data.drill_enabled ? ' checked' : '') + '> 启用恢复演练标记</label>',
      async onSubmit({ form }) {
        const scopeMode = form.querySelector('#bp-scope-mode').value;
        const body = {
          name: String(form.querySelector('#bp-name').value || '').trim(),
          schedule: String(form.querySelector('#bp-schedule').value || 'daily 02:00').trim(),
          kinds: [form.querySelector('#bp-hotcopy').checked ? 'hotcopy' : '', form.querySelector('#bp-dump').checked ? 'dump' : ''].filter(Boolean),
          keep_count: Number(form.querySelector('#bp-count').value || 10),
          keep_days: Number(form.querySelector('#bp-days').value || 30),
          target_dir: String(form.querySelector('#bp-target').value || '').trim(),
          enabled: !!form.querySelector('#bp-enabled').checked,
          drill_enabled: !!form.querySelector('#bp-drill').checked,
          scope: {
            all: scopeMode === 'all',
            groups: scopeMode === 'groups' ? String(form.querySelector('#bp-groups').value || '').split(',').map(function (s) { return s.trim(); }).filter(Boolean) : [],
            repos: String(form.querySelector('#bp-repos').value || '').split(',').map(function (s) { return s.trim(); }).filter(Boolean),
          },
        };
        if (!body.name) throw new Error('请填写策略名称');
        if (!body.kinds.length) throw new Error('至少选择一种备份类型');
        if (policy) await api('/backup-policies/' + enc(policy.id), { method: 'PUT', body: body });
        else await api('/backup-policies', { method: 'POST', body: body });
        toast('策略已保存', 'ok');
        const route = parseRoute();
        await viewBackups(route, routeToken);
      },
    });
  }

  async function runBackupPolicy(id, drill) {
    const started = await api('/backup-policies/' + enc(id) + (drill ? '/drill' : '/run'), { method: 'POST', body: {} });
    toast(drill ? '演练已开始' : '备份已开始，可在下方查看结果', 'ok');
    const job = started.job || {};
    const done = await waitJob(job.id);
    if (drill) {
      const result = (done && done.result) || {};
      toast(result.ok ? '演练通过：r' + result.restored_revision + ' / ' + result.files + ' 文件' : '演练失败：' + (result.error || ''),
        result.ok ? 'ok' : 'error', 7000);
    } else {
      const result = (done && done.result) || {};
      toast('备份完成：成功 ' + (result.created || 0) + '，失败 ' + (result.failed || 0), (result.failed ? 'warn' : 'ok'), 7000);
    }
    const route = parseRoute();
    await viewBackups(route, routeToken);
  }

  async function viewAssetReport(route, token) {
    if (!can('manage_users')) {
      setView(pageHead('资产报表') + noPermissionState('查看资产报表'));
      return;
    }
    setView(loadingView('正在生成资产与权限健康报表…', { cards: false }));
    let report;
    try {
      const data = await api('/reports/assets');
      report = data.report || {};
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('资产报表') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const summary = report.summary || {};
    const rows = (report.groups || []).map(function (row) {
      const risk = [];
      if (row.zombie) risk.push(row.zombie + ' 僵尸库');
      if (row.long_rw) risk.push(row.long_rw + ' 长期rw');
      if (row.missing_groups) risk.push(row.missing_groups + ' 缺组');
      if (row.pending) risk.push(row.pending + ' 待审批');
      if (row.expiring) risk.push(row.expiring + ' 将到期');
      return '<tr>' +
        '<td><strong>' + esc(row.group) + '</strong>' + (row.display_name ? ' <span class="muted small">' + esc(row.display_name) + '</span>' : '') + '</td>' +
        '<td>' + esc(row.repos) + '</td><td>' + esc(row.size_text) + '</td><td>' + esc(row.members) + '</td>' +
        '<td>' + (row.zombie ? '<span class="badge badge-warn">' + esc(row.zombie) + '</span>' : '0') + '</td>' +
        '<td>' + (row.long_rw ? '<span class="badge badge-warn">' + esc(row.long_rw) + '</span>' : '0') + '</td>' +
        '<td>' + (row.empty_group ? '<span class="badge badge-warn">空组</span>' : '') + '</td>' +
        '<td>' + (risk.length ? '<span class="muted small">' + esc(risk.join('、')) + '</span>' : '<span class="badge badge-ok">健康</span>') + '</td>' +
      '</tr>';
    }).join('');
    const listBlock = function (title, items, render) {
      if (!items || !items.length) return '';
      return '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">' + esc(title) + '</h2><span class="panel-sub">' + items.length + ' 项</span></div></div>' +
        '<div class="panel-body">' + items.map(render).join('') + '</div></section>';
    };
    const zombieBlock = listBlock('僵尸仓库（≥ ' + (report.thresholds && report.thresholds.zombie_days || 180) + ' 天无提交）',
      report.zombie_repos, function (item) {
        return '<div class="row-line"><span class="mono">' + esc(item.repo) + '</span> ' +
          '<span class="muted small">最后提交 ' + esc(item.last_changed || '未知') + ' · ' + esc(item.days) + ' 天前</span>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-open" data-name="' + esc(item.repo) + '">查看</button></div>';
      });
    const rwBlock = listBlock('长期持有的直接 rw（≥ ' + (report.thresholds && report.thresholds.long_rw_days || 90) + ' 天）',
      report.long_rw, function (item) {
        return '<div class="row-line"><span class="mono">' + esc(item.account) + '</span> 在 ' +
          '<span class="mono">' + esc(item.repo) + esc(item.path) + '</span> ' +
          '<span class="muted small">持有 ' + esc(item.days) + ' 天' + (item.expires_at ? ' · 到期 ' + esc(item.expires_at) : '') + '</span></div>';
      });
    const missingBlock = listBlock('缺组仓库（引用了不存在的组，当前不可访问）',
      report.missing_group_repos, function (item) {
        return '<div class="row-line"><span class="mono">' + esc(item.repo) + '</span> ' +
          '<span class="muted small">缺失 ' + esc((item.groups || []).map(function (g) { return '@' + g; }).join('、')) + '</span>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="repo-open" data-name="' + esc(item.repo) + '">查看</button></div>';
      });
    const repairButtons = '<div class="btn-row" style="margin-top:12px">' +
      ((report.missing_group_repos || []).length
        ? '<button type="button" class="btn btn-sm btn-primary" data-act="groups-create-missing">创建全部缺失组（' +
          report.missing_group_repos.length + '）</button>' : '') +
      ((report.empty_groups || []).length
        ? '<button type="button" class="btn btn-sm btn-subtle" data-act="groups-delete-empty">删除未引用空组（' +
          report.empty_groups.length + '）</button>' : '') +
      ((report.empty_groups || []).length || (report.orphan_groups || []).length
        ? '<button type="button" class="btn btn-sm btn-subtle" data-act="groups-merge">合并组…</button>' : '') +
      '</div>';
    const groupChips = function (title, names, tone) {
      if (!names || !names.length) return '';
      return '<div class="field" style="margin-top:12px"><span class="field-label">' + esc(title) + '（' + names.length + '）</span>' +
        '<div class="chip-row">' + names.map(function (name) {
          return '<span class="badge ' + (tone || 'badge-warn') + '">' + esc(name) + '</span>';
        }).join('') + '</div></div>';
    };
    setView(
      pageHead('资产报表', '按组汇总资产与权限风险：僵尸库、长期 rw、缺失组、空组/孤儿组、待审批与即将到期。',
        '<a class="btn btn-subtle" href="' + API_ROOT + '/reports/assets/export">' + ico('download') + ' 导出 CSV</a>' +
        refreshButton()) +
      '<div class="metric-grid" style="margin-bottom:14px">' +
        metricCard('组 / 仓库', String(summary.groups || 0) + ' / ' + String(summary.repos || 0), 'groups', '总体积 ' + esc(summary.size_text || '')) +
        metricCard('僵尸仓库', String(summary.zombie || 0), 'clock', '≥ ' + (report.thresholds && report.thresholds.zombie_days || 180) + ' 天无提交') +
        metricCard('长期 rw', String(summary.long_rw || 0), 'key', '需复核的直接写权限') +
        metricCard('风险项', String((summary.missing_groups || 0) + (summary.empty_groups || 0) + (summary.orphan_groups || 0)), 'alert', '缺组/空组/孤儿组') +
      '</div>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">按组汇总</h2>' +
        '<span class="panel-sub">' + (isSuperadmin() ? '全部组' : '仅显示你负责的组') + '</span></div></div>' +
        '<div class="panel-body flush">' + (rows
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">组</th><th scope="col">仓库</th><th scope="col">体积</th><th scope="col">成员</th><th scope="col">僵尸库</th><th scope="col">长期 rw</th><th scope="col">空组</th><th scope="col">风险</th></tr></thead><tbody>' + rows + '</tbody></table></div>'
          : emptyState({ icon: 'chart', title: '暂无数据', desc: '还没有可统计的组与仓库。' })) +
      '</div></section>' +
      '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">治理提示</h2></div></div>' +
        '<div class="panel-body">' +
          groupChips('空组（无成员）', report.empty_groups) +
          groupChips('孤儿组（未被任何仓库引用）', report.orphan_groups, 'badge-muted') +
          (report.empty_groups && report.empty_groups.length
            ? '<p class="muted small" style="margin-top:8px">到「分组」页可直接移除非必要空组，或补充成员。</p>' : '') +
          (report.orphan_groups && report.orphan_groups.length
            ? '<p class="muted small">孤儿组不影响访问，可在「分组」页确认后删除或接入仓库。</p>' : '') +
          (!report.empty_groups && !report.orphan_groups
            ? '<p class="muted small">没有空组或孤儿组。</p>' : '') + repairButtons +
        '</div></section>' +
      zombieBlock + rwBlock + missingBlock
    );
  }

  async function viewProductionImport(route, token) {
    if (!isSuperadmin()) {
      setView(pageHead('生产导入') + noPermissionState('执行生产导入'));
      return;
    }
    setView(loadingView('正在读取导入状态…', { cards: false }));
    let status;
    try {
      status = await api('/production-import/status');
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('生产导入') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const snapshots = status.snapshots || [];
    const snapshotRows = snapshots.map(function (item) {
      const users = item.users || {};
      return '<tr><td class="mono small">' + esc(item.id) + '</td>' +
        '<td class="small">' + esc(item.created_at || '—') + '</td>' +
        '<td>' + esc(item.actor || '—') + '</td>' +
        '<td class="small">+' + esc((users.added || []).length) + ' / ~' + esc((users.updated || []).length) + '</td>' +
        '<td class="cell-actions"><button type="button" class="btn btn-sm btn-danger" data-act="import-rollback" data-id="' + esc(item.id) + '">回滚到此快照</button></td></tr>';
    }).join('');
    setView(
      pageHead('生产导入', '导入生产 htpasswd（保留 apr1 哈希）与 groups.conf（含组成员），先看差异再执行，支持一键回滚。',
        refreshButton()) +
      '<div class="metric-grid" style="margin-bottom:14px">' +
        metricCard('当前账户', String(status.current_users || 0), 'users', 'htpasswd 行数') +
        metricCard('当前分组', String(status.current_groups || 0), 'groups', 'groups.conf 组数') +
        metricCard('导入文件', (status.import_files && status.import_files.htpasswd ? '已就绪' : '未放置'),
          'folder', status.import_dir || '') +
        metricCard('快照', String(snapshots.length), 'clock', '最近一次可回滚') +
      '</div>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">1. 粘贴或选择文件</h2>' +
        '<span class="panel-sub">服务器默认目录：' + esc(status.import_dir || '') + '</span></div></div>' +
        '<div class="panel-body">' +
          '<div class="form-grid">' +
            '<div class="field"><label class="field-label" for="imp-htpasswd-file">htpasswd 文件（apr1 哈希）</label>' +
              '<input id="imp-htpasswd-file" type="file" class="input">' +
              '<textarea id="imp-htpasswd" class="input mono" rows="6" placeholder="user:$apr1$..."></textarea></div>' +
            '<div class="field"><label class="field-label" for="imp-groups-file">groups.conf 文件</label>' +
              '<input id="imp-groups-file" type="file" class="input">' +
              '<textarea id="imp-groups" class="input mono" rows="6" placeholder="[groups]\ngroup1-hard = zhangsan,lisi"></textarea></div>' +
          '</div>' +
          '<label class="check"><input type="checkbox" id="imp-keep-existing" checked> 保留控制台现有账户（推荐，避免管理员失联）</label>' +
          '<label class="check"><input type="checkbox" id="imp-replace-groups"> 分组以生产文件为准（删除生产文件中没有的组）</label>' +
          '<div class="btn-row" style="margin-top:10px">' +
            '<button type="button" class="btn btn-primary" data-act="import-preview">解析并预览差异</button>' +
            '<button type="button" class="btn btn-subtle" id="imp-apply-btn" data-act="import-apply" disabled>确认导入</button>' +
          '</div>' +
          '<div id="imp-diff" style="margin-top:12px"></div>' +
        '</div></section>' +
      '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">导入快照</h2>' +
        '<span class="panel-sub">每次导入前的 htpasswd/groups.conf 快照，可回滚</span></div></div>' +
        '<div class="panel-body flush">' + (snapshots.length
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">快照</th><th scope="col">时间</th><th scope="col">操作者</th><th scope="col">用户变更</th><th class="cell-actions">操作</th></tr></thead><tbody>' + snapshotRows + '</tbody></table></div>'
          : '<p class="muted" style="padding:14px">还没有导入记录。首次确认导入后会自动生成快照。</p>') +
      '</div></section>'
    );
    bindImportFileReaders();
  }

  function renderImportDiff(diff) {
    const target = document.getElementById('imp-diff');
    if (!target) return;
    const users = diff.users || {};
    const groups = diff.groups || {};
    const changes = (groups.changes || []).map(function (item) {
      return '<div class="row-line"><span class="mono">' + esc(item.group) + '</span> ' +
        (item.new ? '<span class="badge badge-info">新建组</span> ' : '') +
        '<span class="muted small">+' + esc((item.added || []).length) + ' / -' + esc((item.removed || []).length) + '</span></div>';
    }).join('');
    const warnings = (diff.warnings || []).map(function (text) {
      return '<div class="callout callout-warn" style="margin:8px 0">' + esc(text) + '</div>';
    }).join('');
    target.innerHTML =
      '<div class="callout callout-info">账户：新增 ' + (users.added || []).length +
        '、更新 ' + (users.updated || []).length + '、删除 ' + (users.removed || []).length +
        '、最终 ' + (users.final || 0) + '；分组：变更 ' + (groups.changes || []).length +
        '、最终 ' + (groups.final || 0) + '。</div>' +
      ((users.added || []).length ? '<p class="small">新增账户：' + esc(users.added.join('、')) + '</p>' : '') +
      ((users.updated || []).length ? '<p class="small">更新密码：' + esc(users.updated.join('、')) + '</p>' : '') +
      ((users.removed || []).length ? '<p class="small">删除账户：' + esc(users.removed.join('、')) + '</p>' : '') +
      (changes ? '<div style="margin-top:8px">' + changes + '</div>' : '') +
      warnings;
    const applyBtn = document.getElementById('imp-apply-btn');
    if (applyBtn) applyBtn.disabled = false;
  }

  function importPayloadFromForm() {
    return {
      htpasswd: document.getElementById('imp-htpasswd').value,
      groups: document.getElementById('imp-groups').value,
      keep_existing: !!document.getElementById('imp-keep-existing').checked,
      replace_groups: !!document.getElementById('imp-replace-groups').checked,
    };
  }

  function bindImportFileReaders() {
    const pairs = [['imp-htpasswd-file', 'imp-htpasswd'], ['imp-groups-file', 'imp-groups']];
    pairs.forEach(function (pair) {
      const input = document.getElementById(pair[0]);
      if (!input) return;
      input.addEventListener('change', function () {
        const file = input.files && input.files[0];
        if (!file) return;
        const reader = new FileReader();
        reader.onload = function () {
          document.getElementById(pair[1]).value = String(reader.result || '');
          toast('已读取 ' + file.name, 'ok');
        };
        reader.readAsText(file, 'utf-8');
      });
    });
  }

  const LIFECYCLE_FLAGS = {
    no_owner: '无负责人', no_group: '无组', no_access: '无仓库权限',
    long_inactive: '长期无提交', expired: '已过期',
  };
  const LIFECYCLE_BUCKETS = {
    expired: '已过期', '0-30': '30 天内', '31-60': '31–60 天', '61-90': '61–90 天',
    later: '90 天以上', invalid: '日期无效', none: '未设置',
  };

  // 访问审计筛选以 URL（route.query）为唯一事实来源：刷新/深链/翻页都稳定；
  // 旧实现先 setView(loading) 再从空表单读条件，导致筛选项永远是空的。
  function accessAuditQuery(route) {
    const query = (route && route.query) || new URLSearchParams();
    const params = new URLSearchParams();
    ['user', 'repo', 'action', 'ip', 'days', 'legacy'].forEach(function (key) {
      const value = String(query.get(key) || '').trim();
      if (value) params.set(key, value);
    });
    if (!params.get('days')) params.set('days', '7');
    return params;
  }

  // 点「查询」/回车时从表单读条件，再写回 URL，由路由统一重新渲染。
  function applyAccessAuditFilters() {
    const params = accessAuditFormQuery();
    params.delete('page');
    replaceHash(hashFor('access-audit', Object.fromEntries(params.entries())));
    return viewAccessAudit(parseRoute(), routeToken);
  }

  function accessAuditFormQuery() {
    const form = document.getElementById('audit-filter');
    const params = new URLSearchParams();
    ['user', 'repo', 'action', 'ip', 'days'].forEach(function (key) {
      const input = form && form.querySelector('[name="' + key + '"]');
      const value = input ? String(input.value).trim() : '';
      if (value) params.set(key, value);
    });
    return params;
  }

  function auditIngestBannerHTML(data) {
    const ingest = data.ingest || {};
    const legacyCount = Number(data.legacy_count || 0);
    const legacyMode = String(data.legacy_mode || 'hide');
    const parts = [];
    if (legacyMode === 'only') {
      parts.push('<strong>当前显示旧审计数据原样（历史缺陷，不可用于统计）</strong>' +
        '<span>这些行由旧解析器产生，路径/账户不可信；仅供排查。</span>' +
        '<a class="btn btn-sm btn-subtle" href="' +
        hashFor('access-audit', { days: '7' }) + '">返回正常视图</a>');
    } else if (legacyCount > 0) {
      parts.push('<strong>旧审计数据不可用（历史缺陷）</strong>' +
        '<span>' + esc(legacyCount) + ' 条旧记录默认隐藏、不参与统计。</span>' +
        '<a class="btn btn-sm btn-subtle" href="' +
        hashFor('access-audit', { days: '7', legacy: 'only' }) + '">管理员查看旧数据原样</a>');
    }
    if (Number(ingest.parse_failed || 0) > 0) {
      const sample = (ingest.parse_failed_samples || [])[0] || '';
      parts.push('<strong>日志解析失败 ' + esc(ingest.parse_failed) + ' 行</strong>' +
        '<span>解析失败的行已计数、不静默丢弃；最近样例（悬停看全文）：' +
        '<code class="mono" title="' + esc(sample) + '">' + esc(String(sample).slice(0, 90)) +
        '</code></span>');
    }
    if (!ingest.file_exists) {
      parts.push('<strong>未找到 Apache 访问日志</strong><span class="mono">' +
        esc(ingest.path || '') + '</span>');
    }
    if (!parts.length) return '';
    return '<div class="quality-banner">' + parts.join('') + '</div>';
  }

  async function viewAccessAudit(route, token) {
    if (!can('manage_users')) {
      setView(pageHead('访问审计') + noPermissionState('查看访问审计'));
      return;
    }
    setView(loadingView('正在查询 SVN 访问日志…', { cards: false }));
    const params = accessAuditQuery(route);
    const currentPage = clampInt(route.query.get('page'), 1, 9999, 1);
    params.set('size', '50');
    params.set('page', String(currentPage));
    let data;
    let summary;
    let retention = { days: 180 };
    try {
      const results = await Promise.all([
        api('/access-audit?' + params.toString()),
        api('/access-audit/summary?days=' + (params.get('days') || '7') +
          '&legacy=' + encodeURIComponent(params.get('legacy') || 'hide')),
        api('/access-audit/retention').catch(function () { return { days: 180 }; }),
      ]);
      data = results[0];
      summary = results[1];
      retention = results[2] || { days: 180 };
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('访问审计') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const items = data.items || [];
    const stat = summary.summary || {};
    const rows = items.map(function (row) {
      const repoText = decodeUrlText(row.repo || '') || '—';
      const pathText = decodeUrlText(row.path || '/');
      const uriText = decodeUrlText(row.uri || '');
      return '<tr><td class="small mono">' + esc(fmtDateTime(row.ts)) + '</td>' +
        '<td><strong>' + esc(row.username || '-') + '</strong></td>' +
        '<td class="mono small">' + esc(row.ip || '-') + '</td>' +
        '<td>' + (row.action ? '<span class="badge badge-info" title="' + esc(row.action) + '">' + esc(auditActionDisplay(row.action)) + '</span>' : '<span class="muted small">—</span>') + '</td>' +
        '<td class="mono small"><span class="ellipsis-cell" title="' + esc(repoText) + '">' + esc(repoText) + '</span></td>' +
        '<td class="mono small"><span class="ellipsis-cell" title="' + esc(uriText || pathText) + '">' + esc(pathText) + '</span></td>' +
        '<td>' + esc(row.status) + '</td>' +
        '<td class="cell-actions"><button type="button" class="btn btn-sm btn-subtle" data-act="audit-trace" data-user="' + esc(row.username) + '">追溯</button></td></tr>';
    }).join('');
    const topUsers = (stat.users || []).map(function (row) {
      return '<span class="badge badge-muted">' + esc(row.username) + '：' + esc(row.count) + '</span>';
    }).join(' ');
    const topRepos = (stat.repos || []).map(function (row) {
      return '<span class="badge badge-muted">' + esc(decodeUrlText(row.repo)) + '：' + esc(row.count) + '</span>';
    }).join(' ');
    setView(
      pageHead('访问审计', 'SVN 检出/导出/更新留痕（账户、IP、仓库、路径、动作、状态码），仅元数据。',
        '<a class="btn btn-subtle btn-sm" href="' + hashFor('access-audit', { action: '-', days: '7' }) + '">' + ico('shield') + ' 失败认证</a>' +
        '<a class="btn btn-subtle" data-act="audit-export" href="' + API_ROOT + '/access-audit/export?' + params.toString() + '">' + ico('download') + ' 导出 CSV</a>' +
        refreshButton()) +
      auditIngestBannerHTML(data) +
      '<div class="metric-grid" style="margin-bottom:14px">' +
        metricCard('近 7 天访问事件', String(stat.total || 0), 'monitor', '最近入库 ' + esc(data.ingest && data.ingest.last || '—')) +
        metricCard('当前筛选结果', String(data.total || 0), 'search', '第 ' + esc(data.page || 1) + '/' + esc(data.pages || 1) + ' 页') +
        metricCard('热门账户', String((stat.users || []).length), 'users', '按事件数') +
        metricCard('热门仓库', String((stat.repos || []).length), 'repo', '按事件数') +
      '</div>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">筛选</h2></div></div>' +
        '<div class="panel-body"><form id="audit-filter" class="form-grid">' +
          '<div class="field"><label class="field-label">账户</label><input class="input mono" name="user" value="' + esc(params.get('user') || '') + '"></div>' +
          '<div class="field"><label class="field-label">仓库</label><input class="input mono" name="repo" value="' + esc(decodeUrlText(params.get('repo') || '')) + '"></div>' +
          '<div class="field"><label class="field-label">动作</label><select class="input" name="action">' + auditActionOptionsHTML(params.get('action') || '') + '</select></div>' +
          '<div class="field"><label class="field-label">IP</label><input class="input mono" name="ip" value="' + esc(params.get('ip') || '') + '"></div>' +
          '<div class="field"><label class="field-label">最近天数</label><input class="input" name="days" type="number" min="1" max="180" value="' + esc(params.get('days') || '7') + '"></div>' +
        '</form>' +
        '<div class="btn-row"><button type="button" class="btn btn-primary btn-sm" data-act="audit-search">查询</button>' +
          '<button type="button" class="btn btn-subtle btn-sm" data-act="audit-clear">清空</button>' +
          '<label class="size-select">保留 <select id="audit-retention" class="input">' +
            [90, 180, 365, 730].map(function (days) {
              return '<option value="' + days + '"' + (Number(retention.days) === days ? ' selected' : '') + '>' + days + ' 天</option>';
            }).join('') + '</select></label>' +
          '<button type="button" class="btn btn-subtle btn-sm" data-act="audit-retention-save">保存保留策略</button></div>' +
        '<div style="margin-top:10px">' + topUsers + ' ' + topRepos + '</div>' +
      '</div></section>' +
      '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">访问事件</h2>' +
        '<span class="panel-sub">共 ' + esc(data.total || 0) + ' 条，按时间倒序</span></div></div>' +
        '<div class="panel-body flush">' + (items.length
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">时间</th><th scope="col">账户</th><th scope="col">IP</th><th scope="col">动作</th><th scope="col">仓库</th><th scope="col">路径</th><th scope="col">状态</th><th class="cell-actions">操作</th></tr></thead><tbody>' + rows + '</tbody></table></div>' +
            paginationHTML({ page: data.page || currentPage, pages: data.pages || 1, total: data.total, act: 'access-audit-page' })
          : emptyState({ icon: 'shield', title: '没有访问记录', desc: 'SVN checkout/export/update 后每分钟入库一次；请稍后刷新。' })) +
      '</div></section>' +
      '<div id="audit-trace-panel"></div>'
    );
  }

  async function auditTrace(username) {
    if (!username) return;
    const trace = await api('/access-audit/user/' + enc(username) + '?days=180');
    const repos = (trace.repos || []).map(function (row) {
      return '<tr><td class="mono">' + esc(decodeUrlText(row.repo)) + '</td><td>' + esc(row.count) + '</td>' +
        '<td class="small">' + esc((row.actions || []).map(auditActionDisplay).join('、')) + '</td>' +
        '<td class="small">' + esc((row.ips || []).join('、')) + '</td>' +
        '<td class="small mono break-all">' + esc((row.paths || []).slice(0, 5).map(decodeUrlText).join('、')) + '</td>' +
        '<td class="small">' + esc(fmtDateTime(row.first)) + ' ~ ' + esc(fmtDateTime(row.last)) + '</td>' +
        '<td>' + esc(humanSize(row.bytes || 0)) + '</td></tr>';
    }).join('');
    const panel = document.getElementById('audit-trace-panel');
    if (panel) {
      panel.innerHTML = '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">账户追溯：' + esc(username) + '</h2><span class="panel-sub">近 180 天 ' +
        esc(trace.events || 0) + ' 次访问</span></div></div><div class="panel-body flush">' + (repos
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">仓库</th><th scope="col">次数</th><th scope="col">动作</th><th scope="col">IP</th><th scope="col">路径样例</th><th scope="col">首次~末次</th><th scope="col">流量</th></tr></thead><tbody>' + repos + '</tbody></table></div>'
          : '<p class="muted" style="padding:14px">该账户没有访问记录。</p>') + '</div></section>';
    }
  }

  async function openRepoTransfer(name) {
    const [repoData, groupsData] = await Promise.all([api('/repos/' + enc(name)), api('/groups')]);
    const authz = (repoData.repo && repoData.repo.authz) || {};
    const refs = new Set();
    Object.keys(authz).forEach(function (path) {
      Object.keys(authz[path] || {}).forEach(function (account) {
        if (account.charAt(0) === '@') refs.add(account.slice(1));
      });
    });
    const fromOptions = Array.from(refs);
    const allGroups = (groupsData.items || []).map(function (group) { return group.name; });
    if (!fromOptions.length) { toast('该仓库没有 @组 授权，无需移交', 'warn'); return; }
    openFormModal({
      title: '移交仓库到其他组：' + name,
      subtitle: '会把授权配置中的 @源组 全部改写为 @目标组，并写审计；移交前可先预览影响',
      submitText: '预览并移交',
      body:
        '<div class="field"><label class="field-label" for="tr-from">源组</label><select id="tr-from" class="input">' +
          fromOptions.map(function (item) { return '<option value="' + esc(item) + '">@' + esc(item) + '</option>'; }).join('') +
        '</select></div>' +
        '<div class="field"><label class="field-label" for="tr-to">目标组</label><select id="tr-to" class="input">' +
          allGroups.map(function (item) { return '<option value="' + esc(item) + '">@' + esc(item) + '</option>'; }).join('') +
        '</select></div>',
      async onSubmit({ form }) {
        const from = form.querySelector('#tr-from').value;
        const to = form.querySelector('#tr-to').value;
        if (from === to) throw new Error('源组和目标组不能相同');
        const preview = await api('/repos/' + enc(name) + '/transfer', {
          method: 'POST', body: { from_group: from, to_group: to, dry_run: true },
        });
        const changes = preview.changes || [];
        if (!window.confirm('将改写 ' + changes.length + ' 条 @' + from + ' → @' + to +
          ' 的授权，是否继续？')) return;
        const result = await api('/repos/' + enc(name) + '/transfer', {
          method: 'POST', body: { from_group: from, to_group: to },
        });
        toast('已移交 @' + result.from_group + ' → @' + result.to_group + '（' + (result.changes || []).length + ' 条）', 'ok', 8000);
        await viewRepoDetail(parseRoute(), routeToken);
      },
    });
  }

  async function viewSla(route, token) {
    if (!can('manage_users')) {
      setView(pageHead('权限审批时效') + noPermissionState('查看权限审批时效'));
      return;
    }
    setView(loadingView('正在汇总权限审批时效…', { cards: false }));
    let report;
    try {
      report = (await api('/requests/sla')).report || {};
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('权限审批时效') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const summary = report.summary || {};
    const aging = (report.aging || []).map(function (bucket) {
      return '<span class="badge badge-muted">' + esc(bucket.label) + '：' + esc(bucket.count) + '</span>';
    }).join(' ');
    const overdueRows = (report.overdue || []).map(function (row) {
      return '<tr><td class="mono small">' + esc(row.id) + '</td><td>' + esc(row.requester) + '</td>' +
        '<td class="mono small">' + esc(row.repo) + esc(row.path || '/') + '</td>' +
        '<td>' + esc(row.access) + '</td><td><span class="badge badge-warn">' + esc(row.age_hours) + 'h</span></td>' +
        '<td class="small">' + esc(row.assignee || '—') + '</td>' +
        '<td class="cell-actions"><button type="button" class="btn btn-sm btn-subtle" data-act="sla-open" data-id="' + esc(row.id) + '">去处理</button></td></tr>';
    }).join('');
    const workloadRows = (report.workload || []).map(function (row) {
      return '<tr><td>' + esc(row.admin) + '</td><td>' + esc(row.pending) + '</td>' +
        '<td>' + esc(row.decided) + '</td><td>' + esc(row.avg_hours) + 'h</td>' +
        '<td>' + (row.decided ? esc(row.on_time_pct) + '%' : '—') + '</td></tr>';
    }).join('');
    const trendRows = (report.trend || []).map(function (row) {
      return '<tr><td class="mono">' + esc(row.week) + '</td><td>' + esc(row.created) + '</td>' +
        '<td>' + esc(row.decided) + '</td></tr>';
    }).join('');
    const expiringRows = (report.expiring || []).map(function (row) {
      return '<tr><td>' + esc(row.requester) + '</td><td class="mono small">' + esc(row.repo) + esc(row.path || '/') + '</td>' +
        '<td>' + esc(row.expires_at) + '</td><td><span class="badge ' +
        (row.days <= 7 ? 'badge-danger' : 'badge-warn') + '">' + esc(row.days) + ' 天</span></td></tr>';
    }).join('');
    const hourChoices = [8, 24, 48, 72];
    const currentHours = Number(summary.sla_pending_hours || 24);
    if (hourChoices.indexOf(currentHours) < 0) { hourChoices.push(currentHours); }
    hourChoices.sort(function (a, b) { return a - b; });
    const hourOptions = hourChoices.map(function (hours) {
      return '<option value="' + hours + '"' + (hours === currentHours ? ' selected' : '') +
        '>' + hours + '</option>';
    }).join('');
    setView(
      pageHead('权限审批时效', '待审批时效、超时申请、管理员工作量与权限到期情况。',
        '<label class="small" style="margin-right:10px">限时 ' +
          '<select id="sla-hours" class="input" style="width:auto;display:inline-block">' +
          hourOptions + '</select> 小时</label>' +
        '<a class="btn btn-subtle" href="' + API_ROOT + '/requests/sla/export">' + ico('download') + ' 导出 CSV</a>' +
        refreshButton()) +
      '<div class="metric-grid" style="margin-bottom:14px">' +
        metricCard('待审批', String(summary.pending || 0), 'clock', '超时 ' + (summary.overdue || 0) +
          '（限时 ' + (summary.sla_pending_hours || 24) + ' 小时）') +
        metricCard('30 天已处理', String(summary.decided_30 || 0), 'check', '平均 ' +
          (summary.avg_hours || 0) + 'h / P90 ' + (summary.p90_hours || 0) + 'h / ' +
          (summary.sla_decision_hours || 48) + 'h 内 ' + (summary.decision_sla_pct || 0) + '%') +
        metricCard('本周新增', String(summary.created_7d || 0), 'plus', '进行中 ' + (summary.approving || 0)) +
        metricCard('30 天内到期', String(summary.expiring_30 || 0), 'alert', '权限到期需复核') +
      '</div>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">待审批时长分布</h2></div></div>' +
        '<div class="panel-body">' + (aging || '<span class="muted">暂无待审批</span>') + '</div></section>' +
      '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main">' +
        '<h2 class="panel-title">超时申请</h2><span class="panel-sub">超过 ' + (summary.sla_pending_hours || 24) + ' 小时未处理</span></div></div>' +
        '<div class="panel-body flush">' + (overdueRows
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">ID</th><th scope="col">申请人</th><th scope="col">仓库/路径</th><th scope="col">权限</th><th scope="col">等待</th><th scope="col">受理人</th><th class="cell-actions">操作</th></tr></thead><tbody>' + overdueRows + '</tbody></table></div>'
          : '<p class="muted" style="padding:14px">没有超时申请。</p>') +
      '</div></section>' +
      '<div class="system-grid" style="margin-top:18px">' +
        '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">管理员工作量（30 天）</h2></div></div>' +
          '<div class="panel-body flush">' + (workloadRows
            ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">管理员</th><th scope="col">待处理</th><th scope="col">已处理</th><th scope="col">平均处理</th><th scope="col">按时决策</th></tr></thead><tbody>' + workloadRows + '</tbody></table></div>'
            : '<p class="muted" style="padding:14px">暂无数据。</p>') +
        '</div></section>' +
        '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">近 8 周趋势</h2></div></div>' +
          '<div class="panel-body flush">' + (trendRows
            ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">周</th><th scope="col">新增</th><th scope="col">已处理</th></tr></thead><tbody>' + trendRows + '</tbody></table></div>'
            : '<p class="muted" style="padding:14px">暂无数据。</p>') +
        '</div></section>' +
      '</div>' +
      (expiringRows
        ? '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">30 天内到期的权限</h2></div></div>' +
          '<div class="panel-body flush"><div class="table-wrap"><table class="data"><thead><tr><th scope="col">申请人</th><th scope="col">仓库/路径</th><th scope="col">到期</th><th scope="col">剩余</th></tr></thead><tbody>' + expiringRows + '</tbody></table></div></div></section>'
        : '')
    );
    const slaHours = document.getElementById('sla-hours');
    if (slaHours) {
      slaHours.addEventListener('change', async function () {
        try {
          const saved = await api('/requests/sla/settings', {
            method: 'PUT', body: { pending_hours: Number(slaHours.value) } });
          toast('限时已更新为 ' + saved.pending_hours + ' 小时', 'success', 2400);
          await viewSla(route, token);
        } catch (err) {
          toast('更新失败：' + ((err && err.message) || err), 'error', 3000);
        }
      });
    }
  }

  const HIGHRISK_LABELS = { purge: '彻底删除', dump: '源码导出', hook: '钩子修改', restore: '恢复覆盖', grant: '敏感仓库授权' };
  const HIGHRISK_STATE_LABELS = { pending: '待复核', approved: '已通过', executed: '已执行',
    rejected: '已拒绝', expired: '已过期', cancelled: '已取消', canceled: '已取消' };


  async function viewAccessReview(route, token) {
    if (!can('manage_users')) {
      setView(pageHead('权限复核') + noPermissionState('权限复核', '只有管理员可以复核授权。'));
      return;
    }
    const days = Number(route.query.get('days') || 90);
    const staleOnly = route.query.get('stale_only') === '1';
    const repo = route.query.get('repo') || '';
    const query = route.query.get('q') || '';
    const kind = route.query.get('kind') || '';
    const stateFilter = route.query.get('state') || '';
    const page = Math.max(1, Number(route.query.get('page') || 1));
    const sizeParam = Number(route.query.get('size') || 100);
    const size = [100, 200, 500].indexOf(sizeParam) >= 0 ? sizeParam : 100;
    setView(loadingView('正在加载授权清单…', { cards: false }));
    let data;
    try {
      data = await api('/access-review?days=' + encodeURIComponent(days) +
        '&stale_only=' + (staleOnly ? '1' : '0') + '&page=' + page + '&size=' + size +
        (repo ? '&repo=' + encodeURIComponent(repo) : '') +
        (query ? '&q=' + encodeURIComponent(query) : '') +
        (kind ? '&kind=' + encodeURIComponent(kind) : '') +
        (stateFilter ? '&state=' + encodeURIComponent(stateFilter) : ''));
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('权限复核') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const items = data.items || [];
    const summary = data.summary || {};
    const rows = items.map(function (row) {
      const decision = row.decision
        ? '<span class="badge ' + (row.decision === 'revoke' ? 'badge-danger' : (row.decision === 'readonly' ? 'badge-warn' : 'badge-ok')) + '">' +
            esc({ keep: '保持', revoke: '已撤销', readonly: '降只读', skip: '已跳过' }[row.decision] || row.decision) + '</span>' +
            '<div class="muted small">' + esc(row.decided_by) + ' · ' + esc(fmtDateTime(row.decided_at)) + '</div>'
        : '<span class="badge badge-muted">待复核</span>';
      const risk = [];
      if (row.stale) risk.push('> ' + days + ' 天未使用');
      if (row.access === 'rw') risk.push('长期 rw');
      if (row.kind === 'group') risk.push('共享组');
      return '<tr>' +
        '<td><a href="#/repos/' + encodeURIComponent(row.repo) + '?tab=access">' + esc(row.repo) + '</a></td>' +
        '<td class="mono small">' + esc(row.path) + '</td>' +
        '<td><strong>' + esc(row.account) + '</strong>' + (row.kind === 'group' ? ' <span class="badge badge-muted">组</span>' : '') +
          (row.owner ? '<div class="muted small">来源：' + esc(row.owner) + '</div>' : '') + '</td>' +
        '<td>' + esc(row.access) + '</td>' +
        '<td class="small">' + (row.last_used ? esc(fmtDateTime(row.last_used)) + (row.stale ? ' <span class="badge badge-warn">' + esc(row.stale_days) + ' 天</span>' : '') : '<span class="muted">无记录</span>') + '</td>' +
        '<td class="small">' + (row.source === 'request' ? '<span class="badge badge-info">申请单</span>' : '手工') + '</td>' +
        '<td class="small">' + (risk.length ? risk.map(function (r) { return '<span class="badge badge-warn">' + esc(r) + '</span>'; }).join(' ') : '—') + '</td>' +
        '<td>' + decision + '</td>' +
        '<td class="cell-actions">' +
          (row.decision ? '' :
            '<button type="button" class="btn btn-xs btn-subtle" data-act="review-keep" data-repo="' + esc(row.repo) + '" data-path="' + esc(row.path) + '" data-account="' + esc(row.account) + '">保持</button>' +
            (row.access === 'rw' ? '<button type="button" class="btn btn-xs btn-subtle" data-act="review-readonly" data-repo="' + esc(row.repo) + '" data-path="' + esc(row.path) + '" data-account="' + esc(row.account) + '">降只读</button>' : '') +
            '<button type="button" class="btn btn-xs btn-danger" data-act="review-revoke" data-repo="' + esc(row.repo) + '" data-path="' + esc(row.path) + '" data-account="' + esc(row.account) + '">撤销</button>') +
        '</td></tr>';
    }).join('');
    setView(
      pageHead('权限复核', '按仓库/路径复核账户与组授权：显示最近使用、来源和风险标签；保持/降只读/撤销均写审计，不能复核自己的授权，共享组仅超管可调。',
        '<button type="button" class="btn btn-subtle" data-act="access-simulate">' + ico('key') + ' 模拟访问</button>' +
        '<a class="btn btn-subtle" href="' + API_ROOT + '/access-review/export?days=' + encodeURIComponent(days) + '" target="_blank" rel="noopener">导出 CSV</a>' +
        refreshButton()) +
      '<div class="filter-bar">' +
        '<label class="filter-item">未使用超过 <select id="review-days" class="input">' +
          [30, 90, 180, 365].map(function (value) { return '<option value="' + value + '"' + (value === days ? ' selected' : '') + '>' + value + ' 天</option>'; }).join('') + '</select></label>' +
        '<label class="check"><input type="checkbox" id="review-stale"' + (staleOnly ? ' checked' : '') + '> 只看未使用</label>' +
        '<select id="review-kind" class="input"><option value="">全部对象</option>' +
          '<option value="account"' + (kind === 'account' ? ' selected' : '') + '>账户</option>' +
          '<option value="group"' + (kind === 'group' ? ' selected' : '') + '>组</option>' +
          '<option value="special"' + (kind === 'special' ? ' selected' : '') + '>通配/匿名</option></select>' +
        '<select id="review-state" class="input"><option value="">全部复核状态</option>' +
          '<option value="pending"' + (stateFilter === 'pending' ? ' selected' : '') + '>待复核</option>' +
          '<option value="decided"' + (stateFilter === 'decided' ? ' selected' : '') + '>已复核</option></select>' +
        '<div class="list-search">' + ico('search') + '<input id="review-q" class="input search-input" placeholder="仓库/路径/账户…" value="' + esc(query) + '"></div>' +
        '<label class="size-select">每页 <select id="review-size" class="input">' +
          [100, 200, 500].map(function (value) {
            return '<option value="' + value + '"' + (size === value ? ' selected' : '') + '>' + value + '</option>';
          }).join('') + '</select></label>' +
        '<button type="button" class="btn btn-primary btn-sm" data-act="review-filter">查询</button>' +
      '</div>' +
      '<div class="metric-grid" style="margin-bottom:14px">' +
        metricCard('授权规则', String(summary.total || 0), 'lock', '账户 ' + (summary.accounts || 0) + ' / 组 ' + (summary.groups || 0)) +
        metricCard('超期未使用', String(summary.stale || 0), 'clock', '超过 ' + days + ' 天') +
        metricCard('已复核', String(summary.decided || 0), 'shield', '保持/降只读/撤销') +
      '</div>' +
      '<section class="panel"><div class="panel-body flush">' + (items.length
        ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">仓库</th><th scope="col">路径</th><th scope="col">对象</th><th scope="col">权限</th><th scope="col">最近使用</th><th scope="col">来源</th><th scope="col">风险</th><th scope="col">复核状态</th><th class="cell-actions">操作</th></tr></thead><tbody>' + rows + '</tbody></table></div>'
        : emptyState({ icon: 'key', title: '没有需要复核的授权', desc: '当前筛选条件下没有授权规则。' })) + '</div></section>' +
      ((data.pages || 1) > 1
        ? paginationHTML({ page: page, pages: data.pages, total: data.total, act: 'review-page' })
        : '<p class="muted small" style="padding:8px 4px">共 ' + esc(data.total || 0) + ' 条</p>')
    );
  }

  function openAccessSimulator() {
    openFormModal({
      title: '模拟访问权限',
      subtitle: '只读计算某账户在某仓库/路径上的最终权限与命中来源，不会写入任何数据',
      submitText: '开始模拟',
      keepOpen: true,
      body:
        '<div class="field"><label class="field-label" for="sim-account">账户 *</label>' +
          '<input id="sim-account" class="input mono" placeholder="如 changhongyu" list="users-dl"></div>' +
        '<div class="field"><label class="field-label" for="sim-repo">仓库 *</label>' +
          '<input id="sim-repo" class="input mono" placeholder="仓库名（如 proj-pdf）"></div>' +
        '<div class="field"><label class="field-label" for="sim-path">路径</label>' +
          '<input id="sim-path" class="input mono" value="/" placeholder="/"></div>' +
        '<div class="field"><label class="field-label" for="sim-op">操作</label>' +
          '<select id="sim-op" class="input"><option value="read">读取（r/rw 均可）</option>' +
          '<option value="write">写入（需要 rw）</option></select></div>' +
        '<div id="sim-result" class="callout" hidden></div>',
      onSubmit: async function (ctx) {
        const form = ctx.form;
        const result = await api('/permissions/simulate', {
          method: 'POST',
          body: {
            account: String((form.querySelector('#sim-account') || {}).value || '').trim(),
            repo: String((form.querySelector('#sim-repo') || {}).value || '').trim(),
            path: String((form.querySelector('#sim-path') || {}).value || '/').trim() || '/',
            op: String((form.querySelector('#sim-op') || {}).value || 'read'),
          },
        });
        const r = result.result || {};
        const box = form.querySelector('#sim-result');
        if (box) {
          box.hidden = false;
          box.className = 'callout ' + (r.allowed ? 'callout-ok' : 'callout-warn');
          box.innerHTML = '<strong>' + esc(r.account) + (r.allowed ? ' 允许' : ' 拒绝') +
            '（' + esc(r.op === 'write' ? '写' : '读') + '）</strong>' +
            '<p class="small">最终权限：' + esc(r.access_text || r.access) +
            ' · 来源：' + esc(r.source === 'user' ? '直接授权' : r.source === 'group' ? '组成员' :
              r.source === 'everyone' ? '所有人' : '无规则') +
            (r.from ? ' · 命中 ' + esc(r.from) : '') +
            (r.rule && r.rule !== 'none' ? ' · 规则 ' + esc(r.rule) : '') + '</p>' +
            '<p class="small">账户：' + (r.account_exists ? '在 htpasswd' : '不在 htpasswd') +
            (r.account_archived ? '（有停用存档）' : '') +
            ' · 组：' + esc((r.groups || []).join('、') || '无') +
            (r.broken ? ' · <span class="badge badge-warn">仓库引用了不存在的组，实际为 none</span>' : '') +
            '</p>';
        }
      },
    });
  }

  async function viewHighrisk(route, token) {
    if (!isSuperadmin()) {
      setView(pageHead('高危复核') + noPermissionState('查看高危复核'));
      return;
    }
    setView(loadingView('正在加载高危复核…', { cards: false }));
    let data;
    let config;
    try {
      [data, config] = await Promise.all([api('/highrisk'), api('/highrisk/config')]);
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('高危复核') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const items = data.items || [];
    const pending = items.filter(function (row) { return row.state === 'pending'; });
    const enforced = config.enforced || [];
    const rowHtml = function (row, showActions) {
      return '<tr><td class="mono small">' + esc(row.id) + '</td>' +
        '<td>' + esc(HIGHRISK_LABELS[row.kind] || row.kind) + '</td>' +
        '<td class="mono small">' + esc(row.repo || row.target) + '</td>' +
        '<td>' + esc(row.requester) + '</td>' +
        '<td class="small">' + esc(row.reason || '') + '</td>' +
        '<td class="small">' + esc(fmtDateTime(row.created_at)) + '</td>' +
        '<td>' + (row.state === 'pending'
          ? '<span class="badge badge-warn">待复核</span>' +
            (row.can_approve ? ' <span class="muted small">剩 ' + Math.ceil((row.expires_in || 0) / 3600) + 'h</span>' : '')
          : '<span class="badge ' + (row.state === 'approved' || row.state === 'executed' ? 'badge-ok'
            : row.state === 'rejected' || row.state === 'expired' ? 'badge-muted' : 'badge-danger') + '">' +
            esc(HIGHRISK_STATE_LABELS[row.state] || row.state) + '</span>') + '</td>' +
        '<td class="cell-actions">' + (showActions && row.can_approve
          ? '<button type="button" class="btn btn-sm btn-primary" data-act="highrisk-approve" data-id="' + esc(row.id) + '">通过</button>' +
            '<button type="button" class="btn btn-sm btn-danger" data-act="highrisk-reject" data-id="' + esc(row.id) + '">拒绝</button>'
          : '') + (showActions && state.me && row.requester === state.me.user
          ? '<button type="button" class="btn btn-sm btn-subtle" data-act="highrisk-cancel" data-id="' + esc(row.id) + '">取消</button>'
          : '') + '</td></tr>';
    };
    const pendingRows = pending.map(function (row) { return rowHtml(row, true); }).join('');
    const history = items.filter(function (row) { return row.state !== 'pending'; }).slice(0, 30)
      .map(function (row) { return rowHtml(row, false); }).join('');
    const toggles = ['purge', 'dump', 'hook', 'restore'].map(function (kind) {
      return '<label class="check"><input type="checkbox" class="highrisk-kind" value="' + kind + '"' +
        (enforced.indexOf(kind) >= 0 ? ' checked' : '') + '> ' + esc(HIGHRISK_LABELS[kind]) + '</label>';
    }).join(' ');
    setView(
      pageHead('高危复核', '彻底删除、源码导出、钩子修改等操作需另一名超级管理员确认；24 小时未处理自动作废。',
        refreshButton()) +
      '<div class="metric-grid" style="margin-bottom:14px">' +
        metricCard('待复核', String(pending.length), 'lock', '禁止自批') +
        metricCard('强制复核类型', String(enforced.length) + ' / 4', 'shield', (enforced.map(function (k) { return HIGHRISK_LABELS[k]; }).join('、') || '全部关闭')) +
        metricCard('历史记录', String(items.length), 'audit', '最近 100 条') +
      '</div>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">待复核</h2>' +
        '<span class="panel-sub">通过后会立即执行；导出类操作会生成 1 小时一次性下载链接</span></div></div>' +
        '<div class="panel-body flush">' + (pendingRows
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">ID</th><th scope="col">操作</th><th scope="col">对象</th><th scope="col">发起人</th><th scope="col">原因</th><th scope="col">发起时间</th><th scope="col">状态</th><th class="cell-actions">操作</th></tr></thead><tbody>' + pendingRows + '</tbody></table></div>'
          : '<p class="muted" style="padding:14px">没有待复核的高危操作。</p>') +
      '</div></section>' +
      '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">强制复核配置</h2>' +
        '<span class="panel-sub">默认：彻底删除 / 源码导出 / 钩子修改</span></div></div>' +
        '<div class="panel-body"><div class="btn-row">' + toggles +
        '<button type="button" class="btn btn-sm btn-primary" data-act="highrisk-save-config">保存</button></div>' +
        '<p class="muted small" style="margin-top:8px">恢复备份（restore）暂只支持拦截提示，执行需人工处理；关闭前请确认至少有两名超级管理员。</p></div></section>' +
      '<section class="panel" style="margin-top:18px"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">历史记录</h2></div></div>' +
        '<div class="panel-body flush">' + (history
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">ID</th><th scope="col">操作</th><th scope="col">对象</th><th scope="col">发起人</th><th scope="col">原因</th><th scope="col">发起时间</th><th scope="col">状态</th><th scope="col"></th></tr></thead><tbody>' + history + '</tbody></table></div>'
          : '<p class="muted" style="padding:14px">暂无历史。</p>') +
      '</div></section>'
    );
  }

  function openHighriskDecision(id, action) {
    openFormModal({
      title: action === 'approve' ? '通过高危复核' : '拒绝高危复核',
      subtitle: '操作会记录审计并通知发起人；不能复核自己发起的操作',
      submitText: action === 'approve' ? '确认通过' : '确认拒绝',
      body: '<div class="field"><label class="field-label" for="hr-note">备注</label>' +
        '<input id="hr-note" class="input" maxlength="300" placeholder="可选"></div>',
      async onSubmit({ form }) {
        const note = String(form.querySelector('#hr-note').value || '').trim();
        await api('/highrisk/' + enc(id) + '/' + action, { method: 'POST', body: { note: note } });
        toast(action === 'approve' ? '已通过并执行' : '已拒绝', 'ok', 7000);
        await viewHighrisk(parseRoute(), routeToken);
      },
    });
  }

  async function viewLifecycle(route, token) {
    if (!can('manage_users')) {
      setView(pageHead('账户看板') + noPermissionState('查看账户看板'));
      return;
    }
    setView(loadingView('正在汇总账户生命周期…', { cards: false }));
    let data;
    try {
      data = await api('/accounts/lifecycle');
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('账户看板') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const summary = data.summary || {};
    const items = data.items || [];
    const gate = data.gate || {};
    const flagFilter = String(route.query.get('flag') || '');
    const bucketFilter = String(route.query.get('bucket') || '');
    const visible = items.filter(function (row) {
      if (flagFilter && (row.flags || []).indexOf(flagFilter) < 0) return false;
      if (bucketFilter && row.bucket !== bucketFilter) return false;
      return true;
    });
    const rows = visible.map(function (row) {
      const flags = (row.flags || []).map(function (flag) {
        return '<span class="badge ' + (flag === 'expired' ? 'badge-danger' : 'badge-warn') + '">' +
          esc(LIFECYCLE_FLAGS[flag] || flag) + '</span>';
      }).join('');
      const expiry = row.expiry
        ? esc(row.expiry) + (row.days_left === null ? '' : ' <span class="muted small">(' +
            (row.days_left < 0 ? '已过期 ' + (-row.days_left) + ' 天' : '剩 ' + row.days_left + ' 天') + ')</span>')
        : '<span class="muted">—</span>';
      return '<tr data-flags="' + esc((row.flags || []).join(',')) + '" data-bucket="' + esc(row.bucket || '') + '">' +
        '<td><input type="checkbox" class="row-check" value="' + esc(row.username) + '"></td>' +
        '<td><strong>' + esc(row.username) + '</strong>' + (row.display_name ? ' <span class="muted small">' + esc(row.display_name) + '</span>' : '') + '</td>' +
        '<td>' + esc(row.role) + '</td>' +
        '<td class="small">' + (row.groups.length ? esc(row.groups.join('、')) : '<span class="muted">无</span>') + '</td>' +
        '<td class="small">' + (row.owner ? esc(row.owner) : '<span class="badge badge-warn">无负责人</span>') + '</td>' +
        '<td class="small">' + expiry + '</td>' +
        '<td class="small">' + esc(LIFECYCLE_BUCKETS[row.bucket] || row.bucket) + '</td>' +
        '<td class="small">' + (row.has_access ? esc(row.direct_rules) + ' 条直接规则' : '<span class="badge badge-warn">无权限</span>') + '</td>' +
        '<td class="small">' + (row.last_commit ? esc(row.last_commit).slice(0, 10) : '<span class="muted">—</span>') + '</td>' +
        '<td>' + (flags || '<span class="badge badge-ok">正常</span>') + '</td>' +
        '<td class="cell-actions">' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="lifecycle-renew" data-name="' + esc(row.username) + '" data-days="30">续期30</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="lifecycle-owner" data-name="' + esc(row.username) + '">负责人</button>' +
          '<button type="button" class="btn btn-sm btn-ghost" data-act="lifecycle-open" data-name="' + esc(row.username) + '">账户</button>' +
        '</td></tr>';
    }).join('');
    setView(
      pageHead('账户看板', '到期分桶、负责人/组/权限/活跃度风险，支持批量续期与指派负责人。',
        '<a class="btn btn-subtle" href="' + API_ROOT + '/accounts/lifecycle/export">' + ico('download') + ' 导出 CSV</a>' +
        refreshButton()) +
      '<div class="metric-grid" style="margin-bottom:14px">' +
        metricCard('账户总数', String(summary.total || 0), 'users',
          gate.accounts_imported ? '已导入生产账户' : '未达导入门槛（<10）') +
        metricCard('30 天内到期', String(summary.expiring_30 || 0), 'clock', '已过期 ' + (summary.expired || 0)) +
        metricCard('无负责人', String(summary.no_owner || 0), 'user', '需指派') +
        metricCard('无权限 / 长期无提交', String(summary.no_access || 0) + ' / ' + String(summary.long_inactive || 0),
          'alert', '清理候选') +
      '</div>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">账户清单</h2>' +
        '<span class="panel-sub" id="lifecycle-count">显示 ' + visible.length + ' / ' + items.length + ' 个账户</span></div>' +
        '<div class="panel-tools">' +
          '<select id="lifecycle-flag" class="input" data-act="lifecycle-filter"><option value="">全部标记</option>' +
            Object.keys(LIFECYCLE_FLAGS).map(function (flag) {
              return '<option value="' + flag + '"' + (flagFilter === flag ? ' selected' : '') + '>' + LIFECYCLE_FLAGS[flag] + '</option>';
            }).join('') + '</select>' +
          '<select id="lifecycle-bucket" class="input" data-act="lifecycle-filter"><option value="">全部到期</option>' +
            Object.keys(LIFECYCLE_BUCKETS).map(function (bucket) {
              return '<option value="' + bucket + '"' + (bucketFilter === bucket ? ' selected' : '') + '>' + LIFECYCLE_BUCKETS[bucket] + '</option>';
            }).join('') + '</select>' +
        '</div></div>' +
        '<div class="panel-body">' +
          '<div class="btn-row" style="margin-bottom:10px">' +
            '<button type="button" class="btn btn-sm btn-primary" data-act="lifecycle-batch-renew" data-days="30">选中续期 30 天</button>' +
            '<button type="button" class="btn btn-sm btn-subtle" data-act="lifecycle-batch-renew" data-days="90">选中续期 90 天</button>' +
            '<button type="button" class="btn btn-sm btn-subtle" data-act="lifecycle-batch-owner">选中指派负责人</button>' +
            '<span class="muted small" id="lifecycle-selected">已选 0</span>' +
          '</div>' +
        '</div>' +
        '<div class="panel-body flush">' + (visible.length
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col"></th><th scope="col">账户</th><th scope="col">角色</th><th scope="col">所属组</th>' +
            '<th scope="col">负责人</th><th scope="col">到期</th><th scope="col">分桶</th><th scope="col">权限</th><th scope="col">最近提交</th><th scope="col">标记</th><th class="cell-actions">操作</th></tr></thead>' +
            '<tbody>' + rows +
              '<tr id="lifecycle-empty-row" hidden><td colspan="11">' + emptyStateInline('没有符合条件的账户，调整筛选条件试试。') + '</td></tr>' +
            '</tbody></table></div>'
          : emptyState({ icon: 'users', title: '没有符合条件的账户', desc: '调整筛选条件试试。' })) +
      '</div></section>'
    );
    bindLifecycleChecks();
  }

  function lifecycleSelected() {
    return Array.from(document.querySelectorAll('.row-check:checked')).map(function (box) { return box.value; });
  }

  function bindLifecycleChecks() {
    const update = function () {
      const label = document.getElementById('lifecycle-selected');
      if (label) label.textContent = '已选 ' + lifecycleSelected().length;
    };
    $$('.row-check').forEach(function (box) { box.addEventListener('change', update); });
  }

  async function lifecycleRenew(usernames, days) {
    if (!usernames.length) { toast('请先选择账户', 'warn'); return; }
    const result = await api('/accounts/lifecycle/renew', { method: 'POST', body: { usernames: usernames, days: days } });
    const ok = (result.results || []).filter(function (item) { return item.ok; }).length;
    toast('已续期 ' + ok + ' / ' + usernames.length + ' 个账户（到期 ' + result.expiry + '）', 'ok', 7000);
    await viewLifecycle(parseRoute(), routeToken);
  }

  function lifecycleOwner(usernames) {
    if (!usernames.length) { toast('请先选择账户', 'warn'); return; }
    openFormModal({
      title: '指派负责人',
      subtitle: '负责人需存在于账户中；到期/离场通知会发给负责人、超管与组管理员',
      submitText: '保存负责人',
      body: '<div class="field"><label class="field-label" for="lifecycle-owner-input">负责人账户</label>' +
        '<input id="lifecycle-owner-input" class="input mono" list="users-dl" placeholder="留空表示清除"></div>',
      async onSubmit({ form }) {
        const owner = String(form.querySelector('#lifecycle-owner-input').value || '').trim();
        const result = await api('/accounts/lifecycle/owner', {
          method: 'POST', body: { usernames: usernames, owner: owner },
        });
        const ok = (result.results || []).filter(function (item) { return item.ok; }).length;
        toast('已更新 ' + ok + ' / ' + usernames.length + ' 个账户的负责人', 'ok', 7000);
        await viewLifecycle(parseRoute(), routeToken);
      },
    });
  }

  async function viewHandovers(route, token) {
    if (!isSuperadmin()) {
      setView(pageHead('交接记录') + noPermissionState('查看交接记录'));
      return;
    }
    setView(loadingView('正在加载交接记录…', { cards: false }));
    let data;
    let pendingData;
    try {
      const results = await Promise.all([api('/handovers'),
        api('/handovers/pending').catch(function () { return { items: [] }; })]);
      data = results[0];
      pendingData = results[1];
    } catch (err) {
      if (token !== routeToken) return;
      setView(pageHead('交接记录') + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const items = data.items || [];
    const pending = (pendingData && pendingData.items) || [];
    const pendingPanel = pending.length
      ? '<section class="panel" style="margin-bottom:16px"><div class="panel-head"><div class="panel-head-main">' +
          '<h2 class="panel-title">待复核交接</h2><span class="panel-sub">需要另一名超级管理员批准后才会执行</span></div></div>' +
          '<div class="panel-body flush"><div class="table-wrap"><table class="data"><thead><tr>' +
          '<th scope="col">提交时间</th><th scope="col">源账户</th><th scope="col">接收账户</th><th scope="col">申请人</th><th scope="col">原因</th><th class="cell-actions">复核</th>' +
          '</tr></thead><tbody>' + pending.map(function (item) {
            const self = state.me && String(state.me.user || '').toLowerCase() === String(item.actor || '').toLowerCase();
            return '<tr><td class="small">' + esc(fmtDateTime(item.created_at)) + '</td>' +
              '<td>' + esc(item.username) + '</td><td>' + esc(item.target) + '</td>' +
              '<td>' + esc(item.actor) + '</td><td class="small">' + esc(item.reason || '') + '</td>' +
              '<td class="cell-actions">' + (self
                ? '<span class="muted small">等待其他超管复核</span>'
                : '<button type="button" class="btn btn-sm btn-primary" data-act="handover-pending-approve" data-id="' + esc(item.id) + '">批准执行</button>' +
                  ' <button type="button" class="btn btn-sm btn-danger" data-act="handover-pending-reject" data-id="' + esc(item.id) + '">拒绝</button>') +
              '</td></tr>';
          }).join('') + '</tbody></table></div></div></section>'
      : '';
    const rows = items.map(function (item) {
      const canRollback = !item.rolled_back_at && item.items && item.items.some(function (i) { return i.ok; });
      const detail = (item.items || []).map(function (rule) {
        return '<div class="muted small">' + esc(rule.repo) + esc(rule.path) + ' · ' + esc(rule.mode) +
          (rule.target ? ' → ' + esc(rule.target) : '') + (rule.ok ? '' : ' (失败)') +
          (rule.note ? ' · ' + esc(rule.note) : '') + '</div>';
      }).join('');
      return '<tr>' +
        '<td class="small mono">' + esc(fmtDateTime(item.created_at)) + '</td>' +
        '<td>' + esc(item.username) + '</td>' +
        '<td>' + esc(item.actor) + '</td>' +
        '<td>' + esc(item.target || '—') + '</td>' +
        '<td>' + esc(item.mode || '') + '</td>' +
        '<td>' + ((item.items || []).length) + (item.groups && item.groups.length ? ' / ' + item.groups.length + ' 组' : '') + '</td>' +
        '<td class="muted small">' + esc(item.note || '') + '</td>' +
        '<td>' + (item.rolled_back_at
          ? '<span class="badge badge-muted">已回滚</span>'
          : '<span class="badge badge-ok">可回滚</span>') + '</td>' +
        '<td class="cell-actions">' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="handover-detail" data-id="' + esc(item.id) + '">明细</button>' +
          (canRollback ? '<button type="button" class="btn btn-sm btn-danger" data-act="handover-rollback" data-id="' + esc(item.id) + '">回滚</button>' : '') +
        '</td>' +
      '</tr>' +
      '<tr class="handover-detail-row" data-detail="' + esc(item.id) + '" hidden><td colspan="9">' + (detail || '<span class="muted small">无明细</span>') + '</td></tr>';
    }).join('');
    setView(
      pageHead('交接记录', '离场/到期处置产生的交接，可由超级管理员在 24 小时内回滚。',
        '<a class="btn btn-subtle" href="' + API_ROOT + '/handovers/export">' + ico('download') + ' 导出 CSV</a>' + refreshButton()) +
      pendingPanel +
      '<section class="panel"><div class="panel-body flush">' +
        (items.length
          ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">时间</th><th scope="col">离场人</th><th scope="col">操作者</th><th scope="col">接管人</th>' +
            '<th scope="col">模式</th><th scope="col">规则/组</th><th scope="col">备注</th><th scope="col">状态</th><th class="cell-actions">操作</th></tr></thead><tbody>' +
            rows + '</tbody></table></div>'
          : emptyState({ icon: 'clock', title: '还没有交接记录', desc: '离场处置或账户到期回收后，这里会出现可回滚的交接。' })) +
      '</div></section>'
    );
  }

  async function viewAudit(route, token) {
    setView(loadingView('正在加载审计日志…', { cards: false }));
    const filters = auditFiltersFromRoute(route);
    const data = await api(auditApiPath(filters));
    if (token !== routeToken) return;
    state.auditFilters = filters;
    state.auditActions = Array.isArray(data.actions) ? data.actions : [];
    setView(
      pageHead('审计日志', '记录仓库、授权、账户与管理员的所有变更操作，按时间倒序排列。',
        (isSuperadmin()
          ? '<button type="button" class="btn btn-subtle" data-act="audit-verify-chain">' +
            ico('shield') + ' 校验完整性</button>'
          : '') + refreshButton()) +
      '<section class="panel">' +
        panelHead('筛选条件', '支持操作者、动作、结果、日期范围与关键字') +
        '<div class="panel-body" id="audit-filter-box">' + auditFilterFormHTML(filters) + '</div>' +
      '</section>' +
      '<section class="panel">' +
        '<div class="panel-head"><div class="panel-head-main"><h2 class="panel-title">操作记录</h2>' +
          '<span class="panel-sub" id="audit-count"></span></div></div>' +
        '<div class="panel-body flush" id="audit-results"></div>' +
      '</section>'
    );
    renderAuditResults(filters, data);
  }

  function applyAuditFilters(form) {
    const filters = {
      actor: String((form.querySelector('#audit-actor') || {}).value || '').trim(),
      action: String((form.querySelector('#audit-action') || {}).value || '').trim(),
      result: String((form.querySelector('#audit-result') || {}).value || '').trim(),
      from: String((form.querySelector('#audit-from') || {}).value || '').trim(),
      to: String((form.querySelector('#audit-to') || {}).value || '').trim(),
      q: String((form.querySelector('#audit-q') || {}).value || '').trim(),
      hideScan: !!((form.querySelector('#audit-hide-scan') || {}).checked),
      page: 1,
    };
    if (filters.from && filters.to && filters.from > filters.to) {
      toast('开始日期不能晚于结束日期', 'error');
      return;
    }
    state.auditFilters = filters;
    try { localStorage.setItem('vsadmin.audit.hideScan', filters.hideScan ? '1' : '0'); }
    catch (e) { /* ignore */ }
    replaceHash(auditHash(filters));
    loadAuditResults(filters);
  }

  function resetAuditFilters() {
    const filters = { actor: '', action: '', result: '', from: '', to: '', q: '',
      hideScan: true, page: 1 };
    state.auditFilters = filters;
    replaceHash(auditHash(filters));
    onRoute();
  }

  function gotoAuditPage(page) {
    const filters = state.auditFilters;
    if (!filters) return;
    const pages = state.auditPages || 1;
    filters.page = Math.max(1, Math.min(pages, page));
    replaceHash(auditHash(filters));
    loadAuditResults(filters);
  }

  /* ======================================================================
   * 区块 19：系统健康
   * ==================================================================== */
  function pathRow(label, value) {
    const text = String(value || '—');
    return '<div class="path-row"><div class="path-row-main"><span class="path-label">' + esc(label) + '</span>' +
      '<span class="path-value mono">' + esc(text) + '</span></div>' +
      '<button type="button" class="icon-btn" data-act="copy-text" data-copy="' + esc(text) + '" aria-label="复制' + esc(label) + '" title="复制路径">' +
        ico('copy') + '</button></div>';
  }


  async function runVerifyAll(button) {
    const proceed = window.confirm('将依次校验全部仓库，大仓库可能耗时较久。任务在后台执行，可离开页面。继续？');
    if (!proceed) return;
    setBusy(button, true, '提交中…');
    try {
      const data = await api('/repos/verify-batch', { method: 'POST', body: {} });
      const jobId = data.job && data.job.id;
      if (!jobId) throw new Error('服务端没有返回任务编号');
      toast('已提交全量校验任务（' + (data.job.total || 0) + ' 个仓库）', 'info');
      const job = await waitJob(jobId, null, 60 * 60 * 1000);
      if (!job) { toast('任务状态未知', 'error'); return; }
      if (job.status === 'error') { toast('校验任务失败：' + job.error, 'error'); return; }
      const failed = (job.result && job.result.failed) || [];
      toast(failed.length
        ? '校验完成，' + failed.length + ' 个仓库有问题'
        : '全部 ' + job.done + ' 个仓库校验通过', failed.length ? 'error' : 'success');
      go(hashFor('system'));
    } catch (err) {
      toast(failMessage(err), 'error');
    } finally {
      setBusy(button, false);
    }
  }

  function settingsPanelHTML(data) {
    if (!data) return '';
    const install = data.install || {};
    const groups = data.groups || [];
    const infoRows = [
      ['版本', install.version], ['程序目录', install.install_root],
      ['数据目录', install.data_dir], ['仓库根', install.repos_root],
      ['模板目录', (install.template_dirs || []).join('；')],
      ['仓库 URL 前缀', install.repos_url_prefix],
      ['控制台端口', install.console_port],
    ];
    return '<section class="panel" id="settings-center-panel">' +
      panelHead('设置中心', '阈值与保留策略即时生效（worker/门禁下一轮读取）；路径类由安装器决定，只读', '') +
      '<div class="panel-body">' +
        '<h3 class="subtle-title">安装信息（只读）</h3>' +
        '<div class="table-wrap"><table class="data"><tbody>' +
          infoRows.map(function (row) {
            return '<tr><th scope="row" style="width:140px">' + esc(row[0]) + '</th><td class="mono">' +
              esc(row[1] === 0 ? '—' : (row[1] || '—')) + '</td></tr>';
          }).join('') + '</tbody></table></div>' +
        '<p class="muted small">' + esc(install.readonly_reason || '') + '</p>' +
        groups.map(function (group) {
          return '<h3 class="subtle-title">' + esc(group.name) + '</h3>' +
            '<div class="grid-2">' + group.fields.map(function (field) {
              return '<label class="field"><span>' + esc(field.label) + '（' + esc(field.unit) + '）</span>' +
                '<input class="input" type="number" data-setting="' + esc(field.key) + '" min="' + field.min +
                '" max="' + field.max + '" value="' + esc(field.value) + '">' +
                '<small class="muted">' + esc(field.description) + '（默认 ' + field.default + '）</small>' +
                '</label>';
            }).join('') + '</div>';
        }).join('') +
        '<div class="btn-row" style="margin-top:10px">' +
          '<button type="button" class="btn btn-sm btn-primary" data-act="settings-save">保存阈值与保留</button>' +
          '<span class="muted small">最近保存：' + esc(data.updated_at || '—') + '</span>' +
        '</div>' +
      '</div></section>';
  }

  function qualitySettingsPanelHTML(qs) {
    if (!qs) return '';
    const s = qs.settings || {};
    const e = qs.editable || {};
    const state = qs.backend_state || {};
    const keyPlaceholder = function (state) {
      return state && state.configured ? '已配置（留空不修改）' : '粘贴 API Key';
    };
    const modelText = (list) => (Array.isArray(list) ? list.join(', ') : '');
    return '<section class="panel" id="quality-settings-panel">' +
      panelHead('质量判定设置', '运行期可改，保存后写入 ' + esc(qs.path || '') +
        '；worker 下一轮（≤10 分钟）自动生效。密钥只写不回显。', '') +
      '<div class="panel-body">' +
        '<p class="small">当前：后端 <span class="badge ' +
          (state.mismatch ? 'badge-warn' : 'badge-ok') + '">' + esc(state.effective || s.backend || 'rules') +
          '</span> · 配置来源 <span class="mono">' + esc(qs.file_exists ? (qs.path || '') : '未创建') + '</span>' +
          (state.mismatch ? ' · <span class="badge badge-warn">任务参数与配置不一致</span>' : '') +
          ' · 判定模型 <span class="mono">' + esc(modelText(e.judge_models) || '（未配置）') + '</span></p>' +
        '<div class="grid-2">' +
          '<label class="field"><span>判定后端</span><select id="qs-backend" class="input">' +
            ['rules', 'classifier', 'llm'].map(function (item) {
              return '<option value="' + item + '"' + (e.backend === item ? ' selected' : '') + '>' +
                ({ rules: 'rules（规则红线）', classifier: 'classifier（分类器）', llm: 'llm（模型复核）' }[item]) +
                '</option>';
            }).join('') + '</select></label>' +
          '<label class="field"><span>运行模式</span><select id="qs-mode" class="input">' +
            ['auto', 'direct', 'worker'].map(function (item) {
              return '<option value="' + item + '"' + (e.mode === item ? ' selected' : '') + '>' + item + '</option>';
            }).join('') + '</select></label>' +
          '<label class="field"><span>统计窗口（天）</span><input id="qs-window" class="input" type="number" min="1" max="365" value="' +
            esc(e.window_days || 7) + '"></label>' +
          '<label class="field"><span>单模型超时（秒）</span><input id="qs-timeout" class="input" type="number" min="5" max="600" value="' +
            esc(e.per_model_timeout_sec || 25) + '"></label>' +
          '<label class="field"><span>熔断失败次数</span><input id="qs-breaker" class="input" type="number" min="1" max="50" value="' +
            esc(e.circuit_breaker_failures || 3) + '"></label>' +
          '<label class="field"><span>熔断冷却（秒）</span><input id="qs-cooldown" class="input" type="number" min="0" max="86400" value="' +
            esc(e.cooldown_sec || 300) + '"></label>' +
        '</div>' +
        '<h3 class="subtle-title">判定模型（按顺序尝试）</h3>' +
        '<div class="grid-2">' +
          '<label class="field"><span>提供方</span><input id="qs-provider" class="input" placeholder="siliconflow / deepseek" value="' +
            esc(e.judge_provider || '') + '"></label>' +
          '<label class="field"><span>接口地址</span><input id="qs-base" class="input mono" placeholder="https://api.siliconflow.cn/v1" value="' +
            esc(e.judge_base_url || '') + '"></label>' +
          '<label class="field"><span>模型（逗号分隔，按顺序）</span><input id="qs-models" class="input mono" value="' +
            esc(modelText(e.judge_models)) + '"></label>' +
          '<label class="field"><span>API Key</span><input id="qs-key" class="input mono" type="password" autocomplete="off" placeholder="' +
            esc(keyPlaceholder(e.judge_key)) + '"></label>' +
        '</div>' +
        '<h3 class="subtle-title">低质量复判 / 评审模型（可选）</h3>' +
        '<div class="grid-2">' +
          '<label class="field"><span>提供方</span><input id="qs-review-provider" class="input" value="' +
            esc(e.review_provider || '') + '"></label>' +
          '<label class="field"><span>模型（逗号分隔）</span><input id="qs-review-models" class="input mono" value="' +
            esc(modelText(e.review_models)) + '"></label>' +
          '<label class="field"><span>评审 API Key</span><input id="qs-review-key" class="input mono" type="password" autocomplete="off" placeholder="' +
            esc(keyPlaceholder(e.review_key)) + '"></label>' +
          '<label class="check-inline"><input type="checkbox" id="qs-confirm"' +
            (e.confirm_low_with_second_model ? ' checked' : '') + '> 低质量结论用第二模型复核</label>' +
        '</div>' +
        '<div class="btn-row" style="margin-top:10px">' +
          '<button type="button" class="btn btn-sm btn-primary" data-act="quality-settings-save">保存设置</button>' +
          '<button type="button" class="btn btn-sm btn-subtle" data-act="quality-settings-test">测试连接</button>' +
          '<span id="qs-test-result" class="small muted"></span>' +
        '</div>' +
      '</div></section>';
  }

  function qualitySettingsPayload() {
    const value = function (id) {
      const node = document.getElementById(id);
      return node ? String(node.value || '').trim() : '';
    };
    const payload = {
      backend: value('qs-backend'),
      mode: value('qs-mode'),
      window_days: Number(value('qs-window') || 7),
      per_model_timeout_sec: Number(value('qs-timeout') || 25),
      circuit_breaker_failures: Number(value('qs-breaker') || 3),
      cooldown_sec: Number(value('qs-cooldown') || 300),
      judge_provider: value('qs-provider'),
      judge_base_url: value('qs-base'),
      judge_models: value('qs-models'),
      review_provider: value('qs-review-provider'),
      review_models: value('qs-review-models'),
    };
    const key = value('qs-key');
    if (key) payload.judge_api_key = key;
    const reviewKey = value('qs-review-key');
    if (reviewKey) payload.review_api_key = reviewKey;
    const confirm = document.getElementById('qs-confirm');
    payload.confirm_low_with_second_model = !!(confirm && confirm.checked);
    return payload;
  }

  async function viewSystem(token) {
    setView(loadingView('正在加载系统状态…', { cards: false }));
    const [data, securityResult] = await Promise.all([
      api('/system'),
      settle(api('/security/overview')),
    ]);
    if (token !== routeToken) return;
    const seco = securityResult.ok ? (securityResult.data || {}) : {};
    const apache = data.apache || {};
    const disk = data.disk || {};
    const info = data.console || {};
    const paths = data.paths || {};
    const backups = data.backups || {};
    const repos = data.repos || {};
    const running = Boolean(apache.running);
    const tasks = data.tasks || [];
    const gates = data.gates || { items: [] };
    const capacity = data.capacity || { metrics: {}, disks: [] };
    const repoHealth = data.repo_health || {};
    const qualityStatus = data.quality || {};
    let usageReport = null;
    let anomalies = null;
    try { usageReport = (await api('/reports/usage?days=30').catch(function () { return null; }))?.report || null; } catch (err) { usageReport = null; }
    try { anomalies = await api('/reports/anomalies').catch(function () { return null; }); } catch (err) { anomalies = null; }
    let quotaOverview = null;
    try { quotaOverview = await api('/repos/quota-overview').catch(function () { return null; }); } catch (err) { quotaOverview = null; }
    let permissionRisks = null;
    try { permissionRisks = await api('/reports/permission-risks').catch(function () { return null; }); } catch (err) { permissionRisks = null; }
    let auditSchedule = null;
    try { auditSchedule = await api('/reports/audit-schedule').catch(function () { return null; }); } catch (err) { auditSchedule = null; }
    let apiTokens = null;
    try { apiTokens = await api('/tokens').catch(function () { return null; }); } catch (err) { apiTokens = null; }
    let webhooks = null;
    try { webhooks = await api('/webhooks').catch(function () { return null; }); } catch (err) { webhooks = null; }
    let reminderSettings = null;
    let hookHealth = null;
    let inspectStatus = null;
    try { hookHealth = await api('/system/hooks').catch(function () { return null; }); } catch (err) { hookHealth = null; }
    try { inspectStatus = await api('/system/inspect').catch(function () { return null; }); } catch (err) { inspectStatus = null; }
    // 系统设置需要二次验证登录密码：先用只读状态接口判断是否解锁，再决定要不要请求设置本体，
    // 避免未解锁时先撞 403 把浏览器控制台写脏（NativeShell 冒烟按控制台无错误判定）。
    let settingsLocked = false;
    let qualitySettings = null;
    let centerSettings = null;
    let settingsState = null;
    try { settingsState = await api('/system/settings-state'); } catch (err) { settingsState = null; }
    settingsLocked = !(settingsState && settingsState.unlocked);
    if (!settingsLocked) {
      try { qualitySettings = await api('/system/quality-llm'); } catch (err) { qualitySettings = null; }
      try { centerSettings = await api('/settings'); } catch (err) { centerSettings = null; }
    }

    try { reminderSettings = await api('/settings/reminders').catch(function () { return null; }); } catch (err) { reminderSettings = null; }
    const gateOk = gates.items.filter(function (gate) { return gate.ok; }).length;
    const gateUnconfigured = gates.items.filter(function (gate) {
      return gate.state === 'unconfigured'; }).length;
    const taskRows = tasks.map(function (item) {
      const stateText = item.state === 'Running' ? '运行中'
        : item.state === 'Ready' ? '就绪' : item.state === 'missing' ? '未注册' : esc(item.state);
      return '<tr><td>' + esc(item.name) + '</td>' +
        '<td>' + (item.state === 'missing' ? '<span class="badge badge-danger">未注册</span>'
          : '<span class="badge ' + (item.state === 'Running' ? 'badge-ok' : 'badge-info') + '">' + stateText + '</span>') + '</td>' +
        '<td class="small mono">' + esc(item.last_result === null || item.last_result === undefined ? '—' : item.last_result) + '</td>' +
        '<td class="small">' + esc(item.last_run || '—') + '</td>' +
        '<td class="small">' + esc(item.next_run || '—') + '</td></tr>';
    }).join('');
    const gateRows = gates.items.map(function (gate) {
      const state = gate.state || (gate.ok ? 'ok' : 'fail');
      const dot = state === 'ok' ? 'dot-ok' : (state === 'unconfigured' ? 'dot-warn' : 'dot-bad');
      const badge = state === 'ok'
        ? '<span class="badge badge-ok">通过</span>'
        : (state === 'unconfigured'
            ? '<span class="badge badge-warn">未配置</span>'
            : '<span class="badge badge-warn">待办</span>');
      return '<div class="health-item"><span class="dot ' + dot + '"></span>' +
        '<div class="health-main"><span class="health-label">' + esc(gate.label) + '</span>' +
        '<span class="health-sub">' + esc(gate.note || '') + '</span></div>' + badge + '</div>';
    }).join('');
    const metricRows = Object.keys(capacity.metrics || {}).map(function (key) {
      const item = capacity.metrics[key] || {};
      const labels = { admin_db: '控制台数据库', backups: '备份目录', recycle: '回收站', staging: 'staging',
        logs: '控制台日志', reports: '报表' };
      return '<tr><td>' + esc(labels[key] || key) + '</td><td class="small mono">' + esc(item.path || '') + '</td>' +
        '<td>' + esc(item.size_text || '—') + '</td></tr>';
    }).join('');
    const diskRows = (capacity.disks || []).map(function (item) {
      return '<tr><td>' + esc(item.label || '') + '</td><td class="mono">' + esc(item.drive || '') + '</td>' +
        '<td>' + esc(item.percent === undefined ? '—' : item.percent + '%') + '</td>' +
        '<td>' + esc(item.free_text || '—') + '</td></tr>';
    }).join('');
    const alertItems = Array.isArray(data.alerts) ? data.alerts : [];
    const alertUnread = typeof data.alerts_unread === 'number'
      ? data.alerts_unread
      : alertItems.filter(function (item) { return !item.read; }).length;
    // 同一事件 + 同一文案的告警聚合为一行（生产 19 条里有 18 条完全一样），
    // 显示次数与最近时间，行内“标记已读”一次标记整组。
    const alertGroups = (function () {
      const groups = [];
      const byKey = Object.create(null);
      alertItems.slice().reverse().forEach(function (item) {
        const key = String(item.event_id || '') + '|' + String(item.message || '');
        if (!byKey[key]) {
          byKey[key] = { key: key, item: item, count: 0, ids: [], allRead: true };
          groups.push(byKey[key]);
        }
        const group = byKey[key];
        group.count += 1;
        if (item.id) group.ids.push(String(item.id));
        if (!item.read) group.allRead = false;
      });
      return groups;
    })();
    setView(
      pageHead('系统健康', 'Apache 服务、磁盘容量、控制台版本与关键目录。',
        refreshButton() +
        ' <button type="button" class="btn btn-subtle btn-sm" data-act="verify-all">校验全部仓库</button>') +
      '<div class="metric-grid">' +
        metricCard('Apache 服务',
          running
            ? '<span class="status-inline"><span class="dot dot-ok"></span>运行中</span>'
            : '<span class="status-inline"><span class="dot dot-bad"></span>已停止</span>',
          'monitor', apache.name || 'VisualSVNServer') +
        metricCard('磁盘占用', esc(disk.percent === undefined ? '—' : disk.percent + '%'), 'disk',
          (disk.used_text || '—') + ' / ' + (disk.total_text || '—')) +
        metricCard('控制台版本', esc(info.version || '—'), 'info', 'Python ' + esc(info.python || '—')) +
        metricCard('运行时长', esc(fmtDuration(info.uptime_seconds)), 'clock', esc(info.host || '')) +
        metricCard('投产门槛', gateOk + ' / ' + gates.items.length + ' 通过',
          'shield', gates.ok ? '可投产'
            : ('存在待办项' + (gateUnconfigured
                ? '（含 ' + gateUnconfigured + ' 项未配置）' : ''))) +
      '</div>' +
      '<div class="system-grid">' +
        '<section class="panel">' + panelHead('磁盘容量', esc(disk.total_text || '') + ' 总量', '') +
          '<div class="panel-body">' + diskBarHTML(disk) +
            '<dl class="kv-list">' +
              '<div class="kv"><dt>总量</dt><dd>' + esc(disk.total_text || '—') + '</dd></div>' +
              '<div class="kv"><dt>已用</dt><dd>' + esc(disk.used_text || '—') + '</dd></div>' +
              '<div class="kv"><dt>可用</dt><dd>' + esc(disk.free_text || '—') + '</dd></div>' +
              '<div class="kv"><dt>占用比例</dt><dd>' + (disk.percent === undefined ? '—' : esc(disk.percent) + '%') + '</dd></div>' +
            '</dl></div></section>' +
        '<section class="panel">' + panelHead('服务状态', 'Apache / VisualSVN Server', '') +
          '<div class="panel-body"><div class="health-list">' +
            '<div class="health-item"><span class="dot ' + (running ? 'dot-ok' : 'dot-bad') + '"></span>' +
              '<div class="health-main"><span class="health-label">' + esc(apache.name || 'VisualSVNServer') + '</span>' +
                '<span class="health-sub">状态：' + esc(serviceStateLabel(apache.state)) + '</span></div>' +
              '<span class="badge ' + (running ? 'badge-ok' : 'badge-danger') + '">' + (running ? '运行中' : '已停止') + '</span></div>' +
            '<div class="health-item"><span class="dot dot-ok"></span>' +
              '<div class="health-main"><span class="health-label">管理控制台</span>' +
                '<span class="health-sub">' + esc(info.version || '—') + ' · Python ' + esc(info.python || '—') + ' · ' + esc(info.host || '') + (info.build && info.build.console_git_commit ? ' · commit ' + esc(info.build.console_git_commit) : '') + '</span></div></div>' +
            '<div class="health-item"><span class="dot dot-ok"></span>' +
              '<div class="health-main"><span class="health-label">仓库数据</span>' +
                '<span class="health-sub">' + esc(repos.count || 0) + ' 个仓库 · 占用 ' + esc(repos.size_text || '—') + '</span></div></div>' +
          '</div></div></section>' +
        '<section class="panel">' + panelHead('备份概况', esc(backups.count || 0) + ' 个备份', '') +
          '<div class="panel-body">' +
            (backups.latest
              ? '<div class="backup-latest"><div class="backup-main"><span class="backup-id mono">' + esc(backups.latest.id) + '</span>' +
                  '<span class="muted small">' + esc(backups.latest.repo) + ' · ' + esc(backups.latest.kind) + ' · ' +
                  esc(backups.latest.size_text || humanSize(backups.latest.size_bytes)) + ' · ' + esc(fmtDateTime(backups.latest.created_at)) + '</span></div>' +
                  '<span class="badge ' + (backups.latest.available ? 'badge-ok' : 'badge-danger') + '">' +
                  (backups.latest.available ? '可用' : '缺失') + '</span></div>'
              : '<p class="muted small">还没有创建任何备份。</p>') +
            '<p class="section-desc">在仓库详情 →「运维」标签页中创建或删除备份。</p>' +
          '</div></section>' +
        '<section class="panel">' + panelHead('关键目录', '点击右侧按钮复制路径', '') +
          '<div class="panel-body flush"><div class="path-list">' +
            pathRow('仓库根目录', paths.repos) +
            pathRow('数据目录', paths.data) +
            pathRow('备份目录', paths.backups) +
            pathRow('回收站目录', paths.recycle) +
          '</div></div></section>' +
      '</div>' +
      '<div style="display:flex;flex-direction:column;gap:18px;margin-top:18px">' +
        '<section class="panel">' + panelHead('登录安全', 'svn-access 401 与控制台失败登录聚合；弱口令/临时封禁状态', '<button type="button" class="btn btn-sm btn-subtle" data-act="security-scan">立即扫描</button>') +
          '<div class="panel-body">' +
            '<p class="small">24h 失败 <strong>' + esc(seco.failures_24h || 0) + '</strong> 次 · 弱口令 <strong>' + esc(seco.weak_count || 0) +
              '</strong> 个 · 临时封禁 <strong>' + esc(seco.blocked_count || 0) + '</strong> 个' +
              (seco.last_scan && seco.last_scan.at ? ' · 上次扫描 ' + esc(fmtDateTime(seco.last_scan.at)) : '') + '</p>' +
            ((seco.top_failures || []).length
              ? '<p class="small">失败来源：' + esc((seco.top_failures || []).slice(0, 5).map(function (row) {
                  return row.key + ' ×' + row.failures; }).join('；')) + '</p>'
              : '') +
            ((seco.weak_users || []).length
              ? '<p class="small">弱口令：' + esc((seco.weak_users || []).slice(0, 8).map(function (row) {
                  return row.username + '（' + (row.reason || '') + '）'; }).join('；')) + '</p>'
              : '') +
          '</div></section>' +
        (settingsLocked
          ? '<section class="panel" id="settings-locked">' +
              panelHead('系统设置已锁定', '设置可改模型、阈值与保留策略；进入前需要用当前账户的系统登录密码再验证一次', '') +
              '<div class="panel-body"><p class="small">这不是权限问题：即使超管账户也不能直接改，避免借用账户或未锁屏时被误改。</p>' +
              '<button type="button" class="btn btn-sm btn-primary" data-act="settings-unlock">验证登录密码并进入</button></div></section>'
          : (settingsPanelHTML(centerSettings) + qualitySettingsPanelHTML(qualitySettings))) +
        '<section class="panel">' + panelHead('告警通道', '可选企业微信/飞书/Slack webhook；所有告警统一经此发送（30 分钟去重）', '') +          '<div class="panel-body">' +
            '<p class="small">当前：' + (data.notify && data.notify.configured
              ? '<span class="badge badge-ok">已配置</span> ' + esc(data.notify.host || '')
              : '<span class="badge badge-muted">未配置</span>（仅写 Windows 事件日志 4100–4104）') + '</p>' +
            '<div class="btn-row"><input id="notify-webhook" class="input mono" style="min-width:320px" placeholder="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=..." >' +
              '<button type="button" class="btn btn-sm btn-primary" data-act="notify-config-save">保存</button>' +
              '<button type="button" class="btn btn-sm btn-subtle" data-act="notify-config-clear">清除</button>' +
              '<button type="button" class="btn btn-sm btn-subtle" data-act="notify-test">发送测试告警</button></div>' +
          '</div></section>' +
        '<section class="panel" id="system-alerts-panel">' + panelHead('最近告警',
          '审计哈希链校验 + 事件日志 4100–4107 已发送记录（30 分钟去重；相同事件已聚合）' +
            (alertUnread ? ' · 未读 ' + alertUnread + ' 条' : ''),
          alertItems.length
            ? '<button type="button" class="btn btn-sm btn-subtle" data-act="alerts-ack-all"' +
                (alertUnread ? '' : ' disabled') + '>全部标记已读</button>' +
              '<button type="button" class="btn btn-sm btn-subtle" data-act="alerts-clear-read">清除已读</button>' +
              '<button type="button" class="btn btn-sm btn-danger" data-act="alerts-clear-all">清除全部</button>'
            : '') +
          '<div class="panel-body"><p class="small">' +
          (data.audit_chain && data.audit_chain.ok
            ? '<span class="badge badge-ok">校验通过</span> 共 ' + esc(data.audit_chain.total || 0) +
              ' 条链式记录（起始 id ' + esc((data.audit_chain.legacy_before || 0) + 1) + '）'
            : (data.audit_chain
                ? '<span class="badge badge-danger">哈希链异常</span> 首个断点 id ' + esc(data.audit_chain.broken_at || '?')
                : '<span class="badge badge-muted">未校验</span>')) + '</p></div>' +
        '<div class="panel-body flush">' + (alertGroups.length
            ? '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">最近时间</th><th scope="col">级别</th><th scope="col">事件</th><th scope="col">消息</th><th scope="col">次数</th><th scope="col">已送达</th><th scope="col">状态</th></tr></thead><tbody>' +
              alertGroups.map(function (group) {
                const alert = group.item;
                const ackIds = esc(group.ids.join(','));
                return '<tr' + (group.allRead ? ' class="row-muted"' : '') + '>' +
                  '<td class="small">' + esc(fmtDateTime(alert.at)) + '</td>' +
                  '<td>' + (alert.level === 'danger' ? '<span class="badge badge-danger">danger</span>'
                    : '<span class="badge badge-warn">warn</span>') + '</td>' +
                  '<td class="mono small">' + esc(alert.event_id || '—') + '</td>' +
                  '<td class="small">' + esc(alert.message || '') + '</td>' +
                  '<td class="num">×' + esc(group.count) + '</td>' +
                  '<td>' + (alert.delivered ? '<span class="badge badge-ok">是</span>'
                    : '<span class="badge badge-muted">去重/失败</span>') + '</td>' +
                  '<td>' + (group.allRead
                    ? '<span class="badge badge-muted">已读</span>'
                    : '<span class="badge badge-warn">未读</span>' +
                      ' <button type="button" class="btn btn-xs btn-subtle" data-act="alert-ack" ' +
                      'data-ids="' + ackIds + '">标记已读</button>') + '</td></tr>';
              }).join('') + '</tbody></table></div>'
            : '<p class="muted" style="padding:14px">还没有告警记录（容量 danger 或测试告警后会出现在这里）。</p>') +
          '</div></section>' +
        '<section class="panel">' + panelHead('提交规范判定',
          '判定由独立 worker 离线执行（控制台不直接调模型）；这里显示最近一次运行与当前后端',
          '<a class="btn btn-sm btn-subtle" href="' + hashFor('quality') + '">打开提交规范</a>') +
          '<div class="panel-body"><div class="metric-grid">' +
          metricCard('当前判定后端',
            esc(((qualityStatus.backend_state || {}).effective) || qualityStatus.backend || 'rules'),
            'commit',
            ((qualityStatus.backend_state || {}).mismatch)
              ? ('任务参数 -Backend ' + esc((qualityStatus.backend_state || {}).task || '') +
                 ' 覆盖了配置文件 ' + esc((qualityStatus.backend_state || {}).configured || '') +
                 '，请在任务参数里去掉 -Backend')
              : (qualityStatus.llm_configured
                  ? ('模型：' + (qualityStatus.llm_model || '') +
                     ((qualityStatus.backend_state || {}).source === 'task'
                       ? '（任务参数指定）' : '（跟随配置文件）'))
                  : '模型未配置，仅规则判定')) +
          metricCard('待判定', String(qualityStatus.pending || 0), 'commit',
            '基线日之后尚未判定，跑 worker 后清零') +
          metricCard('最近判定时间',
            qualityStatus.last_judged_at ? esc(qualityStatus.last_judged_at) : '—', 'clock',
            'worker 回写时间') +
          metricCard('基线日', esc(qualityStatus.effective_from || '—'), 'audit',
            '只统计该日之后的提交') +
          '</div>' +
          (function () {
            const st = (qualityStatus.last_run || {}).stats || {};
            const failed = Number(st.failed) || 0;
            const limited = Number(st.rate_limited) || 0;
            if (!failed && !limited) { return ''; }
            return '<p class="small"><span class="badge badge-danger">上轮判定失败 ' + failed +
              ' 条</span> ' + (limited ? ('<span class="badge badge-warn">限流 ' + limited +
              ' 条</span> ') : '') +
              '检查模型密钥与出口网络，或等下一轮 worker 重试。</p>';
          })() +
          (((qualityStatus.last_run || {}).models || []).length
            ? '<div class="table-wrap" style="margin-top:10px"><table class="data compact"><thead><tr>' +
              '<th scope="col">判定模型</th><th class="num">调用</th><th class="num">成功</th><th class="num">失败</th>' +
              '<th scope="col">熔断状态</th></tr></thead><tbody>' +
              qualityStatus.last_run.models.map(function (item) {
                return '<tr><td class="mono">' + esc(item.model) + '</td>' +
                  '<td class="num">' + esc(item.calls) + '</td>' +
                  '<td class="num">' + esc((item.ok || 0) + (item.low || 0)) + '</td>' +
                  '<td class="num">' + esc(item.fail) + '</td>' +
                  '<td>' + (item.open
                    ? '<span class="badge badge-warn">冷却中 ' + esc(item.cooldown_left) + 's</span>'
                    : '<span class="badge badge-ok">健康</span>') + '</td></tr>';
              }).join('') + '</tbody></table></div>'
            : '') +
          '</div></section>' +
        ((function () {
          const hk = hookHealth || {};
          const sm = hk.summary || {};
          const bad = (hk.repos || []).filter(function (item) { return item.status !== 'ok'; });
          return '<section class="panel">' +
            panelHead('仓库钩子', 'pre-revprop-change 决定「作者本人能否改自己的日志」，pre-commit 决定提交卫生；缺装或旧版守卫会直接导致改日志被拒。') +
            '<div class="panel-body"><div class="metric-grid">' +
            metricCard('仓库总数', String(sm.total || 0), 'repo', '扫描仓库根：' + esc(hk.repos_root || '')) +
            metricCard('健康', String(sm.ok || 0), 'shield', '钩子齐全且守卫为当前版') +
            metricCard('待升级', String(sm.outdated || 0), 'shield', '钩子在但守卫是旧版（作者自改会被拒）') +
            metricCard('缺失', String(sm.missing || 0), 'shield', '缺 pre-commit / pre-revprop-change') +
            '</div>' +
            (bad.length
              ? '<div style="margin:8px 0 0"><button type="button" class="btn btn-sm btn-primary" data-act="hook-install-all">一键补齐/升级全部（' + bad.length + ' 个）</button></div>'
              : '') +
            (bad.length
              ? '<div class="table-wrap" style="margin-top:10px"><table class="data compact"><thead><tr>' +
                '<th scope="col">仓库</th><th scope="col">状态</th><th scope="col">缺项</th><th class="cell-actions">操作</th></tr></thead><tbody>' +
                bad.slice(0, 50).map(function (item) {
                  return '<tr><td class="mono">' + esc(item.repo) + '</td>' +
                    '<td>' + (item.status === 'missing'
                      ? '<span class="badge badge-danger">缺失</span>'
                      : '<span class="badge badge-warn">待升级</span>') + '</td>' +
                    '<td class="small">' + esc((item.missing || []).join('、') || '—') + '</td>' +
                    '<td class="cell-actions"><button type="button" class="btn btn-sm btn-subtle" data-act="hook-install" data-repo="' +
                    esc(item.repo) + '">补装/升级</button></td></tr>';
                }).join('') + '</tbody></table></div>' +
                (bad.length > 50 ? '<div class="muted small" style="margin-top:6px">仅显示前 50 个，共 ' + bad.length + ' 个待处理。</div>' : '')
              : '<div class="muted small" style="margin-top:8px">全部仓库钩子健康。</div>') +
            '</div></section>';
        })()) +
        ((function () {
          const ins = inspectStatus || {};
          const okText = ins.available ? (ins.ok ? '正常' : '有异常') : '尚无记录';
          const badge = ins.available
            ? (ins.ok ? '<span class="badge badge-ok">正常</span>' : '<span class="badge badge-danger">有异常</span>')
            : '<span class="badge badge-muted">尚无记录</span>';
          const fails = (ins.failures || []).map(function (item) {
            return '<li>' + esc(item.check || '') + '：' + esc(item.message || '') + '</li>';
          }).join('');
          return '<section class="panel">' + panelHead('最近一次只读巡检',
            '每日 08:00 由计划任务执行：版本/计划任务/审计/钩子覆盖/磁盘/保留策略/健康。这里只读展示最近一次结论。') +
            '<div class="panel-body"><div class="metric-grid">' +
            metricCard('巡检结论', badge, 'shield', okText) +
            metricCard('巡检时间', esc(ins.checked_at || '—'), 'clock', '由巡检文件时间戳与内容给出') +
            metricCard('失败项', String(ins.failure_count || 0), 'audit', '异常时按项列出，正常为 0') +
            metricCard('巡检版本', esc(ins.version || '—'), 'commit', '巡检时控制台版本') +
            '</div>' +
            (ins.available
              ? (fails
                ? '<ul class="small" style="margin:8px 0 0 18px">' + fails + '</ul>'
                : '<div class="muted small" style="margin-top:8px">本次巡检未发现异常；钩子 ' +
                  esc(ins.checks_summary && ins.checks_summary.hooks_guard_current) + '/(' +
                  esc(ins.checks_summary && ins.checks_summary.hooks_total) + ') 守卫当前版，审计 ' +
                  esc(ins.checks_summary && ins.checks_summary.audit_total) + ' 条。</div>')
              : '<div class="muted small" style="margin-top:8px">' + esc(ins.reason || '尚无巡检结果') + '</div>') +
            '</div></section>';
        })()) +
        '<section class="panel">' + panelHead('仓库健康',
          '长期无提交、索引错误、无备份、不被启用备份策略覆盖的仓库（点击跳转仓库列表）',
          '<a class="btn btn-sm btn-subtle" href="' + hashFor('repos') + '">全部仓库</a>') +
          '<div class="panel-body"><div class="metric-grid" style="margin-bottom:10px">' +
          metricCard('长期无提交', String(repoHealth.stale_count || 0), 'clock', '超过 90 天') +
          metricCard('索引错误', String(repoHealth.error_count || 0), 'alert', '需要重新索引') +
          metricCard('无备份', String(repoHealth.unbacked_count || 0), 'archive',
            '共 ' + (repoHealth.total || 0) + ' 个仓库') +
          metricCard('无备份策略', String(repoHealth.uncovered_count || 0), 'shield',
            (repoHealth.policies || 0) + ' 个启用策略覆盖 ' + (repoHealth.covered || 0) + ' 个') +
          metricCard('备份过期', String(repoHealth.stale_backup_count || 0), 'clock',
            '策略覆盖但 48 小时内没备份') +
          '</div>' +
          ((repoHealth.stale || []).length
            ? '<p class="small">最近无提交：' + repoHealth.stale.slice(0, 6).map(function (item) {
                return '<a href="' + hashFor('repos/' + encodeURIComponent(item.name)) + '">' +
                  esc(item.name) + '</a>（' + esc(item.days) + ' 天）';
              }).join('、') + '</p>' : '') +
          ((repoHealth.errors || []).length
            ? '<p class="small">索引错误：' + repoHealth.errors.slice(0, 6).map(function (item) {
                return esc(item.name) + '（' + esc(item.error) + '）';
              }).join('；') + '</p>' : '') +
          ((repoHealth.unbacked || []).length
            ? '<p class="small">无任何备份：' + repoHealth.unbacked.slice(0, 6).map(function (name) {
                return '<a href="' + hashFor('repos/' + encodeURIComponent(name)) + '">' +
                  esc(name) + '</a>';
              }).join('、') + (repoHealth.unbacked_count > 6 ? ' 等 ' + repoHealth.unbacked_count + ' 个' : '') + '</p>' : '') +
          ((repoHealth.uncovered || []).length
            ? '<p class="small">不在启用策略内：' + repoHealth.uncovered.slice(0, 6).map(function (name) {
                return '<a href="' + hashFor('repos/' + encodeURIComponent(name)) + '">' +
                  esc(name) + '</a>';
              }).join('、') + (repoHealth.uncovered_count > 6 ? ' 等 ' + repoHealth.uncovered_count + ' 个' : '') +
              '　<a href="' + hashFor('backups') + '">去配置策略</a></p>' : '') +
          ((repoHealth.stale_backup || []).length
            ? '<p class="small">策略覆盖但 48 小时内无备份：' + repoHealth.stale_backup.slice(0, 6).map(function (name) {
                return '<a href="' + hashFor('repos/' + encodeURIComponent(name)) + '">' +
                  esc(name) + '</a>';
              }).join('、') + (repoHealth.stale_backup_count > 6 ? ' 等 ' + repoHealth.stale_backup_count + ' 个' : '') +
              '　<a href="' + hashFor('backups') + '">查看策略运行情况</a></p>' : '') +
          '</div></section>' +
          (reminderSettings
          ? '<section class="panel">' + panelHead('到期提醒设置',
              '个人中心展示窗口与 T-7/T-1 站内提醒开关', '') +
              '<div class="panel-body"><p class="small">展示窗口：' +
              esc(reminderSettings.settings.window) + ' 天 · T-7：' +
              (reminderSettings.settings.t7 ? '开' : '关') + ' · T-1：' +
              (reminderSettings.settings.t1 ? '开' : '关') + '</p>' +
              '<button type="button" class="btn btn-sm btn-subtle" data-act="reminder-settings-edit">修改</button>' +
              '</div></section>' : '') +
          (webhooks
          ? '<section class="panel">' + panelHead('告警 Webhook',
              '把告警推送到外部 HTTP 端点（warning/danger/all），只发送摘要，不阻塞主流程', '') +
              '<div class="panel-body">' +
              ((webhooks.items || []).length
                ? '<div class="table-wrap"><table class="data compact"><thead><tr><th scope="col">名称</th>' +
                  '<th scope="col">事件</th><th scope="col">最近状态</th><th class="cell-actions">操作</th></tr></thead><tbody>' +
                  (webhooks.items || []).map(function (item) {
                    return '<tr><td>' + esc(item.name) + '<div class="muted small mono">' +
                      esc(item.url) + '</div></td><td>' + esc(item.event_type) + '</td>' +
                      '<td class="small">' + esc(item.last_status || (item.last_sent_at ? '已发送' : '未发送')) +
                      '</td><td class="cell-actions"><button type="button" class="btn btn-sm btn-danger" ' +
                      'data-act="webhook-delete" data-id="' + esc(item.id) + '">删除</button></td></tr>';
                  }).join('') + '</tbody></table></div>'
                : '<p class="muted small">尚未配置 Webhook。</p>') +
              '<div class="btn-row" style="margin-top:8px"><button type="button" class="btn btn-sm btn-primary" ' +
                'data-act="webhook-create">新建 Webhook</button></div>' +
              '</div></section>' : '') +
          (apiTokens
          ? '<section class="panel">' + panelHead('只读 API Token',
              '仅供脚本/报表只读调用（GET/HEAD），可随时撤销；创建时只显示一次', '') +
              '<div class="panel-body">' +
              '<p class="small">已有 ' + (apiTokens.items || []).length + ' 个 token' +
              ((apiTokens.items || []).filter(function (item) { return !item.revoked_at; }).length
                ? '（有效 ' + (apiTokens.items || []).filter(function (item) { return !item.revoked_at; }).length + ' 个）' : '') +
              '。</p>' +
              ((apiTokens.items || []).length
                ? '<div class="table-wrap"><table class="data compact"><thead><tr><th scope="col">名称</th>' +
                  '<th scope="col">前缀</th><th scope="col">创建</th><th scope="col">最近使用</th><th class="cell-actions">操作</th></tr></thead><tbody>' +
                  (apiTokens.items || []).slice(0, 8).map(function (item) {
                    return '<tr><td>' + esc(item.name) + '</td><td class="mono small">' +
                      esc(item.prefix) + '…</td><td class="small">' + esc(fmtDateTime(item.created_at)) +
                      '</td><td class="small">' + (item.last_used_at ? esc(fmtDateTime(item.last_used_at)) : '—') +
                      '</td><td class="cell-actions">' + (item.revoked_at
                        ? '<span class="badge badge-muted">已撤销</span>'
                        : '<button type="button" class="btn btn-sm btn-danger" data-act="api-token-revoke" data-id="' +
                          esc(item.id) + '">撤销</button>') + '</td></tr>';
                  }).join('') + '</tbody></table></div>' : '') +
              '<div class="btn-row" style="margin-top:8px"><button type="button" class="btn btn-sm btn-primary" ' +
                'data-act="api-token-create">新建只读 Token</button></div>' +
              '</div></section>' : '') +
          (auditSchedule
          ? '<section class="panel">' + panelHead('审计报表定时导出',
              '每天按设定小时导出最近 N 天审计记录到数据目录 reports/，并通知超管', '') +
              '<div class="panel-body">' +
              '<p class="small">定时导出：<strong>' + (auditSchedule.settings.enabled ? '已开启' : '已关闭') +
              '</strong> · 每天 ' + esc(auditSchedule.settings.hour) + ':00 · 最近 ' +
              esc(auditSchedule.settings.days) + ' 天' +
              (auditSchedule.latest_file ? ' · 最新文件 ' + esc(auditSchedule.latest_file) : '') + '</p>' +
              '<div class="btn-row"><button type="button" class="btn btn-sm btn-subtle" ' +
                'data-act="audit-schedule-edit">设置</button>' +
                '<button type="button" class="btn btn-sm btn-primary" ' +
                'data-act="audit-schedule-run">立即生成</button></div>' +
              '</div></section>' : '') +
          (permissionRisks
          ? '<section class="panel">' + panelHead('权限风险',
              '停用/离职账户残留权限、失效组成员（只读）', '') +
              '<div class="panel-body"><div class="metric-grid" style="margin-bottom:10px">' +
              metricCard('停用账户残留', String((permissionRisks.counts || {}).disabled_accounts || 0),
                'users', '仍有授权或组关系') +
              metricCard('残留规则', String((permissionRisks.counts || {}).rules || 0),
                'lock', '建议交接或回收') +
              metricCard('失效组成员', String((permissionRisks.counts || {}).orphans || 0),
                'alert', '成员既无账户也无存档') +
              '</div>' +
              ((permissionRisks.disabled_with_perms || []).length
                ? '<p class="small">' + (permissionRisks.disabled_with_perms || []).slice(0, 6)
                    .map(function (item) {
                      return '<a href="' + hashFor('users') + '">' + esc(item.user) + '</a>' +
                        '（' + item.rules + ' 条规则' +
                        (item.groups.length ? '、组 ' + esc(item.groups.join('、')) : '') + '）';
                    }).join('；') + '</p>' : '<p class="muted small">没有停用账户残留权限。</p>') +
              ((permissionRisks.orphan_members || []).length
                ? '<p class="small">失效组成员：' + (permissionRisks.orphan_members || []).slice(0, 6)
                    .map(function (item) { return esc('@' + item.group + '/' + item.member); }).join('、') + '</p>'
                : '') +
              '</div></section>' : '') +
          (quotaOverview
          ? '<section class="panel">' + panelHead('仓库配额总览',
              '按使用率列出已设置配额的仓库；≥80% 提醒、≥95% 告警', '') +
              '<div class="panel-body">' +
              ((quotaOverview.items || []).length
                ? '<p class="small">共 ' + (quotaOverview.items || []).length + ' 个仓库设置配额，' +
                  '提醒 ' + (quotaOverview.warn || 0) + ' 个、告警 ' + (quotaOverview.danger || 0) + ' 个。</p>' +
                  '<div class="table-wrap"><table class="data"><thead><tr>' +
                  '<th scope="col">仓库</th><th scope="col">已用</th><th scope="col">配额</th><th scope="col">使用率</th></tr></thead><tbody>' +
                  (quotaOverview.items || []).slice(0, 6).map(function (item) {
                    return '<tr><td class="mono small">' + esc(item.repo) + '</td>' +
                      '<td>' + esc(item.size_text || '—') + '</td>' +
                      '<td>' + esc(item.quota_text || '—') + '</td>' +
                      '<td><span class="badge ' + (item.level === 'danger' ? 'badge-danger'
                        : item.level === 'warn' ? 'badge-warn' : 'badge-ok') + '">' +
                      esc(item.percent === null || item.percent === undefined ? '—' : item.percent + '%') +
                      '</span></td></tr>';
                  }).join('') + '</tbody></table></div>'
                : '<p class="muted small">尚未设置仓库配额；可在仓库详情「设置配额」。</p>') +
              '</div></section>' : '') +
          (anomalies
          ? '<section class="panel">' + panelHead('异常检测',
              '失败认证突增与非工作时间权限变更（只读，阈值告警进系统健康）', '') +
              '<div class="panel-body"><div class="metric-grid" style="margin-bottom:10px">' +
              metricCard('15 分钟失败认证', String(anomalies.fail_15m || 0), 'shield',
                '阈值 ' + (anomalies.fail_threshold || 30) + ' 次' +
                ((anomalies.fail_excluded_options_15m || 0) > 0
                  ? '（另排除 OPTIONS 探测 ' + anomalies.fail_excluded_options_15m + ' 次）'
                  : '')) +
              metricCard('非工作时间变更', String((anomalies.after_hours || {}).count || 0),
                'clock', '近 24 小时') +
              '</div>' +
              ((anomalies.warnings || []).length
                ? (anomalies.warnings || []).map(function (item) {
                    return '<p class="small"><span class="badge ' +
                      (item.level === 'danger' ? 'badge-danger' : 'badge-warn') + '">' +
                      (item.level === 'danger' ? '告警' : '提醒') + '</span> ' +
                      esc(item.message) + '</p>';
                  }).join('')
                : '<p class="muted small">暂无异常。</p>') +
              '</div></section>' : '') +
          (usageReport
          ? '<section class="panel">' + panelHead('使用报表', '近 30 天提交、访问与失败认证聚合（只读）',
              '<a class="btn btn-sm btn-subtle" href="' + API_ROOT + '/reports/usage/export?days=30">导出 CSV</a>') +
              '<div class="panel-body"><div class="metric-grid" style="margin-bottom:10px">' +
              metricCard('提交次数', String(usageReport.commit_total || 0), 'commit', '近 30 天') +
              metricCard('SVN 访问', String(usageReport.access_total || 0), 'repo',
                (usageReport.access_users || 0) + ' 个账户') +
              metricCard('失败认证', String(usageReport.fail_total || 0), 'shield', 'HTTP 4xx/5xx') +
              '</div>' +
              '<div class="report-columns">' +
                '<div><h3 class="panel-sub">活跃仓库</h3>' + ((usageReport.top_repos || []).length
                  ? '<p class="small">' + usageReport.top_repos.slice(0, 6).map(function (item) {
                      return esc(item.repo) + '（' + esc(item.commits) + '）';
                    }).join('、') + '</p>' : '<p class="muted small">暂无提交</p>') + '</div>' +
                '<div><h3 class="panel-sub">活跃作者</h3>' + ((usageReport.top_authors || []).length
                  ? '<p class="small">' + usageReport.top_authors.slice(0, 6).map(function (item) {
                      return esc(item.author) + '（' + esc(item.commits) + '）';
                    }).join('、') + '</p>' : '<p class="muted small">暂无提交</p>') + '</div>' +
              '</div></div></section>' : '') +
          '<section class="panel">' + panelHead('计划任务', '控制台 / 备份 / 看门狗（无需提权即可查看）', '') +
          '<div class="panel-body flush"><div class="table-wrap"><table class="data">' +
            '<thead><tr><th scope="col">任务</th><th scope="col">状态</th><th scope="col">上次结果</th><th scope="col">上次运行</th><th scope="col">下次运行</th></tr></thead>' +
            '<tbody>' + (taskRows || '<tr><td colspan="5" class="muted">未注册计划任务</td></tr>') + '</tbody></table></div></div></section>' +
        '<section class="panel">' + panelHead('容量与配额', '目录占用与相关磁盘剩余', '') +
          '<div class="panel-body flush"><div class="table-wrap"><table class="data">' +
            '<thead><tr><th scope="col">项目</th><th scope="col">路径</th><th scope="col">占用</th></tr></thead><tbody>' + metricRows + '</tbody></table></div>' +
            (diskRows ? '<div class="table-wrap" style="margin-top:10px"><table class="data"><thead><tr><th scope="col">磁盘</th><th scope="col">盘符</th><th scope="col">占用</th><th scope="col">可用</th></tr></thead><tbody>' + diskRows + '</tbody></table></div>' : '') +
          '</div></section>' +
        '<section class="panel">' + panelHead('投产门槛', gates.ok ? '全部通过' : '存在待办项，暂不建议切换', '') +
          '<div class="panel-body"><div class="health-list">' + (gateRows || '<p class="muted small">尚未计算。</p>') + '</div></div></section>' +
      '</div>'
    );
    if (parseRoute().query.get('focus') === 'alerts') {
      window.setTimeout(function () {
        const panel = document.getElementById('system-alerts-panel');
        if (!panel) return;
        panel.classList.add('is-highlight');
        try { panel.scrollIntoView({ block: 'start' }); } catch (err) { /* ignore */ }
      }, 60);
    }
  }

  /* ======================================================================
   * 区块 20：全局搜索结果页
   * ==================================================================== */
  function searchResultRow(item, query) {
    const repo = String(item.repo || '');
    const path = String(item.path === null || item.path === undefined ? '/' : item.path);
    const isRepo = item.kind === 'repo';
    const openAct = isRepo ? 'search-open-repo' : 'search-open-file';
    return '<div class="search-row">' +
      '<span class="kind-chip' + (isRepo ? '' : ' path') + '">' + (isRepo ? '仓库' : '路径') + '</span>' +
      '<span class="search-main"><span class="search-repo">' + highlight(repo, query) + '</span>' +
        '<span class="search-path">' + highlight(isRepo ? '/（仓库根）' : path, query) + '</span></span>' +
      '<span class="search-hint">' +
        '<button type="button" class="btn btn-sm btn-subtle" data-act="' + openAct + '" data-repo="' + esc(repo) +
          '" data-path="' + esc(path) + '">' + (isRepo ? '打开仓库' : '打开所在目录') + '</button>' +
        (isRepo ? '' : '<button type="button" class="btn btn-sm btn-ghost" data-act="search-copy-path" ' +
          'data-repo="' + esc(repo) + '" data-path="' + esc(path) + '">' + ico('copy') + ' 复制路径</button>') +
      '</span>' +
    '</div>';
  }

  async function viewSearch(route, token) {
    const query = String(route.query.get('q') || '').trim();
    const searchTab = String(route.query.get('tab') || 'path');
    if (searchTab === 'files') {
      return viewFileSearch(route, token, query);
    }
    if (searchTab === 'repos') {
      return viewRepoSearch(route, token, query);
    }
    const globalInput = document.getElementById('global-search');
    if (globalInput && query) globalInput.value = query;
    const head = pageHead(
      '全局搜索',
      query ? '关键字「' + esc(query) + '」的搜索结果，按匹配度排序。' : '搜索仓库名称或仓库内的路径。',
      refreshButton()
    );
    const form = '<form id="page-search-form" class="search-form-inline" role="search" autocomplete="off">' +
      '<div class="search-inline-field">' + ico('search') +
        '<input id="page-search-input" class="input" type="search" placeholder="输入仓库名或路径关键字，按 Enter 搜索" ' +
          'value="' + esc(query) + '" aria-label="搜索关键字" autocomplete="off"></div>' +
      '<button type="submit" class="btn btn-primary">' + ico('search') + ' 搜索</button></form>';
    if (!query) {
      setView(head + fileSearchTabsHTML(query, 'path') + form + '<section class="panel"><div class="panel-body flush">' +
        emptyState({ icon: 'search', title: '输入关键字开始搜索', desc: '例如仓库名「demo」，或仓库内路径「trunk/src」。' }) +
        '</div></section>');
      return;
    }
    setView(head + form + loadingView('正在搜索「' + query + '」…', { cards: false }));
    const deep = route.query.get('deep') === '1';
    const data = await api('/search?q=' + encodeURIComponent(query) + (deep ? '&deep=1' : ''));
    if (token !== routeToken) return;
    const items = Array.isArray(data.items) ? data.items : [];
    const repos = items.filter((item) => item.kind === 'repo');
    const paths = items.filter((item) => item.kind !== 'repo');
    let body;
    if (!items.length) {
      body = emptyState({
        icon: 'search',
        title: '没有找到匹配项',
        desc: deep
          ? '已在全部仓库的路径里搜索，仍没有结果；可以换更短的关键字（例如项目号 26218、文件名的一部分）。'
          : '默认只搜索最近 180 天提交过的路径和仓库名，较早提交的文件可能搜不到。可以点下面的按钮搜索全部仓库的当前文件（' + DEEP_SEARCH_BUDGET_LABEL + '）。',
        action: deep ? '' : '<button type="button" class="btn btn-subtle" data-act="search-page-deep" data-q="' +
          esc(query) + '">在全部仓库中搜索路径（' + DEEP_SEARCH_BUDGET_LABEL + '）</button>',
      });
    } else {
      body = '<div class="search-results">' +
        (repos.length ? '<div class="search-group"><div class="search-group-head">' + ico('repo') + ' 仓库' +
          '<span class="search-panel-count">' + repos.length + '</span></div>' +
          repos.map((item) => searchResultRow(item, query)).join('') + '</div>' : '') +
        (paths.length ? '<div class="search-group"><div class="search-group-head">' + ico('folder') + ' 路径' +
          '<span class="search-panel-count">' + paths.length + '</span></div>' +
          paths.map((item) => searchResultRow(item, query)).join('') + '</div>' : '') +
      '</div>';
    }
    setView(head + fileSearchTabsHTML(query, 'path') + form + '<section class="panel">' +
      panelHead('搜索结果', items.length + ' 项' + (deep ? ' · 已搜索全部仓库路径' : '') +
        ' · 仓库可直接打开，路径可打开所在目录或复制 SVN 地址', '') +
      '<div class="panel-body flush">' + deepSearchPartialHTML(data) + body + '</div></section>');
  }

  /* ======================================================================
   * rc22：全库文件名搜索（索引来自 svnlook，跨自己有权访问的仓库）
   * ==================================================================== */
  function fileSearchTabsHTML(query, active) {
    function tabButton(tab, label) {
      return '<button type="button" class="btn btn-sm ' +
        (active === tab ? 'btn-primary' : 'btn-subtle') + '" role="tab" aria-selected="' +
        (active === tab ? 'true' : 'false') + '" data-act="search-tab" data-tab="' + tab +
        '" data-q="' + esc(query || '') + '">' + label + '</button>';
    }
    return '<div class="btn-row" role="tablist" style="margin-bottom:10px">' +
      tabButton('repos', '仓库') + tabButton('path', '路径') + tabButton('files', '文件') + '</div>';
  }

  function fileSearchStatusHTML(index) {
    if (!index) return '';
    const progress = index.progress || {};
    const indexed = Number(index.indexed_repos || 0);
    const total = Number(index.total_repos || 0);
    let text = '索引：已索引 ' + indexed + ' / ' + total + ' 个仓库，共 ' +
      Number(index.rows || 0).toLocaleString() + ' 个文件';
    if (index.last_indexed_at) text += '；最近索引 ' + esc(fmtDateTime(index.last_indexed_at));
    if (index.running) {
      text += '；正在构建（' + Number(progress.done || 0) + ' / ' +
        Number(progress.total || total) + '）';
    }
    return '<p class="muted small" id="file-search-index-status">' + text + '</p>';
  }

  function fileSearchRowsHTML(items, query) {
    if (!items.length) {
      return emptyState({
        icon: 'search',
        title: '没有找到匹配的文件',
        desc: '只搜索自己有权访问的仓库，且按文件名/路径子串匹配；可以换更短的关键字或加扩展名筛选。',
      });
    }
    return '<div class="table-wrap"><table class="data"><thead><tr>' +
      '<th scope="col">文件名</th><th scope="col">仓库</th><th scope="col">路径</th><th class="num">大小</th><th class="num">最后修改 r</th></tr></thead><tbody>' +
      items.map(function (row) {
        return '<tr class="clickable" data-act="file-search-open" data-repo="' + esc(row.repo) +
          '" data-path="' + esc(row.path) + '"><td><strong>' + esc(row.name) + '</strong></td>' +
          '<td class="mono small"><span class="ellipsis-cell" title="' + esc(row.repo) + '">' +
          esc(decodeUrlText(row.repo)) + '</span></td>' +
          '<td class="mono small"><span class="ellipsis-cell" title="' + esc(row.path) + '">' +
          esc(decodeUrlText(row.path)) + '</span></td>' +
          '<td class="num small">' + (row.kind === 'dir' ? '目录' : humanSize(row.size || 0)) + '</td>' +
          '<td class="num small mono">r' + esc(row.revision || 0) + '</td></tr>';
      }).join('') + '</tbody></table></div>';
  }

  async function viewFileSearch(route, token, query) {
    const ext = String(route.query.get('ext') || '').trim();
    const repo = String(route.query.get('repo') || '').trim();
    const page = clampInt(route.query.get('page'), 1, 9999, 1);
    const head = pageHead('全局搜索',
      query ? '文件名/路径关键字「' + esc(query) + '」的文件搜索结果（只含自己有权访问的仓库）。'
            : '跨全部有权访问的仓库搜索文件名或路径。',
      refreshButton());
    const form = '<form id="file-search-form" class="search-form-inline" role="search" autocomplete="off">' +
      '<div class="search-inline-field">' + ico('search') +
        '<input id="file-search-input" class="input" type="search" placeholder="文件名或路径片段，例如 .hex / GDJ206 / 立项" ' +
          'value="' + esc(query) + '" aria-label="文件名搜索关键字"></div>' +
      '<input id="file-search-ext" class="input" style="max-width:130px" placeholder="扩展名 .hex" value="' + esc(ext) + '" aria-label="扩展名筛选">' +
      '<input id="file-search-repo" class="input" style="max-width:190px" placeholder="仓库筛选 26218*" value="' + esc(repo) + '" aria-label="仓库筛选">' +
      '<button type="submit" class="btn btn-primary">搜索文件</button></form>';
    const tabs = fileSearchTabsHTML(query, 'files');
    if (!query) {
      setView(head + tabs + form +
        '<section class="panel"><div class="panel-body flush">' +
        emptyState({ icon: 'search', title: '输入文件名或路径片段开始搜索',
                     desc: '支持扩展名筛选（ext:.hex）和仓库筛选（26218*）；只搜索自己有权访问的文件。' }) +
        '</div></section>');
      return;
    }
    setView(head + tabs + form + loadingView('正在搜索文件「' + query + '」…', { cards: false }));
    let data;
    try {
      data = await api('/file-search?q=' + encodeURIComponent(query) +
        '&ext=' + encodeURIComponent(ext) + '&repo=' + encodeURIComponent(repo) +
        '&page=' + page + '&size=50');
    } catch (err) {
      if (token !== routeToken) return;
      setView(head + tabs + form + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const items = data.items || [];
    const index = data.index || {};
    const progress = index.progress || {};
    let body;
    if (!items.length) {
      body = Number(index.indexed_repos || 0) === 0
        ? emptyState({ icon: 'search', title: '文件索引构建中',
                       desc: '已索引 ' + Number(index.indexed_repos || 0) + ' / ' +
                             esc(index.total_repos || 0) + ' 个仓库（进度 ' +
                             Number(progress.done || 0) + ' / ' + Number(progress.total || 0) +
                             '），稍后刷新；管理员也可在“文件索引”手动重建。' })
        : fileSearchRowsHTML([], query);
      if (data.filtered_by_permission) {
        body += '<p class="muted small">有结果因权限被过滤（原始命中 ' +
          Number(data.raw_matches || 0) + ' 条）。</p>';
      }
    } else {
      body = fileSearchRowsHTML(items, query) +
        paginationHTML({ page: data.page || page, pages: data.pages || 1,
                         total: data.total || 0, act: 'file-search-page' });
    }
    setView(head + tabs + form + fileSearchStatusHTML(index) +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main">' +
      '<h2 class="panel-title">文件结果</h2><span class="panel-sub">命中 ' +
      Number(data.total || 0) + ' 条' +
      (data.filtered_by_permission ? '（已按权限过滤，原始命中 ' +
        Number(data.raw_matches || 0) + ' 条）' : '') +
      (data.capped ? '；结果过多仅展示前 2000 条' : '') + ' · 点击打开文件预览</span></div>' +
      (can('manage_users')
        ? '<button type="button" class="btn btn-subtle btn-sm" data-act="file-index-rebuild">重建索引</button>'
        : '') +
      '</div><div class="panel-body flush">' + body + '</div></section>');
  }

  /* ======================================================================
   * rc24：仓库搜索 tab（名称/描述/拼音/标签 + 分面筛选）
   * ==================================================================== */
  function repoSearchTagParams(route) {
    return String(route.query.get('tags') || '').split(',').map(function (item) {
      return item.trim();
    }).filter(Boolean);
  }

  function repoSearchFacetsHTML(facets, labels, selected, query) {
    function build(category) {
      const values = facets[category] || {};
      const keys = Object.keys(values).sort(function (a, b) { return values[b] - values[a]; });
      if (!keys.length) return '';
      return '<div class="repo-facet-group"><span class="repo-facet-label">' +
        esc(labels[category] || category) + '</span><div class="chip-row">' +
        keys.slice(0, 12).map(function (tag) {
          const active = selected.indexOf(category + ':' + tag) >= 0;
          return '<button type="button" class="repo-facet-chip' + (active ? ' is-active' : '') +
            '" data-act="repo-search-tag" data-category="' + esc(category) + '" data-tag="' +
            esc(tag) + '" data-q="' + esc(query || '') + '" aria-pressed="' + (active ? 'true' : 'false') +
            '">' + esc(tag) + ' <em>' + esc(values[tag]) + '</em></button>';
        }).join('') + '</div></div>';
    }
    return '<div class="repo-facets">' + Object.keys(labels).map(build).join('') + '</div>';
  }

  async function viewRepoSearch(route, token, query) {
    const selected = repoSearchTagParams(route);
    const page = clampInt(route.query.get('page'), 1, 9999, 1);
    const head = pageHead('全局搜索',
      query ? '仓库关键字「' + esc(query) + '」：匹配仓名、描述、拼音首字母与标签。'
            : '按名称/描述/拼音/标签搜索仓库，并按标签分面筛选。',
      refreshButton());
    const tabs = fileSearchTabsHTML(query, 'repos');
    const form = '<form id="repo-search-form" class="search-form-inline" role="search" autocomplete="off">' +
      '<div class="search-inline-field">' + ico('search') +
        '<input id="repo-search-input" class="input" type="search" placeholder="仓库名 / 产品描述 / 拼音首字母 / 标签，例如 示例客户 / ls / 26218" ' +
          'value="' + esc(query) + '" aria-label="仓库搜索关键字"></div>' +
      '<button type="submit" class="btn btn-primary">搜索仓库</button></form>';
    setView(head + tabs + form + loadingView('正在搜索仓库…', { cards: false }));
    let data;
    try {
      const tagsParam = selected.join(',');
      data = await api('/repo-search?q=' + encodeURIComponent(query) +
        '&tags=' + encodeURIComponent(tagsParam) + '&page=' + page + '&size=50');
    } catch (err) {
      if (token !== routeToken) return;
      setView(head + tabs + form + inlineError(err));
      return;
    }
    if (token !== routeToken) return;
    const items = data.items || [];
    const labels = data.category_labels || {};
    const facets = data.facets || {};
    let body;
    if (!items.length) {
      body = emptyState({ icon: 'search', title: '没有匹配的仓库',
                          desc: '换个更短的关键字，或取消部分标签筛选。' });
    } else {
      body = '<div class="table-wrap"><table class="data"><thead><tr><th scope="col">仓库</th>' +
        '<th scope="col">标签</th><th scope="col">阶段</th><th scope="col">活跃度</th><th class="num">版本</th></tr></thead><tbody>' +
        items.map(function (item) {
          return '<tr class="clickable" data-act="repo-open" data-name="' + esc(item.name) + '">' +
            '<td><strong>' + esc(item.name) + '</strong>' +
            (item.description ? '<div class="muted small">' + esc(item.description) + '</div>' : '') +
            (item.pending ? ' <span class="badge badge-warn" title="部分标签是系统推断，尚未人工确认">待确认</span>' : '') +
            '</td><td>' + repoTagChipsHTML(item.tags) + '</td>' +
            '<td>' + esc(item.stage || '—') +
            (item.stage === '空壳' ? ' <span class="badge badge-muted">空壳</span>' : '') + '</td>' +
            '<td>' + esc(item.activity || '—') + '</td>' +
            '<td class="num mono">' + esc(item.revision || '') + '</td></tr>';
        }).join('') + '</tbody></table></div>';
    }
    const selectedChips = selected.length
      ? '<div class="chip-row" style="margin:8px 0">已选：' + selected.map(function (item) {
          return '<span class="badge badge-brand">' + esc(item) + '</span>';
        }).join(' ') + '</div>'
      : '';
    setView(head + tabs + form +
      '<section class="panel"><div class="panel-body">' + repoSearchFacetsHTML(facets, labels, selected, query) +
      selectedChips + '</div></section>' +
      '<section class="panel"><div class="panel-head"><div class="panel-head-main">' +
      '<h2 class="panel-title">仓库结果</h2><span class="panel-sub">命中 ' + Number(data.total || 0) +
      ' 个仓库' + (data.pending_count ? '；其中待确认标签 ' + data.pending_count + ' 条' : '') +
      '；分面为多选（AND）</span></div></div>' +
      '<div class="panel-body flush">' + body + '</div></section>' +
      (items.length ? paginationHTML({ page: data.page || page, pages: data.pages || 1,
        total: data.total || 0, act: 'repo-search-page' }) : ''));
  }

  /* ======================================================================
   * 区块 21：仓库表单（新建 / 复制 / 重命名 / 删除）
   * ==================================================================== */
  function grantRowHTML(account, access) {
    const value = String(account || '');
    const level = access === 'r' ? 'r' : 'rw';
    return '<div class="grant-row">' +
      '<input class="input grant-account" list="accounts-groups-dl" placeholder="账户或 @组，例如 alice / @group1-hard" autocomplete="off" spellcheck="false" ' +
        'value="' + esc(value) + '" aria-label="授权账户或组">' +
      '<select class="input grant-access" aria-label="访问权限">' +
        '<option value="r"' + (level === 'r' ? ' selected' : '') + '>只读 r</option>' +
        '<option value="rw"' + (level === 'rw' ? ' selected' : '') + '>读写 rw</option>' +
      '</select>' +
      '<button type="button" class="icon-btn" data-act="grant-del" aria-label="移除该授权">' + ico('x') + '</button>' +
    '</div>';
  }

  function addGrantRow() {
    const container = document.getElementById('grant-rows');
    if (!container) return;
    container.insertAdjacentHTML('beforeend', grantRowHTML('', 'rw'));
    const inputs = container.querySelectorAll('.grant-account');
    const last = inputs[inputs.length - 1];
    if (last) last.focus();
  }

  function lowercaseInput(input) {
    input.addEventListener('input', () => {
      const position = input.selectionStart;
      const lower = input.value.toLowerCase();
      if (lower !== input.value) {
        input.value = lower;
        try { input.setSelectionRange(position, position); } catch (err) { /* ignore */ }
      }
    });
  }

  function templateOptionHTML(template) {
    const name = String(template.name || '');
    const label = String(template.label || name);
    const kindLabel = template.kind === 'folder' ? '文件模板' : '整库模板';
    const groupList = Array.isArray(template.groups) ? template.groups : [];
    return '<option value="' + esc(name) + '" data-kind="' + esc(kindLabel) + '" ' +
      'data-desc="' + esc(template.description || '') + '" data-authz="' + (template.has_authz ? '1' : '0') + '" ' +
      'data-groups="' + esc(groupList.map(function (g) { return '@' + g; }).join(' ')) + '">' +
      esc(label) + '（' + kindLabel + '）' +
      (groupList.length ? ' · ' + groupList.map(function (g) { return '@' + g; }).join(' ') : '') + '</option>';
  }

  function templateHintHTML(option) {
    if (!option || option.value === 'empty') return '';
    const kind = option.dataset.kind || '';
    const desc = option.dataset.desc || '';
    const hasAuthz = option.dataset.authz === '1';
    const groups = option.dataset.groups || '';
    return '<div class="template-meta">' + (kind ? '<span class="badge badge-info">' + esc(kind) + '</span>' : '') +
        (desc ? '<span class="template-desc">' + esc(desc) + '</span>' : '<span class="template-desc muted">未提供模板说明</span>') + '</div>' +
      '<p class="template-note ' + (hasAuthz ? 'is-authz' : 'is-default') + '">' +
        ico(hasAuthz ? 'lock' : 'info') + ' ' +
        (hasAuthz ? '该模板会连同权限配置一起复制。' : '该模板无权限配置，将使用默认规则。') +
        (groups ? ' 继承组：<code class="mono">' + esc(groups) + '</code>' : '') +
      '</p>';
  }

  async function openCreateRepoModal() {
    if (!can('create')) {
      toast('你没有新建仓库的权限', 'error');
      return;
    }
    const [templatesResult] = await Promise.all([
      settle(ensureTemplates(true)),
      settle(ensureUsers()),
    ]);
    const templates = templatesResult.ok ? templatesResult.data || [] : [];
    const templateOptions = ['<option value="empty">空仓库（不包含任何内容）</option>']
      .concat(templates.map(templateOptionHTML))
      .join('');
    openFormModal({
      title: '新建仓库',
      subtitle: '创建 Subversion 仓库，可选择模板、填写描述并设置初始授权',
      wide: true,
      submitText: '新建仓库',
      body:
        (templatesResult.ok ? '' : '<div class="callout callout-warn">' + ico('alert') +
          '<div><strong>模板列表加载失败</strong><p>' + esc(failMessage(templatesResult.error)) + '。仍可直接创建空仓库。</p></div></div>') +
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="repo-name">仓库名称 <span class="req">*</span></label>' +
            '<input id="repo-name" class="input mono" placeholder="例如：proj-alpha" maxlength="64" autocomplete="off" spellcheck="false" required>' +
            '<p class="field-hint">以字母、数字或中文开头，可含字母、数字、中文、点（.）、下划线（_）、短横线（-），最多 64 字符。</p></div>' +
          '<div class="field"><label class="field-label" for="repo-template">仓库模板</label>' +
            '<select id="repo-template" class="input">' + templateOptions + '</select>' +
            '<p class="field-hint">' + (templates.length ? '从已有仓库或文件夹模板复制初始内容与权限配置。' : '当前服务器没有可用模板，将创建空仓库。') + '</p></div>' +
          ((state.me && state.me.role === 'admin')
            ? '<div class="field"><label class="field-label" for="repo-group">所属组 <span class="req">*</span></label>' +
                '<select id="repo-group" class="input">' +
                  (state.me.groups || []).map(function (group) {
                    return '<option value="' + esc(group) + '">@' + esc(group) + '</option>';
                  }).join('') +
                '</select><p class="field-hint">只能在自己负责的组下新建仓库；组内权限仍需在仓库详情里配置。</p></div>'
            : '') +
          '<div class="field field-full"><label class="field-label" for="repo-description">仓库描述</label>' +
            '<input id="repo-description" class="input" maxlength="200" placeholder="可选：一句话说明仓库用途" autocomplete="off"></div>' +
        '</div>' +
        '<div id="template-hint" class="template-hint" hidden></div>' +
        '<div class="field">' +
          '<span class="field-label">初始授权 <span class="field-hint-inline">（可选，全部留空则由当前账户获得读写权限）</span></span>' +
          '<div class="grant-rows" id="grant-rows">' + grantRowHTML(state.me.user, 'rw') + '</div>' +
          '<div><button type="button" class="btn btn-subtle btn-sm" data-act="grant-add">' + ico('plus') + ' 添加授权账户 / 组</button></div>' +
        '</div>',
      onMount({ form }) {
        ensureGrantAccountOptions();
        const nameInput = form.querySelector('#repo-name');
        lowercaseInput(nameInput);
        const select = form.querySelector('#repo-template');
        const hint = form.querySelector('#template-hint');
        const updateHint = () => {
          const option = select.options[select.selectedIndex];
          const html = templateHintHTML(option);
          hint.innerHTML = html;
          hint.hidden = !html;
        };
        select.addEventListener('change', updateHint);
        updateHint();
        window.setTimeout(() => { try { nameInput.focus(); } catch (err) { /* ignore */ } }, 40);
      },
      async onSubmit({ form }) {
        const name = String(form.querySelector('#repo-name').value || '').trim();
        if (!REPO_NAME_RE.test(name)) {
          throw new Error('仓库名称不合法：需以字母、数字或中文开头，仅含字母、数字、中文、点、下划线、短横线，长度 1–64 个字符。');
        }
        const template = form.querySelector('#repo-template').value || 'empty';
        const description = String((form.querySelector('#repo-description') || {}).value || '').trim();
        const grants = Array.from(form.querySelectorAll('.grant-row')).map((row) => ({
          account: String(row.querySelector('.grant-account').value || '').trim(),
          access: row.querySelector('.grant-access').value === 'r' ? 'r' : 'rw',
        })).filter((grant) => grant.account);
        const groupSelect = form.querySelector('#repo-group');
        const body = { name: name, template: template, grants: grants, group: groupSelect ? groupSelect.value : '' };
        let result;
        try {
          result = await api('/repos', { method: 'POST', body: body });
        } catch (err) {
          const message = failMessage(err);
          if (message.indexOf('不存在的组') === -1) throw err;
          const proceed = window.confirm(message + '\n\n仍要创建吗？在创建这些组之前，新仓库对所有人都不可访问。');
          if (!proceed) throw new Error('已取消：请先在 VisualSVN 中创建缺少的组。');
          result = await api('/repos', { method: 'POST', body: Object.assign({}, body, { allow_missing_groups: true }) });
          toast('已忽略缺失的组新建仓库，请尽快在 VisualSVN 中补齐组', 'error', 8000);
        }
        const created = (result.repo && result.repo.name) || name;
        if (description) {
          try {
            await api('/repos/' + enc(created) + '/meta', { method: 'PUT', body: { description: description } });
          } catch (err) {
            toast('仓库已创建，但描述保存失败：' + failMessage(err), 'error', 6000);
          }
        }
        invalidateRepoCache();
        closeModal(true);
        toast('仓库「' + created + '」已创建', 'success');
        go('#/repos/' + encodeURIComponent(created));
      },
    });
  }

  function openCopyRepoModal(name) {
    if (!can('create')) {
      toast('你没有复制仓库的权限', 'error');
      return;
    }
    const suggested = (String(name) + '-copy').slice(0, 64);
    openFormModal({
      title: '复制仓库',
      subtitle: '源仓库：' + name,
      submitText: '开始复制',
      body:
        '<div class="callout callout-info">' + ico('info') +
          '<div><strong>将新建仓库的完整副本（含权限与钩子）</strong><p>复制使用 svnadmin hotcopy，仓库较大时可能耗时较久，请耐心等待。</p></div></div>' +
        '<div class="field"><label class="field-label" for="copy-name">新仓库名称 <span class="req">*</span></label>' +
          '<input id="copy-name" class="input mono" value="' + esc(suggested) + '" maxlength="64" autocomplete="off" spellcheck="false">' +
          '<p class="field-hint">名称需唯一，创建时自动转为小写。</p></div>',
      onMount({ form }) {
        const input = form.querySelector('#copy-name');
        lowercaseInput(input);
        window.setTimeout(() => { input.focus(); input.select(); }, 40);
      },
      async onSubmit({ form }) {
        const newName = String(form.querySelector('#copy-name').value || '').trim().toLowerCase();
        if (!REPO_NAME_RE.test(newName)) throw new Error('新仓库名称不合法：仅含小写字母、数字、点、下划线、短横线，长度 1–64。');
        await api('/repos/' + enc(name) + '/copy', { method: 'POST', body: { new_name: newName } });
        invalidateRepoCache();
        closeModal(true);
        toast('仓库已复制为「' + newName + '」', 'success');
        go('#/repos/' + encodeURIComponent(newName));
      },
    });
  }

  function openRenameRepoModal(name) {
    if (!can('create')) {
      toast('你没有重命名仓库的权限', 'error');
      return;
    }
    openFormModal({
      title: '重命名仓库',
      subtitle: '当前名称：' + name,
      submitText: '保存新名称',
      body:
        '<div class="callout callout-warn">' + ico('alert') +
          '<div><strong>客户端需要切换检出地址</strong><p>重命名会同步更新 VisualSVN 配置，已有的工作副本需要执行 <code>svn relocate</code> 或重新检出。</p></div></div>' +
        '<div class="field"><label class="field-label" for="rename-name">新仓库名称 <span class="req">*</span></label>' +
          '<input id="rename-name" class="input mono" value="' + esc(name) + '" maxlength="64" autocomplete="off" spellcheck="false"></div>',
      onMount({ form }) {
        const input = form.querySelector('#rename-name');
        lowercaseInput(input);
        window.setTimeout(() => { input.focus(); input.select(); }, 40);
      },
      async onSubmit({ form }) {
        const newName = String(form.querySelector('#rename-name').value || '').trim().toLowerCase();
        if (!REPO_NAME_RE.test(newName)) throw new Error('新仓库名称不合法：仅含小写字母、数字、点、下划线、短横线，长度 1–64。');
        if (newName === name) throw new Error('新名称与当前名称相同。');
        await api('/repos/' + enc(name) + '/rename', { method: 'POST', body: { new_name: newName } });
        invalidateRepoCache();
        closeModal(true);
        toast('仓库已重命名为「' + newName + '」', 'success');
        go('#/repos/' + encodeURIComponent(newName));
      },
    });
  }

  async function openDeleteRepoModal(name) {
    if (!can('delete')) {
      toast('只有超级管理员可以删除仓库', 'error');
      return;
    }
    let repo = null;
    try {
      const data = await api('/repos/' + enc(name));
      repo = data.repo || {};
    } catch (err) {
      toast(failMessage(err), 'error');
      return;
    }
    openModal({
      title: '删除仓库',
      subtitle: '仓库：' + name,
      danger: true,
      body:
        '<div class="callout callout-warn">' + ico('alert') +
          '<div><strong>该仓库将被移入回收站，可恢复</strong><p>仓库数据不会被立即销毁。只有超级管理员在「回收站」中执行「彻底删除」才会永久移除数据。删除原因会写入审计日志。</p></div></div>' +
        '<dl class="confirm-list">' +
          '<dt>仓库大小</dt><dd>' + esc(repo.size_text || humanSize(repo.size_bytes)) + '</dd>' +
          '<dt>版本数</dt><dd>r' + esc(repo.revision || 0) + '</dd>' +
          '<dt>最后作者</dt><dd>' + esc(repo.last_author || '—') + '</dd>' +
          '<dt>最后提交</dt><dd>' + esc(fmtDateTime(repo.last_changed)) + '</dd>' +
        '</dl>' +
        '<div class="field"><label class="field-label" for="delete-reason">删除原因 <span class="req">*</span></label>' +
          '<textarea id="delete-reason" class="input" rows="2" maxlength="500" placeholder="例如：项目已归档，迁往其他服务器"></textarea>' +
          '<p class="field-hint">请填写原因，方便后续追溯与恢复判断。</p></div>' +
        '<div class="field"><label class="field-label" for="delete-name">输入仓库名 <span class="mono">' + esc(name) + '</span> 以确认</label>' +
          '<input id="delete-name" class="input mono" autocomplete="off" spellcheck="false" placeholder="' + esc(name) + '"></div>' +
        '<p class="form-error" id="delete-error" role="alert" hidden></p>',
      footer:
        '<button type="button" class="btn btn-subtle" data-act="modal-close">取消</button>' +
        '<button type="button" class="btn btn-danger-solid" id="delete-repo-confirm" disabled>移入回收站</button>',
      onMount(root) {
        const reason = root.querySelector('#delete-reason');
        const nameInput = root.querySelector('#delete-name');
        const button = root.querySelector('#delete-repo-confirm');
        const errorBox = root.querySelector('#delete-error');
        const sync = () => {
          button.disabled = !(nameInput.value.trim() === name && reason.value.trim().length > 0);
        };
        reason.addEventListener('input', sync);
        nameInput.addEventListener('input', sync);
        button.addEventListener('click', async () => {
          if (button.disabled) return;
          errorBox.hidden = true;
          setBusy(button, true, '正在删除…');
          try {
            await api('/repos/' + enc(name), { method: 'DELETE', body: { reason: reason.value.trim() } });
            invalidateRepoCache();
            closeModal(true);
            toast('仓库「' + name + '」已移入回收站', 'success');
            go('#/repos');
          } catch (err) {
            errorBox.textContent = failMessage(err);
            errorBox.hidden = false;
            setBusy(button, false);
            sync();
          }
        });
        window.setTimeout(() => { try { reason.focus(); } catch (err) { /* ignore */ } }, 40);
        sync();
      },
    });
  }

  /* ======================================================================
   * 区块 22：账户表单
   * ==================================================================== */
  function openCreateUserModal() {
    if (!can('manage_users')) {
      toast('你没有新建账户的权限', 'error');
      return;
    }
    openFormModal({
      title: '新建账户',
      subtitle: '新建普通账户（写入 VisualSVN 的 htpasswd 文件）',
      submitText: '新建普通账户',
      keepOpen: true,
      body:
        '<div class="callout callout-info">' + ico('info') +
          '<div><strong>账户将立即生效</strong><p>这里创建的是<strong>普通账户</strong>，可用于 SVN 认证与浏览；' +
          '需要管理员权限时，由超级管理员在「管理员」页分配角色。</p></div></div>' +
        '<div class="field"><label class="field-label" for="user-name">账户名 <span class="req">*</span></label>' +
          '<input id="user-name" class="input mono" maxlength="32" autocomplete="off" spellcheck="false" placeholder="例如：zhangsan">' +
          '<p class="field-hint">2–32 个字符，仅含字母、数字、点、下划线、短横线。</p></div>' +
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="user-password">密码 <span class="req">*</span></label>' +
            '<input id="user-password" class="input" type="password" autocomplete="new-password" placeholder="至少 6 个字符"></div>' +
          '<div class="field"><label class="field-label" for="user-password2">确认密码 <span class="req">*</span></label>' +
            '<input id="user-password2" class="input" type="password" autocomplete="new-password" placeholder="再次输入密码"></div>' +
        '</div>',
      async onSubmit({ form }) {
        const username = String(form.querySelector('#user-name').value || '').trim();
        const password = form.querySelector('#user-password').value;
        const confirmation = form.querySelector('#user-password2').value;
        if (!/^[A-Za-z0-9._-]{2,32}$/.test(username)) throw new Error('账户名不合法：2–32 个字符，仅含字母、数字、点、下划线、短横线。');
        if (password.length < 6) throw new Error('密码至少需要 6 个字符。');
        if (password !== confirmation) throw new Error('两次输入的密码不一致。');
        let result;
        try {
          result = await api('/users', { method: 'POST', body: { username: username, password: password } });
        } catch (err) {
          const message = failMessage(err);
          if (message.indexOf('已存在') === -1) throw err;
          const reset = window.confirm('账户「' + username + '」已经存在。\n\n继续会重置它的密码，而不是新建账户。要为它重置密码吗？');
          if (!reset) throw new Error('已取消：没有修改任何账户。');
          result = await api('/users', { method: 'POST', body: { username: username, password: password, reset: true } });
        }
        state.users = null;
        closeModal(true);
        toast(result && result.reset ? '已重置「' + username + '」的密码' : '账户「' + username + '」已创建', 'success');
        if (result && result.reset) { onRoute(); return; }
        openFormModal({
          title: '下一步：为账户分配权限',
          subtitle: '账户：' + username,
          submitText: '去分配仓库权限',
          body:
            '<div class="callout callout-info">' + ico('info') +
              '<div><strong>账户已创建，但还没有仓库权限</strong><p>新账户能登录，但在被授权之前看不到任何仓库。' +
              '可以现在去「批量授权」给它开权限，也可以稍后在账户页或仓库详情里处理。</p></div></div>',
          async onSubmit() {
            closeModal(true);
            go('#/grant?account=' + encodeURIComponent(username));
          },
        });
      },
    });
  }

  function openResetPasswordModal(username) {
    if (!can('manage_users')) {
      toast('你没有重置密码的权限', 'error');
      return;
    }
    openFormModal({
      title: '重置账户密码',
      subtitle: '账户：' + username,
      submitText: '重置密码',
      body:
        '<div class="callout callout-info">' + ico('info') +
          '<div><strong>密码将立即更新</strong><p>新密码会写入 VisualSVN 的 htpasswd 文件并记录审计日志，请通过安全渠道告知用户。</p></div></div>' +
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="new-password">新密码 <span class="req">*</span></label>' +
            '<input id="new-password" class="input" type="password" autocomplete="new-password" placeholder="至少 6 个字符">' +
            '<p class="field-hint">长度至少 6 个字符。</p></div>' +
          '<div class="field"><label class="field-label" for="confirm-password">确认密码 <span class="req">*</span></label>' +
            '<input id="confirm-password" class="input" type="password" autocomplete="new-password" placeholder="再次输入新密码"></div>' +
        '</div>',
      async onSubmit({ form }) {
        const password = form.querySelector('#new-password').value;
        const confirmation = form.querySelector('#confirm-password').value;
        if (password.length < 6) throw new Error('密码至少需要 6 个字符。');
        if (password !== confirmation) throw new Error('两次输入的密码不一致。');
        await api('/users', { method: 'POST', body: { username: username, password: password, reset: true } });
        closeModal(true);
        toast('账户「' + username + '」密码已重置，旧会话已失效', 'success');
      },
    });
  }

  function confirmDeleteUser(username) {
    openConfirmModal({
      title: '删除账户',
      danger: true,
      // 删除是“进存档、可在「已删除」恢复”的可逆操作：不能同时挂
      // “不可撤销”通用横幅，否则弹窗自相矛盾（实测确实可恢复）。
      reversible: true,
      message: '<p>确定删除 VisualSVN 账户 <strong>' + esc(username) + '</strong> 吗？</p>' +
        '<p class="muted small">该账户将立即无法通过 SVN 认证；仓库中的授权规则不会被自动删除。' +
        '删除后账户会进入存档，可在本页「已删除」里恢复；操作会记录审计日志。</p>',
      confirmText: '删除账户',
      async onConfirm() {
        await api('/users/' + enc(username), { method: 'DELETE' });
        state.users = null;
        toast('账户「' + username + '」已删除', 'success');
        onRoute();
      },
    });
  }

  /* ======================================================================
   * 区块 23：管理员表单
   * ==================================================================== */
  async function openAddAdminModal() {
    if (!can('manage_admins')) {
      toast('只有超级管理员可以添加管理员', 'error');
      return;
    }
    let users = [];
    try {
      users = await ensureUsers(true);
    } catch (err) {
      toast(failMessage(err), 'error');
      return;
    }
    if (!users.length) {
      toast('当前没有可用的 VisualSVN 账户，请先新建账户。', 'error');
      return;
    }
    const options = users.map((name) => '<option value="' + esc(name) + '">' + esc(name) + '</option>').join('');
    openFormModal({
      title: '新增管理员',
      subtitle: '从 VisualSVN 账户中选择用户，授予管理员/超级管理员；普通账户请到「账户」页创建',
      submitText: '添加管理员',
      body:
        '<div class="form-grid">' +
          '<div class="field"><label class="field-label" for="admin-username">用户名 <span class="req">*</span></label>' +
            '<select id="admin-username" class="input">' + options + '</select>' +
            '<p class="field-hint">账户列表来自 VisualSVN htpasswd 文件。</p></div>' +
          '<div class="field"><label class="field-label" for="admin-role">角色 <span class="req">*</span></label>' +
            '<select id="admin-role" class="input">' +
              '<option value="admin">管理员（管理仓库与账户）</option>' +
              '<option value="superadmin">超级管理员（可删除仓库、管理管理员）</option>' +
            '</select></div>' +
          '<div class="field field-full"><label class="field-label" for="admin-note">备注</label>' +
            '<input id="admin-note" class="input" maxlength="200" placeholder="可选，例如：研发一部"></div>' +
        '</div>',
      async onSubmit({ form }) {
        const username = form.querySelector('#admin-username').value;
        const role = form.querySelector('#admin-role').value;
        const note = String(form.querySelector('#admin-note').value || '').trim();
        await api('/admins', { method: 'POST', body: { username: username, role: role, note: note } });
        closeModal(true);
        toast('已添加管理员「' + username + '」', 'success');
        onRoute();
      },
    });
  }

  function openAdminNoteModal(username) {
    const admin = (state.adminsData || []).find((item) => item.username === username) || {};
    openFormModal({
      title: '编辑管理员备注',
      subtitle: '用户：' + username,
      submitText: '保存备注',
      body:
        '<div class="field"><label class="field-label" for="admin-note-input">备注</label>' +
          '<input id="admin-note-input" class="input" maxlength="200" value="' + esc(admin.note || '') + '" placeholder="例如：研发一部">' +
          '<p class="field-hint">备注仅用于管理台标注，不影响权限。</p></div>',
      async onSubmit({ form }) {
        const note = String(form.querySelector('#admin-note-input').value || '').trim();
        await api('/admins', { method: 'POST', body: { username: username, role: admin.role, note: note } });
        closeModal(true);
        toast('备注已更新', 'success');
        onRoute();
      },
    });
  }

  function confirmRemoveAdmin(username) {
    openConfirmModal({
      title: '移除管理员',
      danger: true,
      message: '<p>确定要移除管理员 <strong>' + esc(username) + '</strong> 吗？</p>' +
        '<p class="muted small">该用户会立即失去管理控制台访问权限；其 VisualSVN 账户与仓库数据不受影响。</p>',
      confirmText: '移除管理员',
      async onConfirm() {
        await api('/admins/' + enc(username), { method: 'DELETE' });
        toast('已移除管理员「' + username + '」', 'success');
        onRoute();
      },
    });
  }

  function handleAdminRoleChange(select) {
    const username = select.dataset.username || '';
    const nextRole = select.value;
    const currentRole = select.dataset.current || '';
    if (nextRole === currentRole) return;
    select.value = currentRole;
    const admin = (state.adminsData || []).find((item) => item.username === username) || {};
    openConfirmModal({
      title: '修改管理员角色',
      message: '<p>将 <strong>' + esc(username) + '</strong> 的角色从 ' + roleBadge(currentRole) + ' 改为 ' + roleBadge(nextRole) + '？</p>' +
        '<p class="muted small">角色变更立即生效。系统必须保留至少一个超级管理员，因此最后一个超级管理员无法被降级。</p>',
      confirmText: '修改角色',
      async onConfirm() {
        await api('/admins', { method: 'POST', body: { username: username, role: nextRole, note: admin.note || '' } });
        toast('「' + username + '」的角色已更新', 'success');
        onRoute();
      },
    });
  }

  /* ======================================================================
   * 区块 24：全局事件处理
   * ==================================================================== */
  async function onDocumentClick(event) {
    // 用户表「⋯」菜单：点击外部或另一个菜单时收起
    document.querySelectorAll('details.actions-menu[open]').forEach(function (menu) {
      if (!menu.contains(event.target)) menu.open = false;
    });
    if (state.globalSearch.open && !event.target.closest('.global-search')) closeSearchPanel();
    const node = event.target.closest('[data-act]');
    if (!node) return;
    const targetTag = String(event.target.tagName || '').toLowerCase();
    // 下拉框/选项的 data-act 必须在 change 时执行；点击（展开下拉）不能触发动作，
    // 否则会立刻重渲染，表现为“点一下页面闪、松开下拉框就没了”。
    if (targetTag === 'select' || targetTag === 'option') return;
    const action = node.dataset.act;
    const name = node.dataset.name || '';
    if (action === 'repo-open' && event.target.closest('.desc-cell')) return;
    try {
      switch (action) {
        case 'boot-retry': location.reload(); return;
        case 'admin-groups-edit': {
          const admin = (state.adminsData || []).find((a) => a.username === node.dataset.username);
          openAdminGroupsModal(admin);
          return;
        }
        case 'nav-toggle': {
          const opened = document.body.classList.toggle('nav-open');
          // 移动导航按钮必须暴露展开状态，读屏与键盘用户才知道当前是开还是关
          node.setAttribute('aria-expanded', opened ? 'true' : 'false');
          return;
        }
        case 'modal-close': closeModal(); return;
        case 'drawer-close': closeDrawer(true); return;
        case 'diff-expand-all':
          Array.prototype.forEach.call(document.querySelectorAll('#drawer-root .diff-file'), function (el) { el.open = true; });
          return;
        case 'diff-collapse-all':
          Array.prototype.forEach.call(document.querySelectorAll('#drawer-root .diff-file'), function (el) { el.open = false; });
          return;
        case 'theme-toggle': toggleTheme(); return;
        case 'cmd-open': openPalette(); return;
        case 'palette-close': closePalette(); return;
        case 'palette-pick': activatePalette(Number(node.dataset.index)); return;
        case 'refresh': onRoute(); return;
        case 'new-repo': await openCreateRepoModal(); return;
        case 'repo-open': go('#/repos/' + encodeURIComponent(name)); return;
        case 'repo-sort': sortRepos(node.dataset.sort || 'name'); return;
        case 'repo-page': gotoRepoPage(Number(node.dataset.page) || 1); return;
        case 'repo-transfer': await openRepoTransfer(node.dataset.name || ''); return;
        case 'highrisk-cancel': {
          if (!window.confirm('取消这条高危复核单？')) return;
          await api('/highrisk/' + enc(node.dataset.id || '') + '/cancel', { method: 'POST', body: {} });
          toast('已取消复核单', 'ok');
          await viewHighrisk(parseRoute(), routeToken);
          return;
        }
        case 'highrisk-gate-review': closeModal(true); go('#/highrisk'); return;
        case 'highrisk-gate-admins': closeModal(true); go('#/admins'); return;
        case 'highrisk-approve': openHighriskDecision(node.dataset.id || '', 'approve'); return;
        case 'highrisk-reject': openHighriskDecision(node.dataset.id || '', 'reject'); return;
        case 'highrisk-save-config': {
          const kinds = Array.from(document.querySelectorAll('.highrisk-kind:checked')).map(function (box) { return box.value; });
          await api('/highrisk/config', { method: 'PUT', body: { enforced: kinds } });
          toast('强制复核配置已保存（' + kinds.length + ' 类）', 'ok');
          await viewHighrisk(parseRoute(), routeToken);
          return;
        }
        case 'backup-integrity-latest':
        case 'backup-integrity-all': {
          const scope = node.dataset.act === 'backup-integrity-all' ? 'all' : 'latest';
          if (!window.confirm(scope === 'all'
              ? '对全部备份执行 L1 校验 + 最新 hotcopy L2 校验？可能与备份任务抢 IO。'
              : '校验每个仓库的最新备份副本（L1+L2）？')) return;
          const started = await api('/backups/integrity-check', { method: 'POST', body: { scope: scope } });
          const jobId = (started.job || {}).id || '';
          toast('完整性校验已在后台执行', 'ok');
          const finished = await waitJob(jobId, null, 20 * 60 * 1000);
          const summary = (finished && finished.result) || {};
          toast(summary.failed && summary.failed.length
            ? '校验完成：失败 ' + summary.failed.length + ' 份'
            : '校验完成：' + (summary.checked || 0) + ' 份全部通过', summary.failed && summary.failed.length ? 'danger' : 'ok');
          await viewBackups(parseRoute(), routeToken);
          return;
        }
        case 'repo-sensitivity': {
          const name = node.dataset.name || '';
          const current = (state.repoDetail && state.repoDetail.repo && state.repoDetail.repo.sensitivity) || {};
          openFormModal({
            title: '设置敏感级别：' + name,
            subtitle: '敏感/核心仓库新增 rw 授权需另一名超级管理员复核',
            submitText: '保存级别',
            body: '<div class="field"><label class="field-label">级别</label>' +
              '<select id="sens-level" class="input">' +
                '<option value="normal"' + (current.level === 'normal' ? ' selected' : '') + '>普通</option>' +
                '<option value="sensitive"' + (current.level === 'sensitive' ? ' selected' : '') + '>敏感</option>' +
                '<option value="critical"' + (current.level === 'critical' ? ' selected' : '') + '>核心</option>' +
              '</select></div>' +
              '<div class="field"><label class="field-label">说明（可选）</label><input id="sens-reason" class="input" value="' + esc(current.reason || '') + '"></div>',
            async onSubmit({ form }) {
              await api('/repos/' + enc(name) + '/sensitivity', { method: 'PUT', body: {
                level: form.querySelector('#sens-level').value,
                reason: form.querySelector('#sens-reason').value } });
              toast('敏感级别已更新', 'ok');
              await viewRepos(parseRoute(), routeToken);
            },
          });
          return;
        }
        case 'user-block': {
          const name = node.dataset.username || '';
          if (!window.confirm('临时封禁 ' + name + '？封禁期间无法登录控制台，可随时解封。')) return;
          await api('/users/' + enc(name) + '/block', { method: 'POST', body: { reason: '管理员手动封禁' } });
          toast('已临时封禁 ' + name, 'ok');
          await viewUsers(parseRoute(), routeToken);
          return;
        }
        case 'user-unblock': {
          const name = node.dataset.username || '';
          await api('/users/' + enc(name) + '/unblock', { method: 'POST', body: {} });
          toast('已解封 ' + name, 'ok');
          await viewUsers(parseRoute(), routeToken);
          return;
        }
        case 'review-filter': {
          const days = Number((document.getElementById('review-days') || {}).value || 90);
          const stale = !!(document.getElementById('review-stale') || {}).checked;
          const query = ((document.getElementById('review-q') || {}).value || '').trim();
          const kind = (document.getElementById('review-kind') || {}).value || '';
          const stateFilter = (document.getElementById('review-state') || {}).value || '';
          const size = (document.getElementById('review-size') || {}).value || '100';
          go('#/access-review?days=' + days + (stale ? '&stale_only=1' : '') +
             (query ? '&q=' + encodeURIComponent(query) : '') +
             (kind ? '&kind=' + kind : '') + (stateFilter ? '&state=' + stateFilter : '') +
             '&size=' + size);
          return;
        }
        case 'review-page': {
          const next = Number(node.dataset.page || 1);
          const params = new URLSearchParams(parseRoute().query);
          if (next > 1) params.set('page', String(next)); else params.delete('page');
          go(hashFor('access-review', Object.fromEntries(params.entries())));
          return;
        }
        case 'review-keep':
        case 'review-readonly':
        case 'review-revoke': {
          const action = node.dataset.act.replace('review-', '');
          if (action === 'revoke' && !window.confirm('撤销 ' + node.dataset.account + ' 在 ' + node.dataset.repo + ' 的授权？')) return;
          await api('/access-review/decision', { method: 'POST', body: {
            repo: node.dataset.repo, path: node.dataset.path,
            account: node.dataset.account, decision: action,
            note: action === 'revoke' ? '权限复核撤销' : '' } });
          toast('已记录复核结论：' + action, 'ok');
          await viewAccessReview(parseRoute(), routeToken);
          return;
        }
        case 'security-scan': {
          const res = await api('/security/scan-login-failures', { method: 'POST', body: {} });
          toast('扫描完成：发现 ' + (res.count || 0) + ' 个异常来源', (res.count || 0) ? 'warn' : 'ok');
          await viewSystem(routeToken);
          return;
        }
        case 'settings-unlock': {
          const ok = await ensureStepUp();
          if (ok) await viewSystem(routeToken);
          return;
        }
        case 'settings-save': {
          const payload = {};
          document.querySelectorAll('[data-setting]').forEach(function (input) {
            payload[input.dataset.setting] = Number(input.value);
          });
          try {
            await withStepUp(function () {
              return api('/settings', { method: 'PUT', body: payload });
            });
            toast('设置已保存', 'success');
            await viewSystem(routeToken);
          } catch (err) {
            toast(err.message || '保存失败', 'error');
          }
          return;
        }
        case 'quality-settings-save': {
          try {
            await withStepUp(function () {
              return api('/system/quality-llm', { method: 'PUT', body: qualitySettingsPayload() });
            });
            toast('质量判定设置已保存；worker 下一轮自动生效', 'success');
            await viewSystem(routeToken);
          } catch (err) {
            toast(err.message || '保存失败', 'error');
          }
          return;
        }
        case 'quality-settings-test': {
          const box = document.getElementById('qs-test-result');
          if (box) box.textContent = '正在测试…';
          try {
            const payload = qualitySettingsPayload();
            // 测试不落盘：未填密钥时沿用已保存的密钥（后端用生效配置）。
            delete payload.judge_api_key;
            delete payload.review_api_key;
            const res = await withStepUp(function () {
              return api('/system/quality-llm/test', { method: 'POST', body: payload });
            });
            const result = (res && res.result) || {};
            const text = result.ok
              ? '连接成功：' + (result.model || '') + ' ' + (result.status || '') + '（' + (result.elapsed_ms || 0) + ' ms）'
              : '失败：' + (result.error || ('HTTP ' + (result.status || 0)));
            if (box) box.textContent = text;
            toast(text, result.ok ? 'success' : 'error');
          } catch (err) {
            if (box) box.textContent = err.message || '测试失败';
            toast(err.message || '测试失败', 'error');
          }
          return;
        }
        case 'notify-config-save': {          const input = document.getElementById('notify-webhook');
          const url = String(input ? input.value : '').trim();
          if (!url) { toast('请填写 webhook 地址', 'warn'); return; }
          const res = await api('/system/notify-config', { method: 'PUT', body: { webhook: url } });
          toast('告警通道已保存：' + (res.host || ''), 'ok');
          await viewSystem(routeToken);
          return;
        }
        case 'notify-config-clear': {
          if (!window.confirm('清除告警 webhook？')) return;
          await api('/system/notify-config', { method: 'PUT', body: { webhook: '' } });
          toast('已清除告警通道', 'ok');
          await viewSystem(routeToken);
          return;
        }
        case 'notify-test': {
          const res = await api('/system/notify-test', { method: 'POST', body: {} });
          toast(res.delivered ? '测试告警已发送' : '事件日志已写，webhook 未送达', res.delivered ? 'ok' : 'warn');
          return;
        }
        case 'revoke-sessions': {
          if (!window.confirm('确定撤销该账户在所有设备上的登录会话？当前页面也需要重新登录。')) return;
          await api('/me/sessions/revoke', { method: 'POST', body: {} });
          toast('已撤销全部会话，请重新登录', 'ok');
          setTimeout(function () { location.replace('/login'); }, 800);
          return;
        }
        case 'request-renew': {
          const res = await api('/requests/' + enc(node.dataset.id || '') + '/renew', {
            method: 'POST', body: { days: 30 },
          });
          toast(res.mode === 'direct' ? '已续期至 ' + res.expires_at
            : '已生成续期申请，等待审批', 'ok', 7000);
          if (parseRoute().name === 'me') await viewMe(parseRoute(), routeToken);
          return;
        }
        case 'audit-retention-save': {
          const select = document.getElementById('audit-retention');
          const days = Number(select ? select.value : 180);
          await api('/access-audit/retention', { method: 'PUT', body: { days: days } });
          toast('访问审计保留策略已更新为 ' + days + ' 天（90–730）', 'ok');
          await viewAccessAudit(parseRoute(), routeToken);
          return;
        }
        case 'audit-search': {
          await applyAccessAuditFilters();
          return;
        }
        case 'access-audit-page': {
          const page = Number(node.dataset.page) || 1;
          const params = accessAuditQuery(parseRoute());
          if (page > 1) params.set('page', String(page)); else params.delete('page');
          replaceHash(hashFor('access-audit', Object.fromEntries(params.entries())));
          await viewAccessAudit(parseRoute(), routeToken);
          return;
        }
        case 'audit-clear':
          replaceHash(hashFor('access-audit', {}));
          await viewAccessAudit(parseRoute(), routeToken);
          return;
        case 'audit-trace': await auditTrace(node.dataset.user || ''); return;
        case 'alert-ack': {
          const ids = String(node.dataset.ids || node.dataset.id || '')
            .split(',').map(function (value) { return value.trim(); }).filter(Boolean);
          if (!ids.length) return;
          const result = await api('/system/alerts/ack', { method: 'POST', body: { ids: ids } });
          toast('已标记 ' + (result.changed || 0) + ' 条告警为已读', 'ok');
          await viewSystem(routeToken);
          return;
        }
        case 'alerts-ack-all': {
          const result = await api('/system/alerts/ack', { method: 'POST', body: { all: true } });
          toast('已标记 ' + (result.changed || 0) + ' 条告警为已读', 'ok');
          await viewSystem(routeToken);
          return;
        }
        case 'alerts-clear-read': {
          if (!window.confirm('清除所有“已读”告警？该操作会写审计日志，且不能恢复。')) return;
          const result = await api('/system/alerts/clear', { method: 'POST', body: { mode: 'read' } });
          toast('已清除 ' + (result.removed || 0) + ' 条已读告警', 'ok');
          await viewSystem(routeToken);
          return;
        }
        case 'alerts-clear-all': {
          if (!window.confirm('清除全部告警记录？该操作会写审计日志，且不能恢复。')) return;
          const result = await api('/system/alerts/clear', { method: 'POST', body: { mode: 'all' } });
          toast('已清除 ' + (result.removed || 0) + ' 条告警', 'ok');
          await viewSystem(routeToken);
          return;
        }
        case 'sla-open': replaceHash(hashFor('requests', {})); return;
        case 'lifecycle-filter': {
          await applyLifecycleFilters();
          return;
        }
        case 'lifecycle-renew': await lifecycleRenew([node.dataset.name], Number(node.dataset.days || 30)); return;
        case 'lifecycle-owner': lifecycleOwner([node.dataset.name]); return;
        case 'lifecycle-batch-renew': await lifecycleRenew(lifecycleSelected(), Number(node.dataset.days || 30)); return;
        case 'lifecycle-batch-owner': lifecycleOwner(lifecycleSelected()); return;
        case 'lifecycle-open': replaceHash(hashFor('users', { q: node.dataset.name })); return;
        case 'import-preview': {
          const diff = await api('/production-import/preview', { method: 'POST', body: importPayloadFromForm() });
          renderImportDiff(diff.diff || {});
          toast('差异已生成，请确认后导入', 'ok');
          return;
        }
        case 'import-apply': {
          if (!window.confirm('确认把生产 htpasswd/groups.conf 写入本机？会先自动快照，可回滚。')) return;
          const result = await api('/production-import/apply', {
            method: 'POST',
            body: Object.assign(importPayloadFromForm(), { confirm: true }),
          });
          toast('导入完成：新增 ' + (result.users.added || []).length + ' 个账户、' +
            (result.groups.changes || []).length + ' 个分组变更；快照 ' + result.snapshot, 'ok', 9000);
          await viewProductionImport(parseRoute(), routeToken);
          return;
        }
        case 'import-rollback': {
          if (!window.confirm('回滚会覆盖当前 htpasswd/groups.conf，确定？')) return;
          const result = await api('/production-import/rollback', {
            method: 'POST',
            body: { snapshot: node.dataset.id },
          });
          toast('已回滚 ' + result.snapshot + '（恢复 ' + (result.restored || []).join('、') + '）', 'ok', 8000);
          await viewProductionImport(parseRoute(), routeToken);
          return;
        }
        case 'groups-create-missing': {
          const res = await api('/groups/repair', { method: 'POST', body: { action: 'create_missing' } });
          toast('已创建缺失组 ' + (res.created || []).length + ' 个' +
            ((res.failed || []).length ? '，失败 ' + res.failed.length : ''), 'ok', 6000);
          await viewAssetReport(parseRoute(), routeToken);
          return;
        }
        case 'groups-delete-empty': {
          if (!window.confirm('删除所有「无成员且未被任何仓库引用」的空组？')) return;
          const res = await api('/groups/repair', { method: 'POST', body: { action: 'delete_empty' } });
          toast('已删除 ' + (res.removed || []).length + ' 个空组' +
            ((res.skipped || []).length ? '，保留被引用组 ' + res.skipped.length + ' 个' : ''), 'ok', 6000);
          await viewAssetReport(parseRoute(), routeToken);
          return;
        }
        case 'groups-merge': {
          const groupsData = await api('/groups');
          const list = (groupsData.items || []).map(function (group) { return group.name; });
          if (list.length < 2) { toast('至少需要两个组才能合并', 'warn'); return; }
          openFormModal({
            title: '合并组',
            subtitle: '把源组成员并入目标组，并把所有仓库授权中的 @源组 改为 @目标组，然后删除源组',
            submitText: '执行合并',
            body:
              '<div class="field"><label class="field-label" for="merge-source">源组</label><select id="merge-source" class="input">' +
                list.map(function (name) { return '<option value="' + esc(name) + '">' + esc(name) + '</option>'; }).join('') +
              '</select></div>' +
              '<div class="field"><label class="field-label" for="merge-target">目标组</label><select id="merge-target" class="input">' +
                list.map(function (name) { return '<option value="' + esc(name) + '">' + esc(name) + '</option>'; }).join('') +
              '</select></div>',
            async onSubmit({ form }) {
              const source = form.querySelector('#merge-source').value;
              const target = form.querySelector('#merge-target').value;
              if (source === target) throw new Error('源组和目标组不能相同');
              const res = await api('/groups/repair', { method: 'POST', body: { action: 'merge', source, target } });
              toast('已合并 ' + res.source + ' → ' + res.target + '（' + res.repos + ' 个仓库授权已改写）', 'ok', 8000);
              await viewAssetReport(parseRoute(), routeToken);
            },
          });
          return;
        }
        case 'backup-policy-create': openBackupPolicyModal(null); return;
        case 'backup-policy-edit': {
          const policies = (state.backupsData && state.backupsData.policies) || [];
          const found = policies.find(function (item) { return item.id === node.dataset.id; });
          openBackupPolicyModal(found || null);
          return;
        }
        case 'backup-policy-run': await runBackupPolicy(node.dataset.id || '', false); return;
        case 'backup-policy-drill': await runBackupPolicy(node.dataset.id || '', true); return;
        case 'backup-policy-delete': {
          if (!window.confirm('确定删除该备份策略？（不会删除已有备份）')) return;
          await api('/backup-policies/' + enc(node.dataset.id || ''), { method: 'DELETE' });
          toast('策略已删除', 'ok');
          const route = parseRoute();
          await viewBackups(route, routeToken);
          return;
        }
        case 'repo-state': openRepoStateModal(node.dataset.name || '', node.dataset.state || 'active'); return;
        case 'repo-desc-edit': startRepoDescEdit(node); return;
        case 'repo-search-clear': {
          const input = document.getElementById('repos-search');
          if (input) input.value = '';
          state.reposList = Object.assign({}, state.reposList || reposQueryState(parseRoute()), { q: '', page: 1 });
          replaceHash(reposHash(state.reposList));
          refreshReposList();
          return;
        }
        case 'repo-desc-modal':
          openRepoDescModal(name, state.repoDetail && state.repoDetail.name === name ? state.repoDetail.description : '');
          return;
        case 'repo-fav': toggleFavorite(name); return;
        case 'repo-copy': openCopyRepoModal(name); return;
        case 'repo-rename': openRenameRepoModal(name); return;
        case 'repo-delete': await openDeleteRepoModal(name); return;
        case 'repo-tab': switchRepoTab(node.dataset.tab || 'overview'); return;
    case 'repo-dir': await openRepoDir(node.dataset.path || '/'); return;
    case 'repo-file': await openRepoFile(node.dataset.path || ''); return;
    case 'repo-file-close': closeRepoPreview(); return;
    case 'repo-file-retry': await openRepoFile(node.dataset.path || ''); return;
    case 'repo-file-copy': await copyAndToast(node.dataset.path || '', '已复制文件路径', node); return;
    case 'repo-dir-link':
      await copyAndToast(repoFileLink(node.dataset.name || '', node.dataset.path || '/'),
                         '已复制目录链接', node);
      return;
    case 'repo-file-link':
      await copyAndToast(repoFileLink(node.dataset.name || '', node.dataset.path || '/'),
                         '已复制文件链接', node);
      return;
    case 'repo-dir-svn':
      await copyAndToast(svnPath(node.dataset.name || '', node.dataset.path || '/'),
                         '已复制 SVN 目录地址', node);
      return;
    case 'repo-file-svn':
      await copyAndToast(svnPath(node.dataset.name || '', node.dataset.path || '/'),
                         '已复制 SVN 文件地址', node);
      return;
    case 'repo-filter-clear': clearRepoFileFilter(); return;
    case 'repo-back-list': go(state.reposListHash || '#/repos'); return;
    case 'delivery-open': {
      go(hashFor('delivery-readiness', {}));
      return;
    }
    case 'delivery-recalc': {
      try {
        const result = await api('/delivery-readiness/recalc', { method: 'POST', body: {} });
        toast(result.started ? '已开始重算（与资料完整性同一次）' : '重算已在运行', 'success');
        window.setTimeout(function () {
          const route = parseRoute();
          if (route.name === 'delivery-readiness') viewDeliveryReadiness(route, routeToken);
        }, 2500);
      } catch (err) {
        toast(err.message || '重算失败', 'error');
      }
      return;
    }
    case 'delivery-config-save': {
      const required = Array.from(document.querySelectorAll('.delivery-required:checked'))
        .map(function (box) { return box.value; });
      try {
        await api('/delivery-readiness/config', { method: 'POST', body: { required: required } });
        toast('必需类别已更新，正在重算', 'success');
        window.setTimeout(function () {
          const route = parseRoute();
          if (route.name === 'delivery-readiness') viewDeliveryReadiness(route, routeToken);
        }, 2500);
      } catch (err) {
        toast(err.message || '保存失败', 'error');
      }
      return;
    }
    case 'doc-cell': {
      const box = document.getElementById('doc-cell-detail');
      if (box) {
        box.innerHTML = docCellDetailHTML(node.dataset.repo || '', node.dataset.category || '');
        box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
      return;
    }
    case 'doc-recalc': {
      try {
        const result = await api('/doc-completeness/recalc', { method: 'POST', body: {} });
        toast(result.started ? '已开始重算资料完整性（后台）' : '重算已在运行', 'success');
        window.setTimeout(function () {
          const route = parseRoute();
          if (route.name === 'doc-completeness') viewDocCompleteness(route, routeToken);
        }, 2500);
      } catch (err) {
        toast(err.message || '重算失败', 'error');
      }
      return;
    }
    case 'doc-override': {
      try {
        await api('/doc-completeness/override', { method: 'POST', body: {
          repo: node.dataset.repo || '', category: node.dataset.category || '',
          not_applicable: node.dataset.notApplicable === '1' } });
        toast('已更新适用性', 'success');
        const route = parseRoute();
        if (route.name === 'doc-completeness') await viewDocCompleteness(route, routeToken);
      } catch (err) {
        toast(err.message || '更新失败', 'error');
      }
      return;
    }
    case 'doc-cert': {
      const enabled = !!node.checked;
      try {
        await api('/doc-completeness/attribute', { method: 'POST', body: {
          repo: node.dataset.repo || '', attribute: 'cert_required', enabled: enabled } });
        toast(enabled ? '已标记需要认证：认证资料计入该仓完整度' : '已取消：认证资料不计入该仓完整度',
              'success');
        const route = parseRoute();
        if (route.name === 'doc-completeness') await viewDocCompleteness(route, routeToken);
      } catch (err) {
        node.checked = !enabled;
        toast(err.message || '更新失败', 'error');
      }
      return;
    }
    case 'quality-report-export': {
      const weekArg = qualityWeekParam(parseRoute());
      window.location.href = API_ROOT + '/quality-report/export.csv?week=' + encodeURIComponent(weekArg);
      return;
    }
    case 'quality-adjudicate': {
      const verdict = node.dataset.verdict === 'low' ? 'low' : 'ok';
      node.disabled = true;
      try {
        await api('/commit-quality/adjudicate', {
          method: 'POST', body: {
            repo: node.dataset.repo,
            revision: Number(node.dataset.rev),
            verdict: verdict
          }
        });
        toast('已记录人工复核结论：' + (verdict === 'low' ? '低质量' : '合格'), 'success', 2600);
        await loadCommitQuality();
      } catch (err) {
        toast('人工复核失败：' + ((err && err.message) || err), 'error', 3000);
        node.disabled = false;
      }
      return;
    }
    case 'quality-retry-failed': {
      const btn = node;
      btn.disabled = true;
      try {
        const result = await api('/commit-quality/retry-failed', { method: 'POST', body: {} });
        toast((result.requeued || 0) + ' 条判定失败已重新排队，下一轮 worker 会重判',
          'success', 3200);
        await loadCommitQuality();
      } catch (err) {
        toast('重判失败：' + ((err && err.message) || err), 'error', 3200);
        btn.disabled = false;
      }
      return;
    }
    case 'quality-export': {
      const params = new URLSearchParams({ days: String(qualityFilters.days || 7) });
      if (qualityFilters.repo) params.set('repo', qualityFilters.repo);
      if (qualityFilters.author) params.set('author', qualityFilters.author);
      window.location.href = API_ROOT + '/commit-quality/export.csv?' + params.toString();
      return;
    }
    case 'quality-week': {
      go(hashFor('quality-report', { week: node.dataset.week || 'this' }));
      return;
    }
    case 'quality-week-date': {
      const value = String((document.getElementById('quality-week-date') || {}).value || '').trim();
      go(hashFor('quality-report', value ? { week: value } : { week: 'this' }));
      return;
    }
    case 'quality-generate': {
      try {
        await api('/quality-report/generate', { method: 'POST', body: { week: node.dataset.week || 'last' } });
        toast('已生成/覆盖该周快照', 'success');
        const route = parseRoute();
        if (route.name === 'quality-report') await viewQualityReport(route, routeToken);
      } catch (err) {
        toast(err.message || '生成失败', 'error');
      }
      return;
    }
    case 'repo-tag-confirm':
      await repoTagAction(node.dataset.repo || '', 'confirm', node.dataset.tag || '',
                          node.dataset.category || '');
      return;
    case 'repo-tag-lock':
      await repoTagAction(node.dataset.repo || '',
                          node.dataset.locked === '1' ? 'unlock' : 'lock',
                          node.dataset.tag || '', node.dataset.category || '');
      return;
    case 'repo-tag-delete':
      openConfirmModal({
        title: '删除标签',
        message: '删除「' + esc(node.dataset.tag || '') + '」后自动重算也不会再加回；确定？',
        confirmText: '删除标签',
        async onConfirm() {
          await repoTagAction(node.dataset.repo || '', 'delete', node.dataset.tag || '',
                              node.dataset.category || '');
        },
      });
      return;
    case 'repo-tag-edit':
      openRepoTagPrompt(node.dataset.repo || '', node.dataset.category || '',
                        { correct: true, title: '纠正标签', value: node.dataset.tag || '' });
      return;
    case 'repo-tag-add':
      openRepoTagPrompt(node.dataset.repo || '', node.dataset.category || '',
                        { title: '人工添加标签' });
      return;
    case 'repo-tag-rebuild':
      repoTagRebuild();
      return;
    case 'repo-search-tag': {
      const route = parseRoute();
      const params = new URLSearchParams(route.query.toString());
      let selected = (params.get('tags') || '').split(',').filter(Boolean);
      const token = node.dataset.category + ':' + node.dataset.tag;
      if (selected.indexOf(token) >= 0) selected = selected.filter(function (item) { return item !== token; });
      else selected.push(token);
      if (selected.length) params.set('tags', selected.join(',')); else params.delete('tags');
      params.delete('page');
      go(hashFor('search', Object.fromEntries(params.entries())));
      return;
    }
    case 'repo-search-page': {
      const route = parseRoute();
      const params = new URLSearchParams(route.query.toString());
      params.set('page', String(node.dataset.page || 1));
      go(hashFor('search', Object.fromEntries(params.entries())));
      return;
    }
    case 'search-tab': {
      const targetTab = String(node.dataset.tab || 'repo');
      const q = String(node.dataset.q || '').trim();
      go(hashFor('search', q ? { q: q, tab: targetTab } : { tab: targetTab }));
      return;
    }
    case 'file-search-page': {
      const params = new URLSearchParams((location.hash.split('?')[1] || ''));
      params.set('page', String(node.dataset.page || 1));
      go(hashFor('search', Object.fromEntries(params.entries())));
      return;
    }
    case 'file-search-open': {
      const repoName = node.dataset.repo || '';
      const fullPath = node.dataset.path || '/';
      const slash = fullPath.lastIndexOf('/');
      const dir = slash > 0 ? fullPath.slice(0, slash) : '/';
      const params = { tab: 'files' };
      if (dir !== '/') params.path = dir;
      params.file = fullPath;
      go(hashFor('repos/' + encodeURIComponent(repoName), params));
      return;
    }
    case 'file-index-rebuild': {
      const data = await api('/file-index/rebuild', { method: 'POST', body: {} });
      toast(data.started ? '已开始重建文件索引' : '索引任务已在运行', data.started ? 'success' : 'warn');
      return;
    }
    case 'search-page-deep': {
      const query = String(node.dataset.q || '').trim();
      if (query) go('#/search?q=' + encodeURIComponent(query) + '&deep=1');
      return;
    }
    case 'search-open-file': {
      const repoName = node.dataset.repo || '';
      const fullPath = node.dataset.path || '/';
      const slash = fullPath.lastIndexOf('/');
      const dir = slash > 0 ? fullPath.slice(0, slash) : '/';
      const params = { tab: 'files' };
      if (dir !== '/') params.path = dir;
      go(hashFor('repos/' + encodeURIComponent(repoName), params));
      return;
    }
        case 'history-page': gotoHistoryPage(parseRoute().repoName, Number(node.dataset.page) || 1); return;
        case 'quality-rewrite-history': {
          openQualityRewriteHistory(node.dataset.repo || '', Number(node.dataset.rev) || 0);
          return;
        }
        case 'quality-rewrite-diff': {
          openQualityRewriteDiff(node.dataset.id || '');
          return;
        }
        case 'quality-copy-suggestion': {
          const suggestionItem = qualityFindItem(node.dataset.repo, node.dataset.rev);
          if (!suggestionItem) { toast('找不到该提交的判定信息，请刷新后重试', 'warn'); return; }
          const text = String(suggestionItem.suggestion ||
            (suggestionItem.fields || {}).template || '').trim();
          if (!text) { toast('这条还没有可复制的建议', 'warn'); return; }
          await copyAndToast(text, '已复制改写建议', node);
          return;
        }
        case 'quality-rewrite': {
          const rewriteItem = qualityFindItem(node.dataset.repo, node.dataset.rev);
          if (!rewriteItem) { toast('找不到该提交的判定信息，请刷新后重试', 'warn'); return; }
          await openQualityRewriteModal(rewriteItem);
          return;
        }
        case 'quality-copy-fix': {
          const qualityItem = qualityFindItem(node.dataset.repo || '', Number(node.dataset.rev) || 0);
          if (qualityItem) await copyAndToast(qualityFixText(qualityItem), '已复制整改建议', node);
          return;
        }
        case 'user-perm-preview':
          await openPermissionPreview('user', node.dataset.username || '');
          return;
        case 'group-perm-preview':
          await openPermissionPreview('group', node.dataset.group || '');
          return;
        case 'perm-draft-add':
          addPermDraft();
          return;
        case 'perm-draft-clear': {
          permPreviewState.grants = [];
          permPreviewState.revokes = [];
          refreshPermDraftList();
          const result = document.getElementById('perm-preview-result');
          if (result) result.innerHTML = '';
          return;
        }
        case 'perm-draft-remove':
          removePermDraft(Number(node.dataset.index) || 0);
          return;
        case 'perm-preview-run':
          await runPermissionPreview();
          return;
        case 'perm-preview-confirm':
          confirmPermissionSummary();
          return;
        case 'audit-scan': {
          setBusy(node, true, '扫描中…');
          try {
            const result = await api('/commit-audit/scan',
              { method: 'POST', body: { limit: 10 } });
            toast('已扫描 ' + (result.scanned || 0) + ' 条提交，命中 ' +
              (result.findings || 0) + ' 条规则', 'success');
            await loadCommitAudit();
          } catch (err) {
            toast(failMessage(err), 'error');
          } finally {
            setBusy(node, false);
          }
          return;
        }
        case 'audit-appeal': openAuditAppeal(node.dataset); return;
        case 'audit-waive': openAuditDecision(node, true); return;
        case 'audit-reject': openAuditDecision(node, false); return;
        case 'audit-review-run': {
          setBusy(node, true, '评审中…');
          try {
            const result = await api('/commit-audit/review', {
              method: 'POST',
              body: { repo: node.dataset.repo || '', revision: Number(node.dataset.rev) || 0 },
            });
            toast(result.skipped ? '非关键模块，未调用模型'
              : ('评审完成：' + (result.issues || []).length + ' 条意见'), 'success');
            await loadCommitAudit();
          } catch (err) {
            toast(failMessage(err), 'error');
          } finally {
            setBusy(node, false);
          }
          return;
        }
        case 'quality-wipe': {
          const wipeItem = qualityFindItem(node.dataset.repo || '', Number(node.dataset.rev) || 0);
          if (wipeItem) openQualityWipe(wipeItem);
          return;
        }
        case 'quality-appeal': {
          const appealItem = qualityFindItem(node.dataset.repo || '', Number(node.dataset.rev) || 0);
          if (appealItem) openQualityAppeal(appealItem);
          return;
        }
        case 'quality-waive':
        case 'quality-reject': {
          const appeal = (qualityReport && Array.isArray(qualityReport.appeals)
            ? qualityReport.appeals : []).find(function (row) {
              return row.id === (node.dataset.id || '');
            });
          if (appeal) openQualityDecision(appeal, action === 'quality-waive');
          return;
        }
        case 'commit-msg-toggle': {
          const article = node.closest('.commit');
          const msg = article ? article.querySelector('.commit-msg') : null;
          if (!msg) return;
          const expanded = msg.classList.toggle('is-expanded');
          node.textContent = expanded ? '收起' : '展开全文';
          node.setAttribute('aria-expanded', expanded ? 'true' : 'false');
          return;
        }
        case 'commit-toggle': {
          const commit = node.closest('.commit');
          const paths = commit ? commit.querySelector('.commit-paths') : null;
          if (!commit || !paths) return;
          const open = paths.hidden;
          paths.hidden = !open;
          commit.classList.toggle('is-open', open);
          node.setAttribute('aria-expanded', open ? 'true' : 'false');
          return;
        }
        case 'copy-svn': await copyAndToast(svnPath(node.dataset.repo || '', node.dataset.path || '/'), '已复制 SVN 路径', node); return;
        case 'copy-text': await copyAndToast(node.dataset.copy || '', '已复制', node); return;
        case 'access-rule-del': confirmDeleteAccessRule(name, node.dataset.path || '/', node.dataset.account || ''); return;
        case 'access-save': await saveAuthzText(name, node); return;
        case 'authz-reset': resetAuthzEditor(); return;
        case 'hook-select': await openHookEditor(name, node.dataset.hook || ''); return;
        case 'hook-save': await saveHook(name, node.dataset.hook || '', node); return;
        case 'repo-verify': await runRepoVerify(name, node); return;
        case 'verify-all': await runVerifyAll(node); return;
        case 'dump-job': {
          const name2 = node.dataset.name || '';
          if (!name2) return;
          setBusy(node, true, '导出中…');
          try {
            const started = await api('/repos/' + enc(name2) + '/dump-job', { method: 'POST', body: {} });
            const jobId = (started.job || {}).id;
            toast('已在后台导出，完成后自动开始下载', 'info');
            const job = await waitJob(jobId, null, 60 * 60 * 1000);
            if (!job || job.status !== 'ok') {
              toast(job && job.error ? '导出失败：' + job.error : '导出失败或超时', 'error');
            } else {
              const size = job.result && job.result.size ? Math.round(job.result.size / 1024) + ' KB' : '';
              toast('导出完成（' + size + '），开始下载', 'success');
              window.location.href = API_ROOT + '/repos/' + encodeURIComponent(name2) + '/dump-file/' + encodeURIComponent(jobId);
            }
          } catch (err) {
            toast(failMessage(err), 'error');
          } finally {
            setBusy(node, false);
            const ops = document.querySelector('[data-act="dump-job"][data-name="' + name2 + '"]');
            if (ops) ops.textContent = '导出 dump';
          }
          return;
        }
        case 'backup-create': await createBackup(name, node.dataset.kind || 'hotcopy', node); return;
        case 'backup-delete': confirmDeleteBackup(node.dataset.id || ''); return;
        case 'authors-all': await openAllAuthorsModal(Number(node.dataset.days) || 30); return;
        case 'activity-days': await switchActivityDays(Number(node.dataset.days) || 30); return;
        case 'recycle-restore':
          confirmRestoreRecycle({ id: node.dataset.id, name: node.dataset.name, size: node.dataset.size });
          return;
        case 'recycle-purge':
          openPurgeRecycleModal({ id: node.dataset.id, name: node.dataset.name, size: node.dataset.size });
          return;
        case 'me-access-page': {
          state.meAccessPage = Math.max(1, Number(node.dataset.page) || 1);
          await viewMe(parseRoute(), routeToken);
          return;
        }
        case 'user-create': openCreateUserModal(); return;
        case 'user-reset': openResetPasswordModal(node.dataset.username || ''); return;
        case 'user-disable': confirmDisableUser(node.dataset.username || ''); return;
        case 'user-restore': {
          const row = ((state.usersData || {}).rows || []).find(function (item) { return item.name === (node.dataset.username || ''); }) || {};
          await restoreAccount(node.dataset.username || '', row);
          return;
        }
        case 'user-restore-unused': await restoreUser(node.dataset.username || ''); return;
        case 'user-delete': confirmDeleteUser(node.dataset.username || ''); return;
        case 'user-access': await showUserAccessDrawer(node.dataset.username || ''); return;
        case 'authz-history': await showAuthzHistoryDrawer(node.dataset.name || ''); return;
        case 'authz-restore': {
          try {
            await api('/repos/' + enc(node.dataset.name || '') + '/authz/restore',
              { method: 'POST', body: { id: Number(node.dataset.version) } });
            toast('已恢复到历史版本，立即生效', 'ok');
            closeDrawer(false);
            await onRoute();
          } catch (err) {
            toast(failMessage(err), 'error');
          }
          return;
        }
        case 'handover-detail': {
          const row = document.querySelector('[data-detail="' + node.dataset.id + '"]');
          if (row) {
            row.hidden = !row.hidden;
            node.textContent = row.hidden ? '明细' : '收起';
          }
          return;
        }
        case 'grant-undo': {
          const history = (typeof GRANT !== 'undefined' && GRANT.history) || {};
          const repos = Object.keys(history);
          if (!repos.length) { toast('没有可撤销的批量记录', 'error'); return; }
          setBusy(node, true, '撤销中…');
          let done = 0, failed = 0;
          for (const repo of repos) {
            try {
              await api('/repos/' + enc(repo) + '/authz/restore', { method: 'POST', body: { id: history[repo] } });
              done += 1;
            } catch (err) { failed += 1; }
          }
          GRANT.history = {};
          setBusy(node, false);
          toast('已撤销 ' + done + ' 个仓库的本次批量写入' + (failed ? '，失败 ' + failed + ' 个' : ''), failed ? 'warn' : 'ok', 6000);
          return;
        }
        case 'explain-user': {
          const repoName = node.dataset.name || '';
          openFormModal({
            title: '解释某账户的生效权限',
            subtitle: '逐路径查看规则来源与生效结果',
            submitText: '查询',
            body: '<div class="field"><label class="field-label" for="explain-username">账户</label>' +
              '<input id="explain-username" class="input mono" list="users-dl" placeholder="例如：alice"></div>',
            async onSubmit({ form }) {
              const username = String(form.querySelector('#explain-username').value || '').trim();
              if (!username) throw new Error('请填写账户');
              closeModal(true);
              await showExplainDrawer(repoName, username);
            },
          });
          return;
        }
        case 'group-perms': await showGroupAccessDrawer(node.dataset.group || ''); return;
        case 'group-perm-all': {
          const all = document.querySelectorAll('.group-perm-repo');
          all.forEach(function (input) { input.checked = node.checked; });
          return;
        }
        case 'group-perm-apply': {
          const repos = Array.from(document.querySelectorAll('.group-perm-repo:checked')).map(function (input) { return input.value; });
          if (!repos.length) { toast('请先勾选仓库', 'error'); return; }
          const access = (document.getElementById('group-perm-access') || {}).value || 'r';
          const path = String((document.getElementById('group-perm-path') || {}).value || '/').trim() || '/';
          try {
            const result = await api('/groups/' + enc(node.dataset.group || '') + '/access',
              { method: 'POST', body: { repos: repos, access: access, path: path } });
            toast('已为 ' + (result.applied || []).length + ' 个仓库更新 @' + (node.dataset.group || '') + ' 的权限', 'ok');
            if (result.failed && result.failed.length) toast('失败：' + result.failed.map(function (f) { return f.repo; }).join('、'), 'error');
            await showGroupAccessDrawer(node.dataset.group || '');
          } catch (err) {
            toast(failMessage(err), 'error');
          }
          return;
        }
        case 'commit-diff': await openCommitDiffDrawer(node.dataset.repo || '', Number(node.dataset.rev) || 0); return;
        case 'commit-review-copy': {
          const repoName = node.dataset.repo || '';
          const revision = Number(node.dataset.rev) || 0;
          const link = location.origin + location.pathname +
            '#/commits?repo=' + encodeURIComponent(repoName) + '&rev=' + revision;
          await copyAndToast(link, '已复制评审链接', node);
          return;
        }
        case 'request-create': await openRequestModal({}); return;
        case 'request-apply': await openRequestModal({ repo: node.dataset.name || '', path: node.dataset.path || '/', access: node.dataset.access || 'r' }); return;
        case 'request-mine-filter': {
          const params = new URLSearchParams({ tab: 'mine', mstate: node.dataset.state || 'all' });
          go('#/requests?' + params.toString());
          return;
        }
        case 'request-again': {
          const item = requestById(node.dataset.id || '');
          if (!item) { toast('申请记录已过期，请刷新', 'error'); return; }
          await openRequestModal({ repo: item.repo, path: item.path, access: item.access });
          return;
        }
        case 'request-tab': {
          const params = new URLSearchParams({ tab: node.dataset.tab || 'mine' });
          go('#/requests?' + params.toString());
          return;
        }
        case 'request-batch-approve': openBatchApproveModal(); return;
        case 'request-batch-reject': openBatchRejectModal(); return;
        case 'request-transfer': openTransferModal(node.dataset.id || ''); return;
        case 'request-remind': {
          setBusy(node, true, '催办中…');
          try {
            const result = await api('/requests/' + enc(node.dataset.id || '') + '/remind', { method: 'POST', body: {} });
            toast('已催办，通知了 ' + (result.notified || []).join('、'), 'ok', 5000);
          } catch (err) {
            toast(failMessage(err), 'error');
          } finally {
            setBusy(node, false);
          }
          return;
        }
        case 'request-select-all': {
          const checked = !!node.checked;
          document.querySelectorAll('.req-check').forEach(function (input) { input.checked = checked; });
          const label = document.getElementById('req-selected-count');
          if (label) label.textContent = String(document.querySelectorAll('.req-check:checked').length);
          return;
        }
        case 'request-approve': openApproveModal(node.dataset.id || ''); return;
        case 'request-reject': openRejectModal(node.dataset.id || ''); return;
        case 'request-withdraw': {
          await api('/requests/' + enc(node.dataset.id || '') + '/revoke', { method: 'POST', body: {} }).then(function () {
            toast('已撤回申请', 'ok');
          }).catch(function (err) { toast(failMessage(err), 'error'); });
          const route = parseRoute();
          await viewRequests(route, routeToken);
          return;
        }
        case 'request-revoke': {
          await api('/requests/' + enc(node.dataset.id || '') + '/revoke', { method: 'POST', body: { reason: '管理员撤销' } })
            .then(function () { toast('已撤销权限', 'ok'); })
            .catch(function (err) { toast(failMessage(err), 'error'); });
          const route = parseRoute();
          await viewRequests(route, routeToken);
          return;
        }
        case 'notice-open': await openNoticeDrawer(); return;
        case 'notice-view-all': closeDrawer(false); go('#/notices'); return;
        case 'notice-filter': go('#/notices?state=' + encodeURIComponent(node.dataset.state || 'all')); return;
        case 'notice-mark': {
          const res = await api('/me/notices/read', { method: 'POST', body: { id: node.dataset.id } });
          state.me.unread_notices = Number(res.unread || 0); updateNoticeBadge();
          await viewNotices(parseRoute(), routeToken);
          return;
        }
        case 'notice-delete': {
          const res = await api('/me/notices/' + enc(node.dataset.id || ''), { method: 'DELETE' });
          state.me.unread_notices = Number(res.unread || 0); updateNoticeBadge();
          await viewNotices(parseRoute(), routeToken);
          return;
        }
        case 'notice-prefs': openNoticePrefs(); return;
        case 'notice-select-all': {
          const boxes = Array.from(document.querySelectorAll('.notice-check'));
          const all = document.getElementById('notice-check-all');
          const check = !(all && all.checked);
          boxes.forEach(function (box) { box.checked = check; });
          if (all) all.checked = check;
          return;
        }
        case 'notice-mark-selected': {
          const ids = Array.from(document.querySelectorAll('.notice-check'))
            .filter(function (box) { return box.checked; })
            .map(function (box) { return box.dataset.id; });
          if (!ids.length) { toast('请先选择通知', 'error'); return; }
          await api('/me/notices/bulk', { method: 'POST', body: { ids: ids, action: 'read' } });
          state.lastNoticeBatch = ids;
          toast('已标记 ' + ids.length + ' 条为已读', 'success');
          await viewNotices(parseRoute(), routeToken);
          return;
        }
        case 'notice-undo-read': {
          const ids = state.lastNoticeBatch || [];
          if (!ids.length) return;
          await api('/me/notices/bulk', { method: 'POST', body: { ids: ids, action: 'unread' } });
          state.lastNoticeBatch = [];
          toast('已撤销上次批量已读', 'ok');
          await viewNotices(parseRoute(), routeToken);
          return;
        }
        case 'notice-clear-read': {
          if (!window.confirm('清空所有已读通知？该操作不可恢复。')) return;
          const res = await api('/me/notices/read', { method: 'DELETE' });
          toast('已清空 ' + (res.removed || 0) + ' 条已读通知', 'ok');
          state.me.unread_notices = Number(res.unread || 0); updateNoticeBadge();
          await viewNotices(parseRoute(), routeToken);
          return;
        }
        case 'notice-read-all': {
          const res = await api('/me/notices/read', { method: 'POST', body: {} }).catch(function () { return {}; });
          state.me.unread_notices = Number(res.unread || 0);
          updateNoticeBadge();
          closeDrawer(false);
          if (parseRoute().name === 'notices') await viewNotices(parseRoute(), routeToken);
          return;
        }
        case 'group-create': openGroupModal(null); return;
        case 'group-edit': {
          const group = (state.groupsData || []).find(function (item) { return item.name === node.dataset.group; });
          openGroupModal(group || null);
          return;
        }
        case 'group-impact': openGroupImpact(node.dataset.group || ''); return;
        case 'group-delete': confirmDeleteGroup(node.dataset.group || ''); return;
        case 'missing-group-create': await createMissingGroups(node.dataset.groups || '[]'); return;
        case 'user-import': openUserImportModal(); return;
        case 'user-batch-disable': openBatchDisableModal(); return;
        case 'user-attr': {
          const row = ((state.usersData || {}).rows || []).find(function (item) { return item.name === (node.dataset.username || ''); }) || {};
          openAccountMetaModal(node.dataset.username || '', row);
          return;
        }
        case 'user-offboard':
          await openOffboardDrawer(node.dataset.username || '');
          return;
        case 'user-inherit':
          await openInheritModal(node.dataset.username || '');
          return;
        case 'access-simulate': openAccessSimulator(); return;
        case 'repo-subscribe': await openRepoSubscribeModal(node.dataset.name || ''); return;
        case 'repo-quota-edit': await repoQuotaEditModal(node.dataset.name || ''); return;
        case 'repo-template-drift': openTemplateDrift(node.dataset.name || ''); return;
        case 'user-batch-offboard': openBatchOffboard(); return;
        case 'user-handover': await openHandoverWizard(node.dataset.username || ''); return;
        case 'user-sessions': {
          const username = node.dataset.username || '';
          openFormModal({
            title: '踢出全部会话',
            subtitle: '立即让 ' + username + ' 在所有设备上的控制台会话失效',
            submitText: '确认踢出',
            body: '<div class="callout callout-warn">' + ico('shield') +
              '<div><strong>该操作会递增账户的认证代次</strong><p>目标账户需要在浏览器重新进行 Basic 认证；' +
              'SVN 客户端不受影响。操作会写入审计。</p></div></div>',
            onSubmit: async function () {
              const result = await api('/accounts/' + enc(username) + '/sessions/revoke',
                { method: 'POST', body: {} });
              toast('已踢出 ' + username + ' 的全部会话（epoch ' + (result.epoch || '') + '）', 'success');
              closeModal(true);
              onRoute();
            },
          });
          return;
        }
        case 'sub-remove': {
          await api('/me/subscriptions', { method: 'PUT', body: {
            repo: node.dataset.repo || '', path: node.dataset.path || '/', enabled: false } });
          toast('已取消订阅', 'ok');
          await loadMySubscriptions();
          return;
        }
        case 'reminder-settings-edit': {
          const data = await api('/settings/reminders');
          const settings = data.settings || {};
          openFormModal({
            title: '到期提醒设置',
            submitText: '保存',
            body:
              '<div class="field"><label class="field-label">个人中心展示窗口（天）</label>' +
                '<input id="reminder-window" class="input" type="number" min="1" max="180" value="' +
                esc(settings.window || 30) + '"></div>' +
              '<label class="check"><input type="checkbox" id="reminder-t7"' +
                (settings.t7 ? ' checked' : '') + '> 启用 T-7 站内提醒</label>' +
              '<label class="check"><input type="checkbox" id="reminder-t1"' +
                (settings.t1 ? ' checked' : '') + '> 启用 T-1 站内提醒</label>',
            onSubmit: async function (ctx) {
              const form = ctx.form;
              await api('/settings/reminders', { method: 'PUT', body: {
                window: Number((form.querySelector('#reminder-window') || {}).value || 30),
                t7: !!((form.querySelector('#reminder-t7') || {}).checked),
                t1: !!((form.querySelector('#reminder-t1') || {}).checked),
              } });
              toast('到期提醒设置已保存', 'success');
              closeModal(true);
              onRoute();
            },
          });
          return;
        }
        case 'webhook-create': {
          openFormModal({
            title: '新建告警 Webhook',
            submitText: '保存',
            body:
              '<div class="field"><label class="field-label">名称 *</label>' +
                '<input id="webhook-name" class="input" maxlength="60" placeholder="如 运维群机器人"></div>' +
              '<div class="field"><label class="field-label">URL *</label>' +
                '<input id="webhook-url" class="input mono" placeholder="https://example.com/hook"></div>' +
              '<div class="field"><label class="field-label">事件类型</label>' +
                '<select id="webhook-event" class="input"><option value="warning">warning</option>' +
                '<option value="danger">danger</option><option value="all">all</option></select></div>',
            onSubmit: async function (ctx) {
              const form = ctx.form;
              await api('/webhooks', { method: 'POST', body: {
                name: String((form.querySelector('#webhook-name') || {}).value || '').trim(),
                url: String((form.querySelector('#webhook-url') || {}).value || '').trim(),
                event_type: String((form.querySelector('#webhook-event') || {}).value || 'warning'),
              } });
              toast('Webhook 已保存', 'success');
              closeModal(true);
              onRoute();
            },
          });
          return;
        }
        case 'webhook-delete': {
          if (!window.confirm('删除该 Webhook？')) return;
          await api('/webhooks/' + encodeURIComponent(node.dataset.id || ''), { method: 'DELETE' });
          toast('Webhook 已删除', 'ok');
          onRoute();
          return;
        }
        case 'api-token-create': {
          openFormModal({
            title: '新建只读 API Token',
            subtitle: '只能 GET/HEAD；创建后完整 token 只显示一次',
            submitText: '生成 Token',
            body: '<div class="field"><label class="field-label" for="api-token-name">名称 *</label>' +
              '<input id="api-token-name" class="input" placeholder="如 报表脚本" maxlength="60"></div>',
            onSubmit: async function (ctx) {
              const name = String((ctx.form.querySelector('#api-token-name') || {}).value || '').trim();
              if (!name) throw new Error('请填写 token 名称');
              const result = await api('/tokens', { method: 'POST', body: { name: name } });
              openFormModal({
                title: 'Token 已创建（只显示一次）',
                submitText: '我已保存',
                body: '<p class="small">请复制保存，关闭后无法再次查看：</p>' +
                  '<textarea class="code-editor" rows="2" readonly id="api-token-value">' +
                  esc(result.token) + '</textarea>',
                onSubmit: async function () { closeModal(true); onRoute(); },
              });
            },
          });
          return;
        }
        case 'api-token-revoke': {
          if (!window.confirm('撤销后使用该 token 的脚本会立即失效，继续？')) return;
          await api('/tokens/' + encodeURIComponent(node.dataset.id || ''), { method: 'DELETE' });
          toast('Token 已撤销', 'ok');
          onRoute();
          return;
        }
        case 'audit-schedule-edit': {
          const scheduleData = await api('/reports/audit-schedule');
          const settings = scheduleData.settings || {};
          openFormModal({
            title: '审计报表定时导出',
            submitText: '保存设置',
            body:
              '<label class="check"><input type="checkbox" id="audit-schedule-enabled"' +
                (settings.enabled ? ' checked' : '') + '> 开启每日自动导出</label>' +
              '<div class="form-grid" style="margin-top:2px">' +
                '<div class="field"><label class="field-label">每天几点（0-23）</label>' +
                  '<input id="audit-schedule-hour" class="input" type="number" min="0" max="23" value="' +
                  esc(settings.hour === undefined ? 2 : settings.hour) + '"></div>' +
                '<div class="field"><label class="field-label">最近天数（1-365）</label>' +
                  '<input id="audit-schedule-days" class="input" type="number" min="1" max="365" value="' +
                  esc(settings.days || 30) + '"></div></div>',
            onSubmit: async function (ctx) {
              const form = ctx.form;
              await api('/reports/audit-schedule', { method: 'PUT', body: {
                enabled: !!((form.querySelector('#audit-schedule-enabled') || {}).checked),
                hour: Number((form.querySelector('#audit-schedule-hour') || {}).value),
                days: Number((form.querySelector('#audit-schedule-days') || {}).value),
              } });
              toast('审计报表设置已保存', 'success');
              closeModal(true);
              onRoute();
            },
          });
          return;
        }
        case 'audit-schedule-run': {
          setBusy(node, true, '正在生成…');
          try {
            const result = await api('/reports/audit-schedule/run-now', { method: 'POST', body: {} });
            toast('已生成 ' + (result.file || '审计报表'), 'success');
            onRoute();
          } finally { setBusy(node, false); }
          return;
        }
        case 'audit-verify-chain': {
          const result = await api('/audit/verify');
          const chain = result.chain || {};
          openFormModal({
            title: '审计链完整性校验',
            subtitle: '逐条校验审计哈希链，确认复核/交接/授权记录未被篡改',
            submitText: '关闭',
            body: (chain.ok
              ? '<div class="callout callout-ok"><strong>校验通过</strong><p class="small">共 ' +
                esc(chain.total || 0) + ' 条链式记录（旧记录起点 id ' +
                esc((chain.legacy_before || 0) + 1) + '）</p></div>'
              : '<div class="callout callout-danger"><strong>哈希链异常</strong><p class="small">首个断点 id ' +
                esc(chain.broken_at || '?') + '</p></div>'),
            async onSubmit() { closeModal(true); },
          });
          return;
        }
        case 'me-timeline-more': await loadPermissionTimeline(Number(node.dataset.offset || 0), true); return;
        case 'me-commits-days': {
          state.meCommitsDays = Number(node.dataset.days) || 30;
          await viewMe(parseRoute(), routeToken);
          return;
        }
        case 'me-access-filter': {
          state.meAccessFilter = node.dataset.filter || 'all';
          state.meAccessPage = 1;
          await viewMe(parseRoute(), routeToken);
          return;
        }
        case 'me-access-copy': {
          const rows = state.meAccessRows || [];
          const text = rows.map(function (row) {
            return row.repo + '\t' + (row.path || '/') + '\t' +
              (row.access === 'readwrite' ? '读写' : row.access === 'read' ? '只读' : row.access);
          }).join('\n');
          await copyAndToast(text, '已复制权限清单', node);
          return;
        }
        case 'handover-pending-approve': {
          if (!window.confirm('批准并执行这次交接？会立即转移全部权限并（可能）停用源账户。')) return;
          const result = await api('/handovers/pending/' + encodeURIComponent(node.dataset.id || '') + '/approve', { method: 'POST', body: {} });
          const s = result.summary || {};
          toast('已批准并执行：' + ((s.rules || []).filter(function (r) { return r.ok; }).length) + ' 条权限', 'success');
          await viewHandovers(parseRoute(), routeToken);
          return;
        }
        case 'handover-pending-reject': {
          if (!window.confirm('拒绝这次交接复核？不会修改任何权限。')) return;
          await api('/handovers/pending/' + encodeURIComponent(node.dataset.id || '') + '/reject', { method: 'POST', body: {} });
          toast('已拒绝该交接', 'ok');
          await viewHandovers(parseRoute(), routeToken);
          return;
        }
        case 'handover-rollback': {
          setBusy(node, true, '回滚中…');
          try {
            const result = await api('/handovers/' + enc(node.dataset.id || '') + '/rollback', { method: 'POST', body: {} });
            toast('已回滚：恢复 ' + (result.restored || 0) + ' 条规则' + (result.failed ? '，失败 ' + result.failed : ''), 'ok', 6000);
            if (parseRoute().name === 'handovers') {
              const route = parseRoute();
              await viewHandovers(route, routeToken);
            }
          } catch (err) {
            toast(failMessage(err), 'error');
          } finally {
            setBusy(node, false);
          }
          return;
        }
        case 'hook-install': {
          const repoName = node.dataset.repo || '';
          setBusy(node, true, '安装中…');
          try {
            const res = await api('/system/hooks/install', { method: 'POST', body: { repo: repoName } });
            const failed = (res.results || []).filter(function (item) { return (item.returncode || 0) !== 0; }).length;
            toast(failed ? ('已尝试安装 ' + repoName + '，失败 ' + failed + ' 个脚本') : ('已补装/升级：' + repoName),
              failed ? 'error' : 'ok', 5000);
            if (parseRoute().name === 'system') await viewSystem(routeToken);
          } catch (err) {
            toast(failMessage(err), 'error');
          } finally {
            setBusy(node, false);
          }
          return;
        }
        case 'hook-install-all': {
          if (!window.confirm('将对全部仓库执行钩子补齐/升级（幂等，内容相同会跳过）。继续？')) return;
          setBusy(node, true, '批量安装中…');
          try {
            const res = await api('/system/hooks/install-all', { method: 'POST', body: {} });
            const after = res.after || {};
            toast('批量完成：健康 ' + (after.ok || 0) + ' / 待升级 ' + (after.outdated || 0) +
              ' / 缺失 ' + (after.missing || 0), (after.missing || after.outdated) ? 'warn' : 'ok', 7000);
            if (parseRoute().name === 'system') await viewSystem(routeToken);
          } catch (err) {
            toast(failMessage(err), 'error', 8000);
          } finally {
            setBusy(node, false);
          }
          return;
        }
        case 'offboard-submit':
          await submitOffboard(node.dataset.username || '', node);
          return;
        case 'user-display-edit': {
          const row = (state.usersData && state.usersData.rows || []).find(function (item) { return item.name === node.dataset.username; });
          const isSelf = String(node.dataset.username).toLowerCase() === String(state.me.user || '').toLowerCase();
          const current = row ? row.display_name : (isSelf ? state.me.display_name : '');
          openDisplayNameModal(node.dataset.username || '', current, isSelf);
          return;
        }
        case 'grant-add': addGrantRow(); return;
        case 'grant-del': {
          const row = node.closest('.grant-row');
          const container = row ? row.parentElement : null;
          if (row) row.remove();
          if (container && !container.querySelector('.grant-row')) addGrantRow();
          return;
        }
        case 'user-search-clear': {
          const input = document.getElementById('users-search');
          if (input) input.value = '';
          renderUsers('');
          replaceHash(hashFor('users', {}));
          return;
        }
        case 'drawer-goto-repo': closeDrawer(false); go('#/repos/' + encodeURIComponent(name)); return;
        case 'admin-add': await openAddAdminModal(); return;
        case 'admin-remove': confirmRemoveAdmin(node.dataset.username || ''); return;
        case 'admin-note-edit': openAdminNoteModal(node.dataset.username || ''); return;
        case 'admin-search-clear': {
          const input = document.getElementById('admins-search');
          if (input) input.value = '';
          renderAdmins('');
          replaceHash(hashFor('admins', {}));
          return;
        }
        case 'audit-export': {
          const params = new URLSearchParams();
          ['actor', 'action', 'result', 'from', 'to', 'q'].forEach(function (key) {
            const input = document.getElementById('audit-' + key);
            const value = input ? String(input.value || '').trim() : '';
            if (value) params.set(key, value);
          });
          window.location.href = API_ROOT + '/audit/export' + (params.toString() ? '?' + params.toString() : '');
          return;
        }
        case 'audit-result-quick': {
          const select = document.getElementById('audit-result');
          if (select) select.value = node.dataset.result || '';
          const form = document.getElementById('audit-filter-form');
          const submit = form && form.querySelector('button[type=submit]');
          if (submit) submit.click();
          return;
        }
        case 'audit-range': {
          const days = Number(node.dataset.days || 0);
          const to = new Date();
          const from = new Date();
          if (days > 0) from.setDate(from.getDate() - (days - 1));
          const iso = function (date) { return date.toISOString().slice(0, 10); };
          const fromInput = document.getElementById('audit-from');
          const toInput = document.getElementById('audit-to');
          if (fromInput) fromInput.value = iso(from);
          if (toInput) toInput.value = iso(to);
          const form = document.getElementById('audit-filter-form');
          const submit = form && form.querySelector('button[type=submit]');
          if (submit) submit.click();
          return;
        }
        case 'audit-reset': resetAuditFilters(); return;
        case 'audit-page': gotoAuditPage(Number(node.dataset.page) || 1); return;
        case 'search-recent': {
          const input = document.getElementById('global-search');
          const query = node.dataset.q || '';
          if (input) input.value = query;
          if (query) await runGlobalSearch(query);
          return;
        }
        case 'search-panel-pick': await pickSearchRow(node); return;
        case 'search-deep': {
          const query = String(state.globalSearch.query || (document.getElementById('global-search') || {}).value || '').trim();
          if (query) await runGlobalSearch(query, true);
          return;
        }
        case 'search-all': {
          const input = document.getElementById('global-search');
          const query = input ? input.value.trim() : '';
          closeSearchPanel(true);
          if (query) go('#/search?q=' + encodeURIComponent(query));
          return;
        }
        case 'search-open-repo': go('#/repos/' + encodeURIComponent(name)); return;
        case 'search-copy-path': await copyAndToast(svnPath(node.dataset.repo || '', node.dataset.path || '/'), '已复制 SVN 路径', node); return;
        default: return;
      }
    } catch (err) {
      toast(failMessage(err), 'error');
    }
  }

  function applyLifecycleFilters() {
    const flagEl = document.getElementById('lifecycle-flag');
    const bucketEl = document.getElementById('lifecycle-bucket');
    if (!flagEl && !bucketEl) return;
    const flag = flagEl ? flagEl.value : '';
    const bucket = bucketEl ? bucketEl.value : '';
    const params = {};
    if (flag) params.flag = flag;
    if (bucket) params.bucket = bucket;
    replaceHash(hashFor('lifecycle', params));
    // 本地筛选：数据已整表加载，切换下拉时只隐藏/显示行，不重新请求、不重建页面，
    // 避免整页变成 loading 骨架造成的“刷新”错觉，也保留当前滚动位置。
    const rows = Array.from(document.querySelectorAll('#view table.data tbody tr[data-bucket],#view table.data tbody tr[data-flags]'));
    let visible = 0;
    rows.forEach(function (row) {
      const flags = String(row.dataset.flags || '').split(',').filter(Boolean);
      const okFlag = !flag || flags.indexOf(flag) >= 0;
      const okBucket = !bucket || String(row.dataset.bucket || '') === bucket;
      const show = okFlag && okBucket;
      row.hidden = !show;
      if (show) visible += 1;
    });
    const total = rows.length;
    const count = document.getElementById('lifecycle-count');
    if (count) count.textContent = '显示 ' + visible + ' / ' + total + ' 个账户';
    const empty = document.getElementById('lifecycle-empty-row');
    if (empty) empty.hidden = visible !== 0;
  }

  function onDocumentChange(event) {
    const node = event.target.closest('[data-act]');
    if (!node) return;
    const action = node.dataset.act;
    if (action === 'lifecycle-filter') {
      applyLifecycleFilters();
      return;
    }
    if (action === 'repo-size') {
      const view = state.reposList;
      if (!view) return;
      const size = clampInt(node.value, 1, 200, 20);
      view.size = PAGE_SIZES.indexOf(size) === -1 ? 20 : size;
      view.page = 1;
      replaceHash(reposHash(view));
      refreshReposList();
      return;
    }
    if (action === 'admin-role') {
      handleAdminRoleChange(node);
    }
  }

  async function onDocumentSubmit(event) {
    if (event.defaultPrevented) return;
    const form = event.target;
    if (!form || form.tagName !== 'FORM') return;
    if (form.id === 'file-search-form' || form.id === 'repo-search-form') {
      // 这两个表单由 SPA 接管；不 preventDefault 会走浏览器默认 GET，整页刷新且关键字丢失。
      event.preventDefault();
      const isFile = form.id === 'file-search-form';
      const input = document.getElementById(isFile ? 'file-search-input' : 'repo-search-input');
      const query = input ? input.value.trim() : '';
      if (!query) { if (input) input.focus(); return; }
      let hash = '#/search?q=' + encodeURIComponent(query) + '&tab=' + (isFile ? 'files' : 'repos');
      if (isFile) {
        const extEl = document.getElementById('file-search-ext');
        const repoEl = document.getElementById('file-search-repo');
        const ext = extEl ? extEl.value.trim() : '';
        const repo = repoEl ? repoEl.value.trim() : '';
        if (ext) hash += '&ext=' + encodeURIComponent(ext);
        if (repo) hash += '&repo=' + encodeURIComponent(repo);
      }
      go(hash);
      return;
    }
    if (form.id === 'page-search-form') {
      event.preventDefault();
      const input = document.getElementById('page-search-input');
      const query = input ? input.value.trim() : '';
      if (!query) {
        if (input) input.focus();
        return;
      }
      go('#/search?q=' + encodeURIComponent(query));
      return;
    }
    if (form.id === 'audit-filter-form') {
      event.preventDefault();
      applyAuditFilters(form);
      return;
    }
    if (form.id === 'audit-filter') {
      event.preventDefault();
      applyAccessAuditFilters();
    }
  }

  function onDocumentKeydown(event) {
    const key = event.key;
    const palette = document.getElementById('palette-root');
    if ((event.ctrlKey || event.metaKey) && !event.altKey && (key === 'k' || key === 'K')) {
      event.preventDefault();
      if (palette && !palette.hidden) closePalette();
      else openPalette();
      return;
    }
    if (palette && !palette.hidden) {
      if (key === 'Escape') { event.preventDefault(); closePalette(); return; }
      if (key === 'ArrowDown') { event.preventDefault(); movePalette(1); return; }
      if (key === 'ArrowUp') { event.preventDefault(); movePalette(-1); return; }
      if (key === 'Enter') { event.preventDefault(); activatePalette(state.palette.active); return; }
    }
    const searchInput = document.getElementById('global-search');
    const searchPanel = document.getElementById('search-panel');
    if (searchPanel && !searchPanel.hidden && document.activeElement === searchInput) {
      if (key === 'ArrowDown') { event.preventDefault(); moveSearchActive(1); return; }
      if (key === 'ArrowUp') { event.preventDefault(); moveSearchActive(-1); return; }
      if (key === 'Enter' && state.globalSearch.active >= 0) {
        event.preventDefault();
        const rows = searchPanelRows();
        pickSearchRow(rows[state.globalSearch.active]);
        return;
      }
      if (key === 'Escape') { event.preventDefault(); closeSearchPanel(); return; }
    }
    const focusedTab = event.target && event.target.closest ? event.target.closest('.repo-tab') : null;
    if (focusedTab && ['ArrowLeft', 'ArrowRight', 'Home', 'End'].indexOf(key) !== -1) {
      const tabs = $$('.repo-tab');
      const index = tabs.indexOf(focusedTab);
      let next = index;
      if (key === 'ArrowRight') next = (index + 1) % tabs.length;
      if (key === 'ArrowLeft') next = (index - 1 + tabs.length) % tabs.length;
      if (key === 'Home') next = 0;
      if (key === 'End') next = tabs.length - 1;
      if (next !== index) {
        event.preventDefault();
        tabs[next].focus();
        switchRepoTab(tabs[next].dataset.tab);
      }
      return;
    }
    // C5：可聚焦列表行（仓库表行 / 提交行）用 Enter/Space 触发与鼠标点击相同的动作。
    // 只有行本身持有焦点时才处理，焦点在行内按钮上时不重复触发（按钮自己响应键盘）。
    const focusRow = event.target && event.target.closest
      ? event.target.closest('tr[tabindex="0"]') : null;
    if (focusRow && event.target === focusRow && (key === 'Enter' || key === ' ')) {
      event.preventDefault();
      focusRow.click();
      return;
    }
    if (key !== 'Escape') return;
    const modal = document.getElementById('modal-root');
    if (modal && !modal.hidden) { closeModal(); return; }
    const drawer = document.getElementById('drawer-root');
    if (drawer && !drawer.hidden) { closeDrawer(true); return; }
    if (state.globalSearch.open) { closeSearchPanel(); return; }
    if (state.repoPreview) { closeRepoPreview(); return; }
    // Esc 关闭已展开的提交详情（变更文件清单），优先于收侧栏
    const commitRow = event.target && event.target.closest ? event.target.closest('.commit-row') : null;
    if (commitRow && commitRow.dataset) {
      const detail = document.querySelector('.commit-detail[data-for="' + commitRow.dataset.index + '"]');
      if (detail && !detail.hidden) {
        detail.hidden = true;
        commitRow.setAttribute('aria-expanded', 'false');
        return;
      }
    }
    document.body.classList.remove('nav-open');
  }

  /* ======================================================================
   * 区块 25：启动
   * ==================================================================== */
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
