# 系统组成

## 一句话

VisualSVN Server 的原生只读 WebUI 被替换成一套完整管理台：门户、仓库管理、权限、
账户、审计、备份、统计。账户/组/仓库/权限完全继承 VisualSVN，不另建用户体系。

## 运行形态

| 组件 | 位置/形态 |
| --- | --- |
| Apache（VisualSVN 4.1.3） | 80 端口；全局 Basic 认证；仓库由 `SVNParentPath` 提供 |
| 控制台 | Flask + waitress，`127.0.0.1:8099`，SYSTEM 计划任务启动 |
| SPA | `webui/admin/`，NativeShell 下由 Apache 从 `WebUI/` 提供 |
| 数据库 | SQLite `C:\ProgramData\VisualSVN Server\admin\admin.db` |
| 索引线程 | 控制台进程内，默认 60 秒扫描仓库，写 `repo_stats` / `activity` |

## NativeShell（生产模式）

VisualSVN 在空前缀时会对 `<Location />` 加全局 Basic，控制台无法在根路径覆盖认证，
因此改为"替换原生 `/!/`"：

- `/!/` → 我们的 `index.html`（安装器把 `/admin/static` 重写为 `/!/static`，
  内联配置脚本替换为外链 `config.js`）；
- `/!/static/*` → 静态资源（JS/CSS/图片）；
- `/!/api/*` → Apache 反代到 `127.0.0.1:8099/admin/api/*`，注入
  `X-Remote-User`、`X-Console-Token`、`X-Forwarded-Proto`；
- SPA 使用 hash 路由（`#/repos/...`），所以刷新不会 404；
- 仓库根 URL 保持 `http://<host>/<repo>/`，不因控制台改变。

前端全局配置（`/!/static/config.js`）：

```js
window.__VSVSN_API_ROOT__ = "/!/api";
window.__VSVSN_ASSET_BASE__ = "/!/static";
window.__VSVSN_HASH_MODE__ = true;
```

## 认证与身份

- 用户在 Apache 弹 Basic；Apache 校验 `htpasswd`；
- 反向代理把用户名放进 `X-Remote-User`，控制台只信这个头；
- 控制台请求还必须带 Apache 注入的 `X-Console-Token`（文件
  `data\console-token.txt`，ACL 仅 SYSTEM/Administrators）；
- 控制台角色存 `admins` 表（superadmin/admin/viewer）；不在表里的 SVN 账户默认 viewer。

## 权限可见性

- 仓库 authz 文件：`<repo>\conf\VisualSVN-SvnAuthz.ini`；
- 组：`<repos_root>\groups.conf`；
- 可见范围 `_user_scope`：viewer 逐仓库解析 authz，admin 按绑定组过滤；
- 性能关键：索引线程每轮扫描把全部 authz 解析成**快照**发布，请求侧只做字典查询；
  `groups.conf` 按 `(mtime,size)` 缓存；同一用户 scope 单飞构建。

## URL 前缀

`config.REPO_URL_PREFIX` 不再信任环境变量默认值，而是读取
`C:\Program Files\VisualSVN Server\conf\httpd.conf` 中包含 `SVNParentPath` 的
`<Location "...">`：`"/"` → 空前缀，`"/svn"` → `/svn`。环境变量只作兜底。

## 关键文件

| 文件 | 作用 |
| --- | --- |
| `backend/config.py` | 路径、前缀推导、端口、索引参数 |
| `backend/app.py` | 所有 API、可见性、权限、审计 |
| `backend/vs.py` | svnadmin/svnlook 封装、authz 解析与快照 |
| `backend/indexer.py` | 后台索引、authz 快照发布 |
| `backend/store.py` | SQLite schema、迁移、自愈 |
| `webui/admin/static/app.js` | SPA（路由、视图、交互） |
| `webui/admin/static/account-menu.js` | 账号菜单/登出 |
| `webui/admin/static/index-chip.js` | 索引状态 chip |
| `deploy/install.ps1` | 安装/升级/回滚 |
| `deploy/httpd-native-shell.conf` | `/!/api` 反代与头注入 |
| `deploy/package-release.ps1` / `verify-release.ps1` | 出包/校验 |

## 数据流（一次页面请求）

1. 浏览器带 Basic 凭据请求 `/!/api/...`；
2. Apache 认证后反代到 8099，注入身份与 token；
3. 控制台从 SQLite/索引快照读数据（1000 仓不遍历目录）；
4. JSON 返回 SPA 渲染；写操作走 `X-VSVN-Console` CSRF 头校验。
