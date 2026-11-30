# vsadmin

**VisualSVN Server 的 Web 管理台**——把 VisualSVN 原生只读的 `/!/` 页面换成一套完整控制台：仓库、权限、账户、审计、备份，全部继承 VisualSVN 的用户体系，不另建账号。

<p>
  <img alt="status" src="https://img.shields.io/badge/status-半成品%20%C2%B7%20不再维护-orange">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-blue">
  <img alt="version" src="https://img.shields.io/badge/version-0.1.1-informational">
  <img alt="python" src="https://img.shields.io/badge/python-3.12-3776AB?logo=python&logoColor=white">
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows%20%7C%20VisualSVN%204.x-0078D4">
</p>

> **这是一个半成品。** 功能可用，但没有产品化收尾，作者已停止维护，**不提供任何技术支持**（Issue、邮件、群聊都不会回复）。它的价值在于「一份能跑、结构清楚的底子」：fork 下来，把需求和本文档末尾的提示词一起丢给 AI，按自己的环境改就行。

## 截图

| 概览 | 仓库文件 |
| --- | --- |
| ![概览](docs/screenshots/01-overview.png) | ![仓库文件](docs/screenshots/02-repo-files.png) |
| **仓库权限** | **账户** |
| ![权限](docs/screenshots/03-permissions.png) | ![账户](docs/screenshots/04-accounts.png) |

截图来自本仓库自带的演示实例（`tools/dev-run.ps1` + 4 个示例仓库），不是任何客户环境。

## 它解决什么问题

VisualSVN Server 稳定省心，但 Web 端只有「浏览仓库」：改权限要远程桌面进 Manager，查提交要靠 `svnlook` 手敲，账户交接与审计留痕全靠人。vsadmin 把这些搬到浏览器里，并且**不复制一份权限数据**——它读写的仍是 VisualSVN 自己的 `VisualSVN-SvnAuthz.ini`、`htpasswd`、`groups.conf`，所以客户端行为与页面展示永远一致。

```mermaid
flowchart LR
  U[浏览器] -->|Basic| A[Apache / VisualSVN]
  A -->|/!/| S[NativeShell SPA]
  A -->|/!/api 反向代理| C[Flask + waitress :8099]
  C --> D[(admin.db)]
  C -->|读写| E[htpasswd / groups.conf]
  C -->|读写| F[各仓 conf/VisualSVN-SvnAuthz.ini]
  A -->|SVN 协议| R[(仓库)]
```

## 功能

| 模块 | 能力 |
| --- | --- |
| 概览 | 仓库规模、活跃度、存储趋势、最近提交、系统健康 |
| 仓库 | 创建/复制/删除/回收站、模板库、配额、标签、README 渲染、文件浏览与预览（代码高亮、图片、PDF、DOCX、XLSX、ZIP） |
| 权限 | 目录树级授权矩阵、组授权、批量授权、生效权限推演、变更预览 diff、高风险操作二次确认 |
| 账户 | 建号/改密/停用/交接、组成员、生命周期与到期提醒、会话吊销、API Token |
| 审计与运维 | 全量审计日志、审批流、备份策略与演练、日志重写、回收站、容量巡检 |
| 集成 | 预提交钩子、提交信息规范检查、Webhook 通知、全局搜索、命令面板 |

### 开源版移除了什么

公司内部工作流强绑定的几个页面**未随本仓库发布**，入口、路由与对应 API 均已删除（直接访问返回 404）：

- 提交规范 / 提交卫生 / 质量周报 / 质量判定设置（内部评分规则与 LLM 判定）
- 产品资料完整性、交付就绪度（内部 7 类文档规则）
- 生产导入（内部导入流程）

保留在代码里的通用能力足够支撑二次开发；被移除的部分在私有版本里，不属于开源范围。

## 快速开始

**环境**：Windows + VisualSVN Server 4.x（Standard 免费版即可）+ Python 3.12。

### 从源码跑一个演示实例

```powershell
# 不需要 VisualSVN，也不需要管理员权限：
# 用任意 Subversion 发行版（TortoiseSVN 自带）驱动一个本地实例
$env:VSVSN_REPOS_ROOT = 'D:\demo\repos'      # 放 htpasswd、groups.conf、示例仓库
$env:VSVSN_ADMIN_DATA = 'D:\demo\data'
$env:VSVSN_DIRECT_MODE = '1'
$env:VSVSN_ADMIN_PORT = '8100'
$env:VSVSN_SVNADMIN  = 'C:\Program Files\TortoiseSVN\bin\svnadmin.exe'
$env:VSVSN_SVNLOOK   = 'C:\Program Files\TortoiseSVN\bin\svnlook.exe'
$env:VSVSN_SVN       = 'C:\Program Files\TortoiseSVN\bin\svn.exe'
python backend\run.py
# 打开 http://127.0.0.1:8100/ ，首次登录账号见数据目录下的 bootstrap.json
```

### 装到 VisualSVN 上

管理员 PowerShell：

```powershell
powershell -ExecutionPolicy Bypass -File deploy\install.ps1 `
  -SuperAdmin <你的账号> `
  -TemplateDirs "D:\模板仓库" `
  -ReposRoot   "D:\SVNRepo" `
  -DataDir     "D:\VSAdminData" `
  -BackupRoot  "D:\VSAdminBackup" `
  -NativeShell

powershell -ExecutionPolicy Bypass -File deploy\verify-install.ps1 `
  -DataDir "D:\VSAdminData" -User <账号> -Password <口令>
```

安装器会备份 VisualSVN 的 WebUI 与 `httpd.conf`，只改 `/!/` 相关配置；`admin.db` 在数据目录，安装/升级不重建，并校验关键业务表行数，减少即中止。

## 配置

| 变量 | 作用 | 默认 |
| --- | --- | --- |
| `VSVSN_ADMIN_DATA` | 数据目录（`admin.db`、token、回收站、日志） | `C:\ProgramData\VisualSVN Server\admin` |
| `VSVSN_REPOS_ROOT` | 仓库根（含 `htpasswd`、`groups.conf`） | 从 `httpd.conf` 的 `SVNParentPath` 推导 |
| `VSVSN_TEMPLATE_DIRS` | 建库模板目录（`;` 分隔） | 空 |
| `VSVSN_ADMIN_HOST` / `VSVSN_ADMIN_PORT` | 控制台监听地址 | `127.0.0.1` / `8099` |
| `VSVSN_DIRECT_MODE` | `1` 表示绕过 Apache 直连（仅调试） | 未设置 |
| `VSVSN_INDEX_INTERVAL` | 索引扫描周期（秒） | `60` |
| `VSVSN_SVNADMIN` / `VSVSN_SVNLOOK` / `VSVSN_SVN` / `VSVSN_OPENSSL` | Subversion 工具路径 | VisualSVN 的 `bin` |

仓库 URL 前缀不写死：控制台从 `httpd.conf` 中含 `SVNParentPath` 的 `<Location>` 推导，`/` 与 `/svn` 都能工作。

## 按自己的需求改（给 AI 的提示词）

> 项目在 `<路径>`，先读 `AGENTS.md` 与 `docs/API.md`。
> 需求：`<一句话目标>`。
> 约束：后端只动 `backend/` 下模块；前端只改 `webui/admin/static/app.js` 对应视图；不要引入 npm/构建步骤；每个新接口在 `tests/` 加最小回归测试；不要动 `deploy/install.ps1` 的备份逻辑。
> 改完跑 python tests\run_offline.py（63 项离线回归）。

| 想做什么 | 从哪下手 |
| --- | --- |
| 换品牌/文案 | `webui/admin/index.html`、`static/app.js` 的导航表 |
| 加页面 | `app.js` 的 `parseRoute` 路由表 + 一个 `viewXxx()`；后端加一组 `/admin/api/...` |
| 换权限存储 | `backend/vs.py` 的 `read_authz/write_authz` 与 `permission_engine.py`，两处同步 |
| 接 SSO | `app.py` 的 `current_user()` 与 Apache 注入头 |
| 去掉功能 | 删 `app.py` 路由区块 + `app.js` 视图 + `tests/` 对应测试 + 导航表条目 |

## 测试

```powershell
python tests\run_offline.py      # 63 项离线回归，不需要 VisualSVN
```n
完整的发布门槛（真实安装、浏览器验收、模拟生产）依赖内部部署环境，未随开源版发布。

## 已知限制

- 只支持 Basic 认证（VisualSVN 的承载方式），不支持表单登录。
- NativeShell 下「切换账号/退出登录」会触发 Basic 重认证，部分浏览器会重新弹窗。
- 目录树权限推演对超大仓（数万节点）有限流保护。
- 只测过 Windows；Linux 需要自己改 `deploy/`。

## 目录

```
backend/        Flask API、索引、SVN 封装、权限引擎
webui/admin/    SPA（零构建：index.html + static/app.js + styles.css）
deploy/         安装、升级、打包、校验脚本
tests/          单元/回归/冒烟与夹具
tools/          日常脚本
docs/           截图、API 与专题文档
.agents/        给 AI 用的上下文/规则/技能（删掉不影响运行）
```

## 许可与商标

以 [MIT](LICENSE) 许可发布，按「现状」提供，不附带任何担保。

VisualSVN Server 是 VisualSVN Software Ltd. 的商业产品，本项目与其无隶属关系，**不包含也不分发 VisualSVN 的任何二进制或前端资源**；安装时需要你自行拥有合法授权的 VisualSVN Server。

---

## English

**vsadmin** is a web management console for [VisualSVN Server](https://www.visualsvn.com/). It replaces the read-only `/!/` WebUI with a SPA covering repositories, path-level permissions, accounts and groups, audit, and backups — reusing VisualSVN's own `htpasswd`, `groups.conf`, and per-repository `VisualSVN-SvnAuthz.ini` as the single source of truth.

**This is a half-finished project, published as-is, and no longer maintained. There is no support of any kind** (issues, emails and messages are not answered). Fork it, hand it to an AI together with the prompt template above, and adapt it to your environment.

- Backend: Flask + waitress on `127.0.0.1:8099`; SQLite stores console-local data only.
- Frontend: zero-build SPA served through Apache as `/!/`, API reverse-proxied to `/!/api`.
- Deploy: PowerShell installer that patches VisualSVN's `httpd.conf`, preserves `admin.db`, and can roll back.
- Some internal-workflow pages (commit-quality scoring, document completeness, delivery readiness, production import) are not part of this repository.

License: MIT, no warranty. VisualSVN Server is a commercial product of VisualSVN Software Ltd.; this project is unofficial and bundles none of its binaries or assets.
