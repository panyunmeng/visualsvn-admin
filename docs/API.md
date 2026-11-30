# 管理台 API 参考

基址：`http://<服务器>/admin/api`（经 Apache 反代到 `127.0.0.1:8099`）。

约定：
- 所有响应为 JSON，`{"ok": true, ...}` 或 `{"ok": false, "error": "中文说明"}`。
- 写操作（POST/PUT/DELETE）必须带请求头 `X-VSVN-Console: 1`，否则 403。
- 身份由 Apache Basic 认证决定，前端无需传用户名。
- 权限：`viewer` 只读；`admin` 可建/改；`superadmin` 另有删除、钩子、备份、审计导出、管理员管理。

## 身份

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/me` | 当前用户、角色、可用能力 `can.*` |

## 仓库

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/repos?page=&size=&sort=name\|size\|revision\|changed&order=&q=` | 分页列表，含 `description` |
| GET | `/repos/{name}` | 详情（含 authz sections） |
| GET | `/repos/{name}/log?limit=&offset=&q=` | 提交历史（含变更路径） |
| PUT | `/repos/{name}/meta` | 修改描述 `{description}` |
| POST | `/repos` | 新建 `{name, template, description?, grants:[{account,access}]}`；模板的 authz 会被继承 |
| POST | `/repos/{name}/copy` | 复制 `{new_name}`（保留 UUID） |
| POST | `/repos/{name}/rename` | 重命名 `{new_name}` |
| DELETE | `/repos/{name}` | 移入回收站 `{reason}` |
| GET | `/repos/{name}/access` | 读取 authz 全文与解析结果 |
| PUT | `/repos/{name}/access` | 直接写 authz 文本 `{rules}` |
| POST | `/repos/{name}/access/rules` | 增加/覆盖规则 `{path, account, access}` |
| DELETE | `/repos/{name}/access/rules` | 删除规则 `{path, account}` |

## 钩子 / 运维

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/repos/{name}/hooks` | 9 个钩子启用状态 |
| GET | `/repos/{name}/hooks/{hook}` | 读取钩子内容 |
| PUT | `/repos/{name}/hooks/{hook}` | 保存 `{content, enabled}`（仅 superadmin） |
| POST | `/repos/{name}/verify` | `svnadmin verify`，返回耗时与输出 |
| GET | `/repos/{name}/dump` | 流式下载 dump（仅 superadmin） |

## 仓库文件浏览 / 预览

所有接口都按路径做 authz 校验（`_ensure_repo_path_read`），`rev` 可指定历史版本，
缺省为最新版本。路径参数需 URL 编码（中文仓库名/路径同样适用）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/repos/{name}/tree?path=/` | 列目录（HEAD）：`{path, revision, items[]}` |
| GET | `/repos/{name}/file?path=&rev=` | 文本内容 JSON（2MB 截断、二进制标记） |
| GET | `/repos/{name}/preview?path=&rev=` | 独立预览 HTML 页（新标签）：代码高亮/Office/PDF/图片/压缩包/音视频 |
| GET | `/repos/{name}/preview-fragment?path=&rev=` | SPA 内联预览 JSON：`{kind, html, meta, raw_path, download_path, preview_path}` |
| GET | `/repos/{name}/raw?path=&rev=` | 原始字节（inline；带 `nosniff` 与限制性 CSP，防仓库内 HTML/SVG 执行脚本） |
| GET | `/repos/{name}/download?path=&rev=` | 下载文件；目录/整库返回 zip |
| GET | `/repos/{name}/commits/{revision}/file-diff?path=` | 单文件提交差异 HTML 页 |

预览支持：38 种语言的服务器端语法高亮（行号、自动换行开关）；Markdown
（标题/列表/表格/代码围栏/链接）；CSV/TSV 表格；DOCX（标题、粗斜体、超链接、
内嵌截图、表格合并、编号列表）；XLSX（多 sheet、合并单元格、日期/百分比/千分位）；
PPTX/ODF；ZIP/JAR 目录清单；PDF（浏览器阅读器 + FitH）；图片；音频/视频。

## 备份

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/backups` | 备份列表 |
| POST | `/backups` | 创建 `{repo, kind:"hotcopy"\|"dump"}` |
| POST | `/backups/{id}/restore` | 恢复为新仓库 `{name}` |
| DELETE | `/backups/{id}` | 删除备份 |

## 回收站

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/recycle` | 列表（含大小、删除人、原因） |
| POST | `/recycle/{id}/restore` | 恢复 |
| DELETE | `/recycle/{id}` | 彻底删除 |

## 账户 / 管理员

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/users` | VisualSVN 账户列表 |
| POST | `/users` | 新建或重置密码 `{username, password}` |
| DELETE | `/users/{name}` | 删除账户（仅 superadmin） |
| GET | `/users/{name}/access` | 该账户对各仓库的有效权限 |
| GET | `/admins` | 管理台成员 |
| POST | `/admins` | 设置角色 `{username, role, note}` |
| DELETE | `/admins/{name}` | 移除管理员 |

## 审计 / 统计 / 系统

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/audit?limit=&offset=&actor=&action=&result=&from=&to=&q=` | 筛选 + 分页，返回 `actions` 供下拉 |
| GET | `/audit/export` | 导出 CSV（仅 superadmin） |
| GET | `/activity?days=30` | 每日提交、作者排行、仓库排行 |
| GET | `/system` | 服务状态、磁盘、版本、运行时长、路径 |
| GET | `/stats` | 概览统计 |
| GET | `/summary` | 门户用的轻量汇总 |
| GET | `/search?q=` | 仓库名 + 路径搜索 |
| GET | `/templates` | 可用模板：`{name, kind: repo|folder, label, description, has_authz, root}` |

## 钩子说明

钩子脚本保存在 `<repo>\hooks\<hook>.bat`，启用即在下次提交生效。脚本以 VisualSVN 服务账户运行，
能访问服务器本地资源，因此**只有超级管理员可编辑**，界面上有明确风险提示。
