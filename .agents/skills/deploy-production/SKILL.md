---
name: deploy-production
description: Install or upgrade the console on production with the NativeShell package, keeping the existing admin.db.
---

# 生产部署（install / upgrade）

## 前置

- 发布包已通过 `verify-release.ps1` 6/6；
- **管理员** PowerShell（当前普通会话无法写 Program Files / 计划任务）；
- 生产路径：仓库 `D:\SVNRepo`、模板 `D:\模板仓库`；
- 用户已同意安装/升级窗口（会短暂重启控制台）。

## 步骤

```powershell
# 1. 解压
Expand-Archive "C:\vsadmin-release\<包>.zip" -DestinationPath "C:\vsadmin-package" -Force

# 2. 安装（保留现有 admin.db / 前缀）
powershell -ExecutionPolicy Bypass -File "C:\vsadmin-package\vsadmin\deploy\install.ps1" `
  -SuperAdmin admin `
  -TemplateDirs "D:\模板仓库" `
  -ReposRoot "D:\SVNRepo" `
  -NativeShell
```

安装输出中确认：

- `Existing console database will be preserved: ... {"admins": N, "audit": M}`
- `superadmin verified: admin`
- `Console database intact: admins N -> N ...`

## 安装后验收

```powershell
curl.exe -s -o NUL -w "shell=%{http_code}`n" -u "admin:<密码>" http://svn.example.com/!/
curl.exe -s -o NUL -w "api=%{http_code}`n"   -u "admin:<密码>" http://svn.example.com/!/api/me
```

浏览器：

1. `http://svn.example.com/!/#/info` 能进；右上角账号正常；
2. 仓库详情「仓库地址」「检出命令」不带 `/svn`（若 Apache 真实前缀是根）；
3. 仓库详情「概览 → 提交历史 → 概览」可来回切；
4. 普通账号概览没有统计卡；
5. 仓库根 `http://svn.example.com/<repo>/` 正常（403 表示有权限控制但路径对，404 才是路径错）。

## 不重装的热修

只补前端/配置时：

```powershell
# 前端（NativeShell 实际加载 WebUI\static）
Copy-Item "C:\vsadmin-package\vsadmin\webui\admin\static\app.js" `
  "C:\Program Files\VisualSVN Server\WebUI\static\app.js" -Force

# 前缀配置（需重启）
Copy-Item "C:\vsadmin-package\vsadmin\backend\config.py" `
  "C:\ProgramData\VisualSVN Server\vsadmin\backend\config.py" -Force
Stop-ScheduledTask -TaskName "VisualSVN Admin Console"
Start-ScheduledTask -TaskName "VisualSVN Admin Console"
```

热修后强制刷新（Ctrl+F5），否则浏览器可能用缓存里的旧 JS。

## 回滚

```powershell
powershell -ExecutionPolicy Bypass -File "C:\vsadmin-package\vsadmin\deploy\install.ps1" -Rollback
```

## 禁止

- 不要传 `-ReposUrlPrefix /svn`；前缀由 VisualSVN 配置决定，控制台从 `httpd.conf` 推导。
- 不要删除/重建 `admin.db`；数据目录在应用目录之外。
- VisualSVN 升级后可能覆盖 `WebUI`，需要重跑安装器。

## 发布门槛（强制，v84 起）

上生产前确认（缺一不要装）：

- 待装包的提交对应的 `tests/ux_gate.py` 17/17、`nativeshell_smoke.py` 37/37、
  `preview_live.py` 11/11 已通过，且已记入 `docs/release-artifact.md`；
- 本版本 ≥4 份普通用户验收报告（`docs/walk/ux-*.md`）P0/P1 已清零或书面豁免；
- 生产补测只读：只浏览/搜索/翻页/预览，不点创建/保存/删除/授权/导入，不进表单提交；
  需要写操作验证时用本机 `127.0.0.1` 测试仓库或 `tests/uxlab.py` 隔离实验室；
- 若只做热修，也必须同时更新 backend 与 WebUI（只换前端时后端旧接口会导致
  访问审计乱码等问题继续存在）。

### 回归总入口（装包前确认）

```powershell
python C:\vsadmin\tests\run_release_checks.py --with-smoke --with-preview-live --with-sim-prod
```

结果（`docs/walk/release-checks.json`）必须全绿，并与待装包的提交对应；
装完后在测试机再跑一次 `verify-install.ps1` 与 `ux_gate.py` 抽查。
注意：agent 没有管理员权限，不能自己安装/重启生产；安装命令交给管理员执行。

### 安装版本核对（强制，2026-11-24 事故后新增）

```powershell
# 1) 清 staging（-Force 解压不覆盖旧文件，必须先删）
Remove-Item "C:\vsadmin-package" -Recurse -Force -ErrorAction SilentlyContinue
Expand-Archive "C:\vsadmin-release\<包>.zip" -DestinationPath "C:\vsadmin-package" -Force

# 2) 解压后核对：staging 每个文件大小必须等于 zip 条目
Add-Type -AssemblyName System.IO.Compression.FileSystem
$zip = [IO.Compression.ZipFile]::OpenRead("C:\vsadmin-release\<包>.zip")
$src = "C:\vsadmin-package\vsadmin"
$bad = @()
$zip.Entries | Where-Object { $_.FullName -like 'vsadmin/*' -and -not $_.FullName.EndsWith('/') } |
  ForEach-Object {
    $rel = $_.FullName.Substring(8)
    $p = Join-Path $src $rel
    if (-not (Test-Path $p) -or (Get-Item $p).Length -ne $_.Length) { $bad += $rel }
  }
$zip.Dispose()
if ($bad) { $bad | Select-Object -First 10; throw "staging 与包不一致，停止安装" } else { "staging OK" }

# 3) 安装（同样的参数）
# 4) 安装后再核对安装目录（把 $src 换成安装目录，逐文件比大小）
# 5) 带密码做最终链路自检
powershell -ExecutionPolicy Bypass -File "C:\vsadmin-package\vsadmin\deploy\verify-install.ps1" `
  -DataDir "D:\VSAdminData" -User admin -Password CHANGE_ME
```

已知非故障输出：`[!] Apache /login smoke returned 401`（Basic 认证挑战，正常）、
`[WARN] 跳过 Apache + Basic 检查`（没传 `-Password`）。
