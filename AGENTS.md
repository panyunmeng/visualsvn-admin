# AGENTS.md — 给 AI 协作者的项目说明

这是 vsadmin 的入口说明：一个用 Flask + 原生 JS 写的 VisualSVN Server 管理台。本文件面向人类
维护者与 AI 代理，说明代码在哪、改之前要守什么、以及怎样按自己的需求扩展。

> 本项目按「半成品」发布：功能可用但不再维护，不提供技术支持。请 fork 后自行用 AI 改造。

## 一分钟了解

| 层 | 位置 | 说明 |
| --- | --- | --- |
| 控制台 API | `backend/app.py` | Flask 应用，全部 `/admin/api/*` 路由；11k 行，按区块注释组织 |
| 启动 | `backend/run.py` | waitress，默认 `127.0.0.1:8099`，依赖在 `backend/vendor/` |
| 前端 | `webui/admin/` | 单文件 SPA（`static/app.js`），无构建步骤，hash 路由 |
| 数据 | `backend/store.py` | SQLite `admin.db`：控制台自有数据，不含 SVN 权限真值 |
| SVN 封装 | `backend/vs.py` | 调 `svnadmin`/`svnlook`/`svn`，解析与写回 `VisualSVN-SvnAuthz.ini` |
| 权限语义 | `backend/permission_engine.py` | 纯函数：路径规则 → 生效权限（可单测） |
| 部署 | `deploy/install.ps1` | 备份 VisualSVN WebUI、改 `httpd.conf`、注册计划任务 |
| 测试 | `tests/` | 单元/回归 + 需要真实 VisualSVN 的冒烟套件 |

## 硬性约束（踩过的坑）

1. **`admin.db` 不许删、不许重建**。它在数据目录，安装/升级只校验不重建；校验失败应中止而不是清库。
2. **`.ps1` 必须带 UTF-8 BOM**。Windows PowerShell 5.1 会把无 BOM 的 UTF-8 当 ANSI，中文注释可能吞引号导致语法错误。改完用 `[Parser]::ParseFile` 验证。
3. **仓库 URL 前缀不要写死 `/svn`**。`backend/config.py` 从 `httpd.conf` 里带 `SVNParentPath` 的 `<Location>` 推导。
4. **安装/改 Program Files/注册计划任务需要管理员**，普通会话被拒是正常的，不要反复提权重试。
5. **不要提交**：`admin.db`、`console-token.txt`、备份、日志、`.corrupt-*`、任何带密钥的 `quality-llm.json`。
6. **每个修复带回归测试**：`tests/test_*.py` 或既有测试里加断言；只改代码不补测试的下个版本会回归。
7. **权限文件的空值语义**：`account =`（空）表示「本路径无权限」，不是「继承」；继承 = 没有那一行。写 `none` 会让整份 authz 解析失败（SVN 报 `E220003`），必须避免。详见 `docs/permission-model-visualsvn.md`。

## 本地跑起来

```powershell
# 需要一个可写的仓库根（含 htpasswd / groups.conf）与一个数据目录
$env:VSVSN_REPOS_ROOT = 'D:\demo\repos'
$env:VSVSN_ADMIN_DATA = 'D:\demo\data'
$env:VSVSN_DIRECT_MODE = '1'          # 绕过 Apache，直接 http://127.0.0.1:8100/
# Subversion 工具可指向任意安装（不装 VisualSVN 也能跑）
$env:VSVSN_SVNADMIN = 'C:\Program Files\TortoiseSVN\bin\svnadmin.exe'
$env:VSVSN_SVNLOOK = 'C:\Program Files\TortoiseSVN\bin\svnlook.exe'
$env:VSVSN_SVN     = 'C:\Program Files\TortoiseSVN\bin\svn.exe'
python backend\run.py
```

首次启动会在 `VSVSN_ADMIN_DATA` 建 `admin.db`，并在 `bootstrap.json` 存在时把其中的账号设为超级管理员。

## 想按自己需求改造？（给 AI 的提示词模板）

把下面这段连同你的需求一起交给 AI，比"帮我改这个项目"有效得多：

```
项目在 <路径>，先读 AGENTS.md 和 docs/API.md。
本次需求：<一句话目标>。
约束：改后端只动 backend/ 下的模块，不要改 deploy/install.ps1 的备份逻辑；
前端只改 webui/admin/static/app.js 里对应视图的 render 函数；
每个新接口在 tests/ 下加最小回归测试；
不要引入 npm/构建步骤，保持零构建 SPA。
改完跑：python tests\run_release_checks.py
```

常见改造点：

| 想做什么 | 从哪下手 |
| --- | --- |
| 换品牌/文案 | `webui/admin/index.html`（标题、登录页）、`static/app.js` 里的导航表 |
| 加一个新页面 | `app.js` 的 `parseRoute` 已知路由表 + 一个 `viewXxx()` 渲染函数；后端加一组 `@app.get("/admin/api/...")` |
| 换掉权限存储 | `backend/vs.py` 的 `read_authz/write_authz` 与 `permission_engine.py`，两处必须同步 |
| 接企业 SSO | `backend/app.py` 的 `current_user()` 与 `_basic_user()`，以及 Apache 注入头 |
| 去掉不用的功能 | 删 `app.py` 对应路由区块 + `app.js` 对应视图 + `tests/` 对应测试；页面入口在导航表 |
| 定时任务 | `deploy/install.ps1` 里注册计划任务的段落 |

## 测试

```powershell
python tests\run_release_checks.py          # 单元 + 回归（无需 VisualSVN）
```

需要真实 VisualSVN 的冒烟（`--with-smoke`、`--with-preview-live`）只在装有 VisualSVN 的机器上有效。

## 目录

```
backend/       Flask API、索引、SVN 封装、权限引擎
webui/admin/   SPA（零构建：index.html + static/app.js + styles.css）
deploy/        安装/升级/打包/校验脚本与计划任务
tests/         单元、回归、冒烟与夹具
tools/         日常脚本（启动、质量判定、备份裁剪等）
docs/          架构与 API 文档
.agents/       给 AI 用的上下文/规则/技能（可整目录删掉，不影响运行）
```

## 许可

MIT。VisualSVN Server 是 VisualSVN Software Ltd. 的商业产品，本项目与其无隶属关系，不包含
也不分发 VisualSVN 的二进制或前端资源。
