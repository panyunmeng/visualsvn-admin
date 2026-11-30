# 规则：部署与发布

## 权限

- 安装、改 `C:\Program Files`、停/启计划任务、改 Apache 配置都需要**管理员** PowerShell。
- 普通会话写 `C:\Program Files` 会被拒绝，不要反复尝试提权或绕过。

## 发布包

1. 工作树必须干净（`git status --porcelain` 为空），否则 `package-release.ps1` 会拒绝。
2. 出包后必须跑 `verify-release.ps1`，要求 **6/6**。
3. `C:\vsadmin-release` 只保留最新一套：
   `<zip>`、`<zip>.sha256`、`<zip>.verify.json`、`RELEASE-<short>-<ts>.json`。
4. 包内不应有 `admin.db`、token、备份、dump；`verify-release` 会检查。

```powershell
powershell -ExecutionPolicy Bypass -File C:\vsadmin\deploy\package-release.ps1
powershell -ExecutionPolicy Bypass -File C:\vsadmin\deploy\verify-release.ps1 `
  -ZipPath "C:\vsadmin-release\<包>.zip" `
  -ReportJson "C:\vsadmin-release\<包>.verify.json"
```

## 安装（生产，管理员）

```powershell
Expand-Archive "C:\vsadmin-release\<包>.zip" -DestinationPath "C:\vsadmin-package" -Force
powershell -ExecutionPolicy Bypass -File "C:\vsadmin-package\vsadmin\deploy\install.ps1" `
  -SuperAdmin admin `
  -TemplateDirs "D:\模板仓库" `
  -ReposRoot "D:\SVNRepo" `
  -DataDir "D:\VSAdminData" `
  -BackupRoot "D:\VSAdminBackup" `
  -NativeShell
```

- `-TemplateDirs` / `-ReposRoot` 按环境给：生产用 `D:\`，测试机用 `C:\`。
- **不要**传 `-ReposUrlPrefix /svn`。空前缀时安装器写 `ROOT` 哨兵；
  控制台运行时以 `conf\httpd.conf` 的 `SVNParentPath` 所在 `<Location>` 为准。
- `-File` 会丢掉空字符串参数，所以空前缀用 `ROOT` 而不是 `""`。

## 安装器会做什么

1. 备份 `WebUI`、`htdocs`、`httpd-custom.conf`、`admin.db` 到 `admin-backup\<时间戳>`；
2. 记录数据库行数；
3. 停任务、等 8099 释放、结束残留 `run.py`；
4. 旧版本目录改名为 `vsadmin.previous`，安装新代码；
5. 复制 SPA 到 `WebUI`，写 `config.js`，配置 `/!/api` 反代；
6. 校验 Apache 配置，注册/重启计划任务；
7. 校验超级管理员仍在、数据库行数未减少。

## 安装后验收

```powershell
curl.exe -s -o NUL -w "shell=%{http_code}`n" -u "admin:<密码>" http://<host>/!/
curl.exe -s -o NUL -w "api=%{http_code}`n"   -u "admin:<密码>" http://<host>/!/api/me
```

- `/me.repo_url_prefix` 应为 `""`（根路径部署）或 `/svn`（真实 /svn 部署）；
- 仓库根 `http://<host>/<repo>/` 不应 404；
- 普通账号概览不应出现统计卡；
- 仓库详情「历史 ↔ 概览」可来回切。

## 回滚

```powershell
powershell -ExecutionPolicy Bypass -File "C:\vsadmin-package\vsadmin\deploy\install.ps1" -Rollback
```

回滚只换代码，不动数据目录。

## 其它

- VisualSVN 升级可能覆盖 `WebUI`，升级后需重跑安装器。
- 不要在用户未同意时在生产执行安装/卸载/回滚。
- `install.ps1` 是 UTF-8 **带 BOM**；编辑后必须补 BOM（见 `encoding.md`）。

## 安装必须核对版本（2026-11-24 事故，硬性）

**症状**：安装脚本全 PASS、数据库保留、`verify-install` 全 PASS，但实际装进去的是旧版
（`backend/preview.py` 不存在、`app.py`/`app.js` 还是旧大小）。

**根因**：`Expand-Archive -Force` 对已存在的 `C:\vsadmin-package` **不会可靠覆盖**旧文件
（Windows PowerShell 5.1 常见行为），而安装器是从 staging 目录 `robocopy` 的，于是把
旧 staging 复制进了安装目录。

**硬性步骤（缺一不可）**：

1. 解压前先删 staging：
   `Remove-Item "C:\vsadmin-package" -Recurse -Force -ErrorAction SilentlyContinue`
2. 解压后、**安装前**核对 staging 与 zip 内条目一致（大小/存在性，见 deploy-production 技能里的
   校验脚本）；不一致立即停止，不要去“重试安装”。
3. 安装后核对安装目录同样文件与包内一致，并确认本版新增模块存在（v84 起是
   `backend/preview.py`、`backend/highlight.py`）；robocopy 会保大小，大小不对就是没装上。
4. `verify-install.ps1` 必须带 `-User` 和 `-Password`，否则会跳过 Apache + Basic 最终链路检查。
5. 包内文件大小以 zip / `RELEASE-*.json` 为准；**安装输出 PASS 只代表结构正确，不代表版本正确**。

**两个已知“看着吓人”的安装输出**（不是故障）：

- `[!] Apache /login smoke returned 401`：Basic 模式下安装器匿名探 `/info`，Apache 对
  `/!` 返回 401 认证挑战是正常设计（带 Basic 访问 `/!/` 应为 200）。
- `[WARN] 跳过 Apache + Basic 检查`：调用 `verify-install.ps1` 时没传 `-Password`。

### 发布包命名（2026-11-24 起）

- 正式包统一命名 `vsadmin-<version>.zip`（语义化版本，可带 `-rc1` / `-beta.2` / `-alpha` 后缀，
  如 `vsadmin-0.1.1-rc1.zip`、`vsadmin-0.1.1.zip`），同目录
  `vsadmin-<version>.zip.sha256`、`vsadmin-<version>.verify.json`、`RELEASE-<version>.json`；
- 版本号唯一来源是仓库根 `VERSION` 文件（内容如 `0.1.1-rc1`），**发布前手动 bump**；
  `package-release.ps1` 校验 `^\d+\.\d+\.\d+(-(alpha|beta|rc)([.-]?\d+)?)?$`，
  格式不对直接拒绝打包；
- 不要再用 commit short hash 或时间戳给正式包命名（历史包名仅作追溯参考）；
- 包内包含 `VERSION` 文件，`verify-release.ps1` 会检查它存在。
