<#
.SYNOPSIS
    Deploys the VisualSVN Admin Console onto a VisualSVN Server installation.

.DESCRIPTION
    Idempotent installer. It
      1. backs up the files it is about to touch,
      2. copies the application to a data directory that survives VisualSVN upgrades,
      3. injects the branded Web UI shell + landing page,
      4. wires Apache (httpd-custom.conf) to authenticate /admin against the
         same htpasswd file the repositories use,
      5. registers the console as a legacy-free scheduled task that starts at boot
         under SYSTEM (it needs write access to the repositories folder),
      6. smoke-tests the result.

    Run it from an elevated PowerShell.

.EXAMPLE
    .\install.ps1 -SuperAdmin admin
#>
[CmdletBinding()]
param(
    [string]$Source = '',
    [string]$InstallRoot = 'C:\ProgramData\VisualSVN Server\vsadmin',
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [int]$Port = 8099,
    [string]$SuperAdmin = '',
    [string]$TemplateDirs = '',
    [string]$ReposRoot = '',
    [string]$ReposUrlPrefix = $null,  # use ROOT for an empty (root) prefix
    # Production keeps every operational directory on D: (repos, templates,
    # admin.db, backups). Defaults preserve the legacy C: layout for this VM.
    [string]$DataDir = 'C:\ProgramData\VisualSVN Server\admin',
    [string]$BackupRoot = '',
    [switch]$FreshData,
    [switch]$DirectMode,
    [switch]$BasicMode,
    [switch]$NativeShell,
    [switch]$SkipBackup,
    # Lab/secondary hosts may not want the every-10-minute quality judge task; the
    # console itself still works, "提交规范" just stays "待判定".
    [switch]$SkipQualityJudge,
    # 质量判定的后端：config = 跟随 D:\VSAdminData\quality-llm.json（有 llm 配置就用 llm，
    # 未配置则 rules）；rules/classifier/llm = 强制指定。升级时默认 config，避免把现场
    # 已经启用的 LLM 后端覆盖回 rules（rc61 修复）。
    [ValidateSet('config', 'rules', 'classifier', 'llm')][string]$QualityJudgeBackend = 'config',
    [switch]$Rollback
)

$ErrorActionPreference = 'Stop'
if (-not $Source) {
    $scriptPath = $PSCommandPath
    if (-not $scriptPath) { $scriptPath = $MyInvocation.MyCommand.Path }
    if (-not $scriptPath) { throw '无法确定部署脚本路径，请显式传 -Source <包根目录>' }
    $Source = Split-Path -Parent (Split-Path -Parent $scriptPath)
}
$VS = 'C:\Program Files\VisualSVN Server'
$WebUI = Join-Path $VS 'WebUI'
$Htdocs = Join-Path $VS 'htdocs'
$CustomConf = Join-Path $VS 'conf\httpd-custom.conf'
$TaskName = 'VisualSVN Admin Console'
$Stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$LegacyDataDir = 'C:\ProgramData\VisualSVN Server\admin'
$BackupBase = if ($BackupRoot) { $BackupRoot } else { Join-Path (Split-Path $DataDir -Parent) 'admin-backup' }
$BackupRoot = Join-Path $BackupBase $Stamp
$DbBackupDir = Join-Path $BackupBase 'db'

# Never silently start a fresh database when an old one exists: production is
# moving data from C: to D:, and a missing target admin.db must be an explicit
# decision (copy the data or pass -FreshData).
if ($DataDir -ne $LegacyDataDir -and
    -not (Test-Path (Join-Path $DataDir 'admin.db')) -and
    (Test-Path (Join-Path $LegacyDataDir 'admin.db')) -and
    -not $FreshData) {
    throw "检测到旧控制台数据在 $LegacyDataDir，但新的数据目录 $DataDir 还没有 admin.db。请先把旧数据迁移到新目录（至少 admin.db、bootstrap.json、recycle、backups），或确认全新安装后加 -FreshData。"
}

function Write-Step($msg) { Write-Host "[+] $msg" -ForegroundColor Cyan }
function Write-Warn($msg) { Write-Host "[!] $msg" -ForegroundColor Yellow }

if ($Rollback) {
    # Non-destructive version rollback: the previous application tree is kept as
    # <InstallRoot>.previous until the next successful install.
    $PreviousRoot = "$InstallRoot.previous"
    if (-not (Test-Path $PreviousRoot)) {
        throw "没有可回滚的上一版本：$PreviousRoot 不存在（每次安装会保留上一版，下一次安装成功后才替换）"
    }
    Write-Step "回滚到上一版本：$PreviousRoot"
    try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction Stop } catch { Write-Warn "停止计划任务失败：$_" }
    Start-Sleep -Seconds 2
    if (Test-Path $InstallRoot) {
        $FailedRoot = "$InstallRoot.failed-$Stamp"
        Rename-Item $InstallRoot $FailedRoot
        Write-Step "当前版本保留在 $FailedRoot"
    }
    Rename-Item $PreviousRoot $InstallRoot
    try { Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop } catch { Write-Warn "启动计划任务失败：$_（请手工启动）" }
    Start-Sleep -Seconds 8
    $rollbackOk = $false
    $rollbackDetail = ''
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/admin/api/health" -TimeoutSec 15
        $rollbackOk = [bool]$health.ok
        $rollbackDetail = "uptime=$($health.checks.uptime)s db=$($health.checks.db)"
        Write-Step "回滚完成，健康检查 ok=$($rollbackOk) $rollbackDetail"
    } catch {
        $rollbackDetail = "health check failed: $($_.Exception.Message)"
        Write-Warn "回滚后健康检查失败：$_。请查看 $DataDir\console.log"
    }
    try {
        $dbPath = Join-Path $DataDir 'admin.db'
        $record = (@{ ok = $rollbackOk; at = (Get-Date).ToString('o'); by = "$env:USERDOMAIN\$env:USERNAME";
                      detail = $rollbackDetail; previous = $PreviousRoot;
                      failed_tree = $FailedRoot } | ConvertTo-Json -Compress)
        $recorder = Join-Path $env:TEMP ("vsadmin-rollback-" + [guid]::NewGuid().ToString('N') + '.py')
        $recorderCode = @'
import sqlite3
import sys

conn = sqlite3.connect(sys.argv[1])
conn.execute(
    "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
    ("rollback_tested", sys.argv[2]),
)
conn.commit()
'@
        Set-Content -Path $recorder -Value $recorderCode -Encoding UTF8
        & $Python $recorder $dbPath $record | Out-Null
        $recordExit = $LASTEXITCODE
        Remove-Item $recorder -Force -ErrorAction SilentlyContinue
        if ($recordExit -eq 0) {
            Write-Step "回滚演练证据已写入 meta.rollback_tested (ok=$rollbackOk)"
        } else {
            Write-Warn "写入回滚证据失败（python exit $recordExit）"
        }
    } catch {
        Write-Warn "写入回滚证据失败：$_"
    }
    return
}


# ------------------------------------------------------------------ python --
# Python is bundled in the release (deploy\python\python-3.12.10-amd64.exe),
# so a fresh Windows host needs no separate Python installation.
function Resolve-ConsolePython {
    if (Test-Path $Python) {
        $probe = (& $Python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null | Out-String).Trim()
        if ($LASTEXITCODE -eq 0 -and $probe -match '^\d+\.\d+$' -and [version]$probe -ge [version]'3.10') {
            return
        }
    }
    $bundled = Join-Path $Source 'deploy\python\python-3.12.10-amd64.exe'
    if (-not (Test-Path $bundled)) {
        throw "未找到 Python 3.10+，且发布包中没有 Python 安装器：$bundled"
    }
    Write-Step '安装发布包自带的 Python 3.12（静默）'
    $proc = Start-Process -FilePath $bundled -Wait -PassThru -ArgumentList @(
        '/quiet',
        'InstallAllUsers=1',
        'PrependPath=1',
        'Include_launcher=1',
        'Include_test=0',
        'Include_doc=0',
        'Include_tcltk=0',
        'Include_idle=0',
        'Include_pip=0',
        'Shortcuts=0'
    )
    if ($proc.ExitCode -ne 0) {
        throw "Python 安装器退出码：$($proc.ExitCode)"
    }
    $candidates = @(
        'C:\Program Files\Python312\python.exe',
        'C:\Program Files\Python311\python.exe',
        'C:\Program Files\Python310\python.exe'
    )
    $found = $candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if (-not $found) {
        $found = (& py -3.12 -c "import sys; print(sys.executable)" 2>$null | Out-String).Trim()
    }
    if (-not $found -or -not (Test-Path $found)) {
        throw 'Python 安装完成但未找到 python.exe'
    }
    $script:Python = $found
    Write-Step "Python 就绪：$script:Python"
}

# ------------------------------------------------------------------ preflight
Write-Step 'Preflight checks'
if (-not (Test-Path (Join-Path $VS 'bin\VisualSVNServer.exe'))) { throw "未找到 VisualSVN Server：$VS" }
if (-not (Get-Service VisualSVNServer -ErrorAction SilentlyContinue)) { throw 'VisualSVNServer 服务不存在' }
Resolve-ConsolePython

# Dependencies are vendored into backend\vendor so the console runs under SYSTEM
# without a machine-wide pip install. Only fetch them if they are missing.
$vendor = Join-Path $Source 'backend\vendor'
if (-not (Test-Path (Join-Path $vendor 'flask'))) {
    Write-Step '准备 Python 依赖（backend\vendor）'
    try {
        & $Python -m pip install --quiet --disable-pip-version-check --target $vendor flask waitress 2>&1 | Out-Null
    } catch {
        Write-Warn "pip 安装未成功：$($_.Exception.Message)"
    }
    if (-not (Test-Path (Join-Path $vendor 'flask'))) {
        throw '缺少依赖。请在有网络的环境执行：python -m pip install --target backend\vendor flask waitress'
    }
}
if (-not (Test-Path (Join-Path $Source 'backend\run.py'))) { throw "源目录不正确：$Source" }

# Repositories root can be D:\SVNRepo (or anything else) in production.
# Prefer an explicit -ReposRoot, then ask VisualSVN, then fall back to the default.
if (-not $ReposRoot) {
    try {
        Import-Module (Join-Path $VS 'PowerShellModules\VisualSVN\VisualSVN.psd1') -Force -WarningAction SilentlyContinue
        $ReposRoot = [string]((Get-SvnServerConfiguration).RepositoriesRoot)
    } catch {
        Write-Warn "无法读取 VisualSVN 仓库根目录：$($_.Exception.Message)"
    }
}
if (-not $ReposRoot) { $ReposRoot = 'C:\Repositories' }
# Values coming back from the VisualSVN module (or a wrapper) can carry stray
# CR/LF; a newline inside a `set "VAR=..."` line breaks the whole wrapper.
$ReposRoot = $ReposRoot.Trim().TrimEnd('\')
$htpasswd = Join-Path $ReposRoot 'htpasswd'
if (-not (Test-Path $htpasswd)) {
    throw "未找到账户文件：$htpasswd。如果仓库根目录不是 C:\Repositories，请用 -ReposRoot 指定（例如 -ReposRoot 'D:\SVNRepo'）"
}
Write-Step "Repositories root: $ReposRoot" 

# Repositories URL prefix belongs to the customer's VisualSVN setup. Existing
# TortoiseSVN working copies depend on it, so the installer must NEVER change it.
# Detect the current value (empty means repositories are served at the root)
# and persist it for the console so links/checkout commands stay correct.
Import-Module (Join-Path $VS 'PowerShellModules\VisualSVN\VisualSVN.psd1') -Force -WarningAction SilentlyContinue
$prefix = [string](Get-SvnServerConfiguration).RepositoriesURLPrefix
if ($PSBoundParameters.ContainsKey('ReposUrlPrefix')) {
    # Explicit repair: restore the URL prefix without touching anything else.
    # -File drops an empty string argument, so ROOT means the empty prefix.
    $applyPrefix = if ($ReposUrlPrefix -eq 'ROOT') { '' } else { $ReposUrlPrefix }
    Set-SvnServerConfiguration -RepositoriesURLPrefix $applyPrefix
    $prefix = [string]$applyPrefix
    if ($prefix) {
        Write-Step "Repositories URL prefix explicitly set to: $prefix"
    } else {
        Write-Step 'Repositories URL prefix explicitly set to: / root'
    }
}
if (-not $prefix -or $prefix -eq '/') { $prefix = '' }
$prefix = $prefix.Trim().TrimEnd('/')
[Environment]::SetEnvironmentVariable('VSVSN_REPO_URL_PREFIX', $prefix, 'Machine')
if ($prefix) {
    Write-Step "Repositories URL prefix: $prefix (unchanged)"
} else {
    Write-Step 'Repositories URL prefix: / root (unchanged)'
}

if (-not $SuperAdmin) {
    $SuperAdmin = (Get-Content $htpasswd | Where-Object { $_ -match ':' } | Select-Object -First 1) -split ':' | Select-Object -First 1
}
if (-not $SuperAdmin) { throw '无法确定初始超级管理员，请用 -SuperAdmin 指定' }

# --------------------------------------------------------------------- backup
if (-not $SkipBackup) {
    New-Item -ItemType Directory -Force -Path $BackupRoot | Out-Null
    try {
        Get-ChildItem 'C:\ProgramData\VisualSVN Server\admin-backup' -Recurse -Force -ErrorAction SilentlyContinue |
            ForEach-Object { icacls $_.FullName /inheritance:e 2>&1 | Out-Null }
        icacls 'C:\ProgramData\VisualSVN Server\admin-backup' /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null
    } catch { Write-Warn "设置备份目录 ACL 失败：$($_.Exception.Message)" }
    Write-Step "Backing up to $BackupRoot"
    New-Item -ItemType Directory -Force -Path "$BackupRoot\WebUI", "$BackupRoot\htdocs" | Out-Null
    robocopy $WebUI "$BackupRoot\WebUI" /E /NFL /NDL /NJH /NJS /NP | Out-Null
    robocopy $Htdocs "$BackupRoot\htdocs" /E /NFL /NDL /NJH /NJS /NP | Out-Null
    if (Test-Path $CustomConf) { Copy-Item $CustomConf "$BackupRoot\httpd-custom.conf" -Force }
    if (Test-Path (Join-Path $DataDir 'admin.db')) {
        & $Python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" (Join-Path $DataDir 'admin.db') (Join-Path $BackupRoot 'admin.db')
        if ($LASTEXITCODE -ne 0) { throw '备份 admin.db 失败，已中止安装' }
        Write-Step 'Console database backed up'
    }
    $manifest = "VisualSVN Admin Console backup`ncreated=$Stamp`ninstall_root=$InstallRoot`nincludes=WebUI,htdocs,httpd-custom.conf,admin.db"
    [System.IO.File]::WriteAllText((Join-Path $BackupRoot 'MANIFEST.txt'), $manifest, (New-Object System.Text.UTF8Encoding($false)))
    # The backup contains admin.db (audit + password hashes) and the console
    # token; never leave it readable by ordinary local users.
    try {
        icacls $BackupRoot /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null
    } catch { Write-Warn "设置安装备份目录 ACL 失败：$($_.Exception.Message)" }
}

# ------------------------------------------------------- data preservation
# admin.db lives outside the application tree and holds the roles, repository
# metadata, audit trail, recycle bin and account attributes. An upgrade must
# never delete or recreate it: snapshot the row counts now and verify them after
# the new version starts, aborting loudly if anything went missing.
$DbFile = Join-Path $DataDir 'admin.db'
$DbBeforeJson = ''
if (Test-Path $DbFile) {
    $DbBeforeJson = (& $Python -c "import sqlite3,sys,json; c=sqlite3.connect(sys.argv[1]); print(json.dumps({'admins': c.execute('select count(*) from admins').fetchone()[0], 'audit': c.execute('select count(*) from audit').fetchone()[0]}))" $DbFile 2>$null | Out-String).Trim()
    if (-not $DbBeforeJson) { throw "无法读取现有控制台数据库 $DbFile；为避免覆盖数据，安装已中止" }
    Write-Step "Existing console database will be preserved: $DbFile ($DbBeforeJson)"
} else {
    Write-Step "No console database yet; one will be created on first start ($DbFile)"
}

# ------------------------------------------------------------------- payload
# The console may still be running from the previous version: its loaded .pyd
# files cannot be deleted. Stop the task, wait for the port to free, then swap
# directories and keep the previous version for rollback.
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Write-Step 'Stopping console task before replacing files'
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 30; $i++) {
        if (-not (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)) { break }
        Start-Sleep -Milliseconds 500
    }
}
# Stop-ScheduledTask kills cmd.exe but can leave python children behind; two
# servers on 8099 then race (split brain, stale token/data). Kill leftovers.
try {
    $leftovers = @(Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'vsadmin\\backend\\run\.py' })
    foreach ($proc in $leftovers) {
        try { Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop } catch { Write-Warn "结束旧控制台进程 $($proc.ProcessId) 失败：$_" }
    }
    if ($leftovers.Count) { Write-Step "Stopped $($leftovers.Count) leftover console process(es)" }
} catch { Write-Warn "清理旧控制台进程失败：$($_.Exception.Message)" }

Write-Step "Installing application to $InstallRoot"
# The task may have a child python.exe still holding the directory after the
# scheduled task is stopped; wait for the port, then kill any orphan.
for ($i = 0; $i -lt 20; $i++) {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if (-not $conn) { break }
    Start-Sleep -Milliseconds 500
}
Get-CimInstance Win32_Process | Where-Object {
    $_.CommandLine -and $_.CommandLine -like "*$InstallRoot\backend\run.py*"
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1
$PreviousRoot = "$InstallRoot.previous"
if (Test-Path $PreviousRoot) { Remove-Item $PreviousRoot -Recurse -Force -ErrorAction SilentlyContinue }
$hadPrevious = Test-Path $InstallRoot
if ($hadPrevious) {
    for ($i = 0; $i -lt 10; $i++) {
        try { Rename-Item $InstallRoot $PreviousRoot -ErrorAction Stop; break }
        catch { Start-Sleep -Milliseconds 500 }
    }
    if (Test-Path $InstallRoot) { throw "无法替换应用目录：$InstallRoot 仍被占用（请停止 VisualSVN Admin Console 任务后重试）" }
}
try {
    New-Item -ItemType Directory -Force -Path $InstallRoot | Out-Null
    $versionSrc = Join-Path $Source 'VERSION'
    if (Test-Path $versionSrc) { Copy-Item $versionSrc (Join-Path $InstallRoot 'VERSION') -Force }
    foreach ($dir in @('backend', 'webui', 'htdocs', 'deploy', 'tests', 'tools')) {
        $target = Join-Path $InstallRoot $dir
        robocopy (Join-Path $Source $dir) $target /E /NFL /NDL /NJH /NJS /NP /XD '__pycache__' '.git' | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "复制 $dir 失败（robocopy exit $LASTEXITCODE）" }
    }
    # rc30：质量判定 worker 的 tools\quality-judge.ps1 曾被漏拷（目录清单里没有 tools），
    # 生产上「提交规范」永远停在“待判定”。脚本缺失或丢了 UTF-8 BOM（Windows PowerShell
    # 5.1 会按 ANSI 解析而语法报错）都让安装回滚，不能装作装好了。
    foreach ($rel in @('tools\quality-judge.ps1', 'tools\configure-quality-llm.ps1')) {
        $scriptPath = Join-Path $InstallRoot $rel
        if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) {
            throw "安装缺少质量判定脚本：$scriptPath（tools 未随包复制）"
        }
        $head = [System.IO.File]::ReadAllBytes($scriptPath)
        if ($head.Length -lt 3 -or $head[0] -ne 0xEF -or $head[1] -ne 0xBB -or $head[2] -ne 0xBF) {
            throw "质量判定脚本缺少 UTF-8 BOM：$scriptPath（Windows PowerShell 5.1 会解析失败）"
        }
    }
    Write-Step 'Quality judge scripts installed (tools\quality-judge.ps1 + UTF-8 BOM verified)'
} catch {
    Write-Warn "安装失败，回滚到上一版本：$($_.Exception.Message)"
    if (Test-Path $InstallRoot) { Remove-Item $InstallRoot -Recurse -Force -ErrorAction SilentlyContinue }
    if ($hadPrevious -and (Test-Path $PreviousRoot)) { Rename-Item $PreviousRoot $InstallRoot }
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) { Start-ScheduledTask -TaskName $TaskName }
    throw
}

# --------------------------------------------------------- console token
# The data directory must exist before the token file is written.
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
# A shared secret between Apache and the Python service. Without it anyone on
# the machine could call 127.0.0.1:8099 with a forged X-Remote-User header.
$token = ''
$tokenPath = Join-Path $DataDir 'console-token.txt'
if (Test-Path $tokenPath) {
    $token = (Get-Content $tokenPath -Raw).Trim()
}
if (-not $token) {
    $bytes = New-Object 'byte[]' 24
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = -join ($bytes | ForEach-Object { $_.ToString('x2') })
    [System.IO.File]::WriteAllText($tokenPath, $token, (New-Object System.Text.UTF8Encoding($false)))
    Write-Step 'Generated console access token'
}
try {
    icacls $tokenPath /inheritance:r /grant:r 'SYSTEM:F' 'Administrators:F' | Out-Null
} catch { Write-Warn "设置 token 文件 ACL 失败：$($_.Exception.Message)" }

# --------------------------------------------------------------- data folder
# Apache runs as NetworkService: its error log cannot live in the locked data
# directory, so keep it in a sibling folder with an explicit grant.
$LogDir = 'C:\ProgramData\VisualSVN Server\logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
[Environment]::SetEnvironmentVariable('VSVSN_SVN_ACCESS_LOG', (Join-Path $LogDir 'svn-access.log'), 'Machine')
try {
    icacls $LogDir /grant 'NETWORK SERVICE:(OI)(CI)M' 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null
} catch { Write-Warn "设置日志目录 ACL 失败：$($_.Exception.Message)" }
New-Item -ItemType Directory -Force -Path $DataDir, "$DataDir\recycle", "$DataDir\templates", "$DataDir\staging", "$DataDir\logs" | Out-Null
# The scheduled console (and the backup/watchdog scripts) must use the same
# data directory even when it is not the default C: path.
[Environment]::SetEnvironmentVariable('VSVSN_ADMIN_DATA', $DataDir, 'Machine')
[Environment]::SetEnvironmentVariable('VSVSN_BACKUP_DB_DIR', $DbBackupDir, 'Machine')
New-Item -ItemType Directory -Force -Path $DbBackupDir | Out-Null
# The audit trail, account archive and bootstrap file hold password hashes and
# paths; only SYSTEM and Administrators may read the data directory.
try {
    Get-ChildItem $DataDir -Recurse -Force -ErrorAction SilentlyContinue |
        ForEach-Object { icacls $_.FullName /inheritance:e 2>&1 | Out-Null }
    icacls $DataDir /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null
} catch { Write-Warn "设置数据目录 ACL 失败：$($_.Exception.Message)" }
# ----------------------------------------------------- quality worker token
# The quality judge runs as SYSTEM and talks to /admin/api/commit-quality/* with
# X-Quality-Worker-Token. Both sides read the same file in the data directory:
# a machine-level environment variable would be readable by every local user
# (HKLM environment block), while this directory is Administrator/SYSTEM only.
# Idempotent: re-running the installer keeps the existing token so a running
# worker and console stay in sync.
$WorkerTokenPath = Join-Path $DataDir 'quality-worker-token.txt'
$WorkerToken = ''
if (Test-Path -LiteralPath $WorkerTokenPath) {
    $WorkerToken = [System.IO.File]::ReadAllText($WorkerTokenPath).Trim()
}
if (-not $WorkerToken) {
    $workerBytes = New-Object 'byte[]' 24
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($workerBytes)
    $WorkerToken = -join ($workerBytes | ForEach-Object { $_.ToString('x2') })
    [System.IO.File]::WriteAllText($WorkerTokenPath, $WorkerToken, (New-Object System.Text.UTF8Encoding($false)))
    Write-Step 'Generated quality worker token'
}
try {
    icacls $WorkerTokenPath /inheritance:r /grant:r 'SYSTEM:F' 'Administrators:F' | Out-Null
} catch { Write-Warn "设置 worker token 文件 ACL 失败：$($_.Exception.Message)" }

$bootstrap = Join-Path $DataDir 'bootstrap.json'
if (-not (Test-Path $bootstrap)) {
    $bootstrapJson = @{ superadmins = @($SuperAdmin); admins = @(); viewers = @() } | ConvertTo-Json
    # PowerShell 5.1 -Encoding utf8 writes a BOM, which json.load rejects.
    [System.IO.File]::WriteAllText($bootstrap, $bootstrapJson, (New-Object System.Text.UTF8Encoding($false)))
    Write-Step "Bootstrap superadmin: $SuperAdmin"
}

# The console reads repositories/htpasswd from this machine-wide setting.
[Environment]::SetEnvironmentVariable('VSVSN_REPOS_ROOT', $ReposRoot, 'Machine')
Write-Step "Repositories root persisted: $ReposRoot"

if ($DirectMode) {
    [Environment]::SetEnvironmentVariable('VSVSN_ADMIN_HOST', '0.0.0.0', 'Machine')
    [Environment]::SetEnvironmentVariable('VSVSN_DIRECT_MODE', '1', 'Machine')
    Write-Step "Direct mode: console will listen on 0.0.0.0:$Port, native VisualSVN web stays at /"
} elseif ($BasicMode -or $NativeShell) {
    [Environment]::SetEnvironmentVariable('VSVSN_ADMIN_HOST', '127.0.0.1', 'Machine')
    [Environment]::SetEnvironmentVariable('VSVSN_DIRECT_MODE', '0', 'Machine')
    if ($NativeShell) { Write-Step 'NativeShell mode: /!/ is the console (Basic auth), /!/api proxied' }
    else { Write-Step 'Basic compatibility mode: native web at /, console under /info (Basic auth)' }
} else {
    [Environment]::SetEnvironmentVariable('VSVSN_ADMIN_HOST', '127.0.0.1', 'Machine')
    [Environment]::SetEnvironmentVariable('VSVSN_DIRECT_MODE', '0', 'Machine')
}

# -------------------------------------------------------------- templates
if ($TemplateDirs) {
    Write-Step "Template roots: $TemplateDirs"
    [Environment]::SetEnvironmentVariable('VSVSN_TEMPLATE_DIRS', $TemplateDirs, 'Machine')
} else {
    $existing = [Environment]::GetEnvironmentVariable('VSVSN_TEMPLATE_DIRS', 'Machine')
    if (-not $existing) {
        Write-Host "     templates default to D:\模板仓库 and $DataDir\templates" -ForegroundColor DarkGray
    }
}

if ($NativeShell) {
    Write-Step 'Installing console SPA into VisualSVN /!/'
    $shell = [System.IO.File]::ReadAllText((Join-Path $InstallRoot 'webui\admin\index.html'), [System.Text.Encoding]::UTF8)
    $shell = $shell.Replace('/admin/static', '/!/static')
    # VisualSVN's /!/ CSP blocks inline scripts: use an external config.js.
    $shell = [regex]::Replace($shell, '(?s)<script>window\.__VSVSN_.*?</script>\s*', '')
    $shell = $shell.Replace('<script src="/!/static/app.js" defer></script>',
        '<script src="/!/static/config.js"></script>' + "`r`n  " +
        '<script src="/!/static/app.js" defer></script>')
    [System.IO.File]::WriteAllText((Join-Path $VS 'WebUI\index.html'), $shell, (New-Object System.Text.UTF8Encoding($false)))
    $staticDir = Join-Path $VS 'WebUI\static'
    New-Item -ItemType Directory -Force -Path $staticDir | Out-Null
    robocopy (Join-Path $InstallRoot 'webui\admin\static') $staticDir /E /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "复制 /!/static 失败（robocopy $LASTEXITCODE）" }
    $cfg = 'window.__VSVSN_API_ROOT__="/!/api";window.__VSVSN_ASSET_BASE__="/!/static";window.__VSVSN_HASH_MODE__=true;'
    [System.IO.File]::WriteAllText((Join-Path $staticDir 'config.js'), $cfg, (New-Object System.Text.UTF8Encoding($false)))
    $shellCheck = [System.IO.File]::ReadAllText((Join-Path $VS 'WebUI\index.html'), [System.Text.Encoding]::UTF8)
    if ($shellCheck -notmatch '/!/static/config\.js' -or -not (Test-Path (Join-Path $staticDir 'config.js'))) {
        throw 'NativeShell 安装校验失败：index.html 未引用 /!/static/config.js 或 config.js 缺失'
    }
    Write-Step 'Wiring Apache (NativeShell /!/)'
    $snippet = Get-Content (Join-Path $InstallRoot 'deploy\httpd-native-shell.conf') -Raw
    $snippet = $snippet.Replace('127.0.0.1:8099', "127.0.0.1:$Port")
    $snippet = $snippet.Replace('__CONSOLE_TOKEN__', $token)
    # rc20: log every SVN request. The old regex only matched trunk/branches/tags/!svn,
# but this company's repos keep products under 1.立项/2.原理图/... so most requests
# never reached svn-access.log (root cause of the useless access audit).
$svnAccessRegex = if ($prefix) { '^' + [regex]::Escape($prefix) + '/' } else { '^/(?!!/)' }
    $snippet = $snippet.Replace('__SVN_ACCESS_REGEX__', $svnAccessRegex)
    $current = if (Test-Path $CustomConf) { Get-Content $CustomConf -Raw } else { '' }
    $previousConf = $current
    $marker = '# --- VisualSVN Admin Console (managed by deploy/install.ps1) ---'
    $keep = ''
    if ($current -match '(?s)^(.*?)' + [regex]::Escape($marker)) { $keep = $Matches[1].TrimEnd() }
    $combined = (@($keep, $snippet) | Where-Object { $_ -ne '' }) -join "`r`n`r`n"
    [System.IO.File]::WriteAllText($CustomConf, $combined, (New-Object System.Text.UTF8Encoding($false)))
    $test = ''
    try { $test = (& (Join-Path $VS 'bin\VisualSVNServer.exe') -t -f (Join-Path $VS 'conf\httpd.conf') 2>&1 | Out-String) } catch { $test = "$_" }
    if ($test -notmatch 'Syntax OK') {
        if ($previousConf) { [System.IO.File]::WriteAllText($CustomConf, $previousConf, (New-Object System.Text.UTF8Encoding($false))) }
        throw "Apache 配置校验失败：`n$test"
    }
} elseif ($BasicMode) {
    Write-Step 'Wiring Apache (Basic compatibility mode)'
    $snippet = Get-Content (Join-Path $InstallRoot 'deploy\httpd-basic.conf') -Raw
    $snippet = $snippet.Replace('127.0.0.1:8099', "127.0.0.1:$Port")
    $snippet = $snippet.Replace('__CONSOLE_TOKEN__', $token)
    # rc20: log every SVN request. The old regex only matched trunk/branches/tags/!svn,
# but this company's repos keep products under 1.立项/2.原理图/... so most requests
# never reached svn-access.log (root cause of the useless access audit).
$svnAccessRegex = if ($prefix) { '^' + [regex]::Escape($prefix) + '/' } else { '^/(?!!/)' }
    $snippet = $snippet.Replace('__SVN_ACCESS_REGEX__', $svnAccessRegex)
    $current = if (Test-Path $CustomConf) { Get-Content $CustomConf -Raw } else { '' }
    $previousConf = $current
    $marker = '# --- VisualSVN Admin Console (managed by deploy/install.ps1) ---'
    $keep = ''
    if ($current -match '(?s)^(.*?)' + [regex]::Escape($marker)) { $keep = $Matches[1].TrimEnd() }
    $combined = (@($keep, $snippet) | Where-Object { $_ -ne '' }) -join "`r`n`r`n"
    [System.IO.File]::WriteAllText($CustomConf, $combined, (New-Object System.Text.UTF8Encoding($false)))
    $test = ''
    try {
        $test = (& (Join-Path $VS 'bin\VisualSVNServer.exe') -t -f (Join-Path $VS 'conf\httpd.conf') 2>&1 | Out-String)
    } catch {
        $test = "$_"
    }
    if ($test -notmatch 'Syntax OK') {
        if ($previousConf) { [System.IO.File]::WriteAllText($CustomConf, $previousConf, (New-Object System.Text.UTF8Encoding($false))) }
        throw "Apache 配置校验失败：`n$test"
    }
} elseif (-not $DirectMode) {
# ---------------------------------------------------------------- web assets
if (-not $DirectMode -and -not $BasicMode -and -not $NativeShell) {
    Write-Step 'Applying Web UI branding and landing page'
    robocopy (Join-Path $InstallRoot 'webui') $WebUI /E /XD admin /NFL /NDL /NJH /NJS /NP | Out-Null
    robocopy (Join-Path $InstallRoot 'htdocs') $Htdocs /E /NFL /NDL /NJH /NJS /NP | Out-Null
}

# ------------------------------------------------------------------- apache
Write-Step 'Wiring Apache'
$snippet = Get-Content (Join-Path $InstallRoot 'deploy\httpd-admin.conf') -Raw
$snippet = $snippet.Replace('127.0.0.1:8099', "127.0.0.1:$Port")
$snippet = $snippet.Replace('C:/Repositories/htpasswd', ($ReposRoot -replace '\\', '/') + '/htpasswd')
# rc20: log every SVN request. The old regex only matched trunk/branches/tags/!svn,
# but this company's repos keep products under 1.立项/2.原理图/... so most requests
# never reached svn-access.log (root cause of the useless access audit).
$svnAccessRegex = if ($prefix) { '^' + [regex]::Escape($prefix) + '/' } else { '^/(?!!/)' }
$snippet = $snippet.Replace('__SVN_ACCESS_REGEX__', $svnAccessRegex)
$snippet = $snippet.Replace('__CONSOLE_TOKEN__', $token)

$current = if (Test-Path $CustomConf) { Get-Content $CustomConf -Raw } else { '' }
$previousConf = $current
$marker = '# --- VisualSVN Admin Console (managed by deploy/install.ps1) ---'
$keep = ''
if ($current -match '(?s)^(.*?)' + [regex]::Escape($marker)) { $keep = $Matches[1].TrimEnd() }
$combined = (@($keep, $snippet) | Where-Object { $_ -ne '' }) -join "`r`n`r`n"
[System.IO.File]::WriteAllText($CustomConf, $combined, (New-Object System.Text.UTF8Encoding($false)))
try {
    icacls $CustomConf /inheritance:r /grant:r 'SYSTEM:F' 'Administrators:F' 'NETWORK SERVICE:R' | Out-Null
} catch { Write-Warn "设置 httpd-custom.conf ACL 失败：$($_.Exception.Message)" }

$test = ''
try {
    # httpd prints "Syntax OK" on stderr, and $ErrorActionPreference='Stop' turns
    # redirected native stderr into a terminating error - capture both ways.
    $test = (& (Join-Path $VS 'bin\VisualSVNServer.exe') -t -f (Join-Path $VS 'conf\httpd.conf') 2>&1 | Out-String)
} catch {
    $test = "$_"
}
if ($test -notmatch 'Syntax OK') {
    Write-Warn 'Apache 配置校验失败，回滚 httpd-custom.conf'
    if ($previousConf) {
        [System.IO.File]::WriteAllText($CustomConf, $previousConf, (New-Object System.Text.UTF8Encoding($false)))
    } elseif (Test-Path $CustomConf) {
        Remove-Item $CustomConf -Force
    }
    throw "Apache 配置校验失败（配置已回滚）：`n$test"
}


} else {
    # Keep native VisualSVN web untouched; remove only our managed block.
    if (Test-Path $CustomConf) {
        $current = Get-Content $CustomConf -Raw
        $marker = '# --- VisualSVN Admin Console (managed by deploy/install.ps1) ---'
        if ($current -match '(?s)^(.*?)' + [regex]::Escape($marker)) {
            $keep = $Matches[1].TrimEnd()
            [System.IO.File]::WriteAllText($CustomConf, $keep + "`r`n", (New-Object System.Text.UTF8Encoding($false)))
            Write-Step 'Removed console block from httpd-custom.conf (native web restored)'
        }
    }
    New-NetFirewallRule -DisplayName 'VisualSVN Admin Console 8099' `
        -Direction Inbound -Protocol TCP -LocalPort $Port -Action Allow -ErrorAction SilentlyContinue | Out-Null
}
# The console token is written into httpd-custom.conf (X-Console-Token). Harden
# it in every mode: Program Files inherits Users:Read, which would let any local
# user impersonate any account against 127.0.0.1:8099.
if (-not $DirectMode -and (Test-Path $CustomConf)) {
    try {
        icacls $CustomConf /inheritance:r /grant:r 'SYSTEM:F' 'Administrators:F' 'NETWORK SERVICE:R' | Out-Null
    } catch { Write-Warn "设置 httpd-custom.conf ACL 失败：$($_.Exception.Message)" }
}
if (Test-Path $DbBackupDir) {
    try {
        icacls $DbBackupDir /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F' | Out-Null
    } catch { Write-Warn "设置数据库备份目录 ACL 失败：$($_.Exception.Message)" }
}
# -------------------------------------------------------------------- task
Write-Step 'Registering console service task'
$runPy = Join-Path $InstallRoot 'backend\run.py'

if ($Port -ne 8099) {
    [Environment]::SetEnvironmentVariable('VSVSN_ADMIN_PORT', "$Port", 'Machine')
}

# Task Scheduler caches its machine environment; pass all VSVSN_* values via a
# wrapper so a new task always sees the current repos root/prefix/mode.
# `set "VAR="` deletes the variable in cmd, so an empty prefix must be written
# as the sentinel ROOT (config.py reads httpd.conf anyway, ROOT is the fallback).
$prefixValue = if ($prefix) { $prefix } else { 'ROOT' }
$wrapper = Join-Path $InstallRoot 'run-console.cmd'
$wrapperLines = @(
    '@echo off',
    ('set "VSVSN_REPOS_ROOT=' + $ReposRoot + '"'),
    ('set "VSVSN_REPO_URL_PREFIX=' + $prefixValue + '"'),
    ('set "VSVSN_ADMIN_DATA=' + $DataDir + '"'),
    ('set "VSVSN_BACKUP_DB_DIR=' + $DbBackupDir + '"'),
    ('set "VSVSN_SVN_ACCESS_LOG=' + (Join-Path $LogDir 'svn-access.log') + '"'),
    ('set "VSVSN_ADMIN_PORT=' + $Port + '"')
)
if ($DirectMode) {
    $wrapperLines += 'set "VSVSN_ADMIN_HOST=0.0.0.0"'
    $wrapperLines += 'set "VSVSN_DIRECT_MODE=1"'
} else {
    $wrapperLines += 'set "VSVSN_ADMIN_HOST=127.0.0.1"'
    $wrapperLines += 'set "VSVSN_DIRECT_MODE=0"'
}
$wrapperLines += ('"' + $Python + '" "' + $runPy + '"')
[System.IO.File]::WriteAllLines($wrapper, $wrapperLines, (New-Object System.Text.UTF8Encoding($false)))
# A multi-line `set "VAR=` breaks cmd silently (the console then falls back to
# C: and its token no longer matches Apache's). Fail loudly instead.
$badWrapper = @(Get-Content $wrapper | Where-Object { $_ -match '^set "' -and $_ -notmatch '^set "[^"]+"$' })
if ($badWrapper.Count -gt 0) {
    throw "run-console.cmd 生成异常（set 行跨行）：$($badWrapper -join ' | ')"
}
$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$wrapper`"" -WorkingDirectory (Join-Path $InstallRoot 'backend')
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings | Out-Null

Start-ScheduledTask -TaskName $TaskName
Start-Sleep -Seconds 4

$BackupTask = 'VisualSVN Admin Console Backup'
$backupScript = Join-Path $InstallRoot 'deploy\backup-console.ps1'
if (Test-Path $backupScript) {
    $backupAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$backupScript`" -Python `"$Python`" -DataDir `"$DataDir`" -OutDir `"$DbBackupDir`""
    $backupTrigger = New-ScheduledTaskTrigger -Daily -At 3:00am
    $backupPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    if (Get-ScheduledTask -TaskName $BackupTask -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $BackupTask -Confirm:$false
    }
    Register-ScheduledTask -TaskName $BackupTask -Action $backupAction -Trigger $backupTrigger -Principal $backupPrincipal | Out-Null
    Write-Step "Daily console backup task registered ($BackupTask)"
}

# 每日只读巡检：健康/审计/钩子覆盖/磁盘/保留策略；异常写日志并以非 0 退出，供运维发现
$InspectTask = 'VisualSVN Admin Console Inspect'
$inspectScript = Join-Path $InstallRoot 'tools\prod-inspect.ps1'
if (Test-Path $inspectScript) {
    $inspectAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$inspectScript`" -InstallDir `"$InstallRoot`" -DataDir `"$DataDir`" -ReposRoot `"$ReposRoot`" -BackupDir `"$BackupBase`" -PythonPath `"$Python`" -OutJson `"$DataDir\logs\inspect-last.json`""
    $inspectTrigger = New-ScheduledTaskTrigger -Daily -At 8:00am
    $inspectPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    if (Get-ScheduledTask -TaskName $InspectTask -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $InspectTask -Confirm:$false
    }
    Register-ScheduledTask -TaskName $InspectTask -Action $inspectAction -Trigger $inspectTrigger -Principal $inspectPrincipal | Out-Null
    Write-Step "Daily read-only inspect task registered ($InspectTask)"
}

# 每周清理日志改写留痕（180 天）；属于维护写操作，不放进只读巡检
$RewritePruneTask = 'VisualSVN Admin Console LogRewrite Prune'
$rewritePruneScript = Join-Path $InstallRoot 'tools\prune-log-rewrites.ps1'
if (Test-Path $rewritePruneScript) {
    $rewritePruneAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$rewritePruneScript`" -DataDir `"$DataDir`" -Python `"$Python`" -KeepDays 180"
    $rewritePruneTrigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek Sunday -At 4:00am
    $rewritePrunePrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    if (Get-ScheduledTask -TaskName $RewritePruneTask -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $RewritePruneTask -Confirm:$false
    }
    Register-ScheduledTask -TaskName $RewritePruneTask -Action $rewritePruneAction -Trigger $rewritePruneTrigger -Principal $rewritePrunePrincipal | Out-Null
    Write-Step "Weekly log-rewrite prune task registered ($RewritePruneTask)"
}

$SiteProbeTask = 'VisualSVN-Console-SiteProbe'
$siteProbeScript = Join-Path $InstallRoot 'deploy\site-probe.ps1'
if ((-not $DirectMode) -and (-not $NativeShell) -and (Test-Path $siteProbeScript)) {
    $probeAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$siteProbeScript`" -Loop"
    $probeTrigger = New-ScheduledTaskTrigger -AtStartup
    $probePrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $probeSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
    if (Get-ScheduledTask -TaskName $SiteProbeTask -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $SiteProbeTask -Confirm:$false
    }
    Register-ScheduledTask -TaskName $SiteProbeTask -Action $probeAction -Trigger $probeTrigger -Principal $probePrincipal -Settings $probeSettings | Out-Null
    Start-ScheduledTask -TaskName $SiteProbeTask
    Write-Step "Site probe task registered and started ($SiteProbeTask)"
}

$CapacityTask = 'VisualSVN-Console-CapacityWatch'
$capacityScript = Join-Path $InstallRoot 'deploy\capacity-check.ps1'
if (Test-Path $capacityScript) {
    $capacityAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$capacityScript`""
    $capacityTrigger = New-ScheduledTaskTrigger -Daily -At 7:30am
    $capacityPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    $capacitySettings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
        -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
    if (Get-ScheduledTask -TaskName $CapacityTask -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $CapacityTask -Confirm:$false
    }
    Register-ScheduledTask -TaskName $CapacityTask -Action $capacityAction -Trigger $capacityTrigger -Principal $capacityPrincipal -Settings $capacitySettings | Out-Null
    Write-Step "Capacity watch task registered ($CapacityTask)"
}

$WatchdogTask = 'VisualSVN Admin Console Watchdog'
$watchdog = Join-Path $InstallRoot 'deploy\watchdog.ps1'
if (Test-Path $watchdog) {
    try {
        if (-not [System.Diagnostics.EventLog]::SourceExists('VisualSVN Admin Console')) {
            New-EventLog -LogName Application -Source 'VisualSVN Admin Console'
        }
    } catch { }
    # 旧版本重复安装可能留下多个 -Loop 门狗进程：先清干净，再注册单实例任务，
    # 否则多个门控会互相抢着重启控制台，造成 503 重启风暴。
    Get-CimInstance Win32_Process -Filter "Name='powershell.exe'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -match 'watchdog\.ps1' } |
        ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    $wdAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$watchdog`" -Port $Port -Loop"
    # The supervisor itself loops every 10s; Task Scheduler only starts it at boot.
    $wdTrigger = New-ScheduledTaskTrigger -AtStartup
    $wdPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    if (Get-ScheduledTask -TaskName $WatchdogTask -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $WatchdogTask -Confirm:$false
    }
    $wdSettings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $WatchdogTask -Action $wdAction -Trigger $wdTrigger -Principal $wdPrincipal -Settings $wdSettings | Out-Null
    Start-ScheduledTask -TaskName $WatchdogTask
    Write-Step "Watchdog task registered and started ($WatchdogTask)"
}

# -------------------------------------------------------- quality judge task
# 「提交规范」页的待判定条目全靠这个任务批量判定。rc28 前安装器既不复制 tools 也
# 不建任务，生产上 commit_quality 表因此一直是 0 行、页面永远显示“待判定”。
# 默认 -QualityJudgeBackend config：worker 不带 --backend，由 quality-llm.json 决定走
# rules 还是 llm（有模型配置且模式 auto 就用 llm）。显式传 rules/llm 可强制覆盖；
# 升级默认 config，避免覆盖现场已启用的 LLM 判定（rc61）。
$QualityTask = 'VisualSVN Admin Console Quality Judge'
$QualityLog = Join-Path $DataDir 'logs\quality-judge.log'
$InstallLog = Join-Path $DataDir 'logs\install.log'
try {
    if ($SkipQualityJudge) {
        # Idempotent for labs: a re-install with this switch also removes a task left
        # by an earlier install, so the machine really stops judging.
        if (Get-ScheduledTask -TaskName $QualityTask -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $QualityTask -Confirm:$false
            Write-Step "Quality judge task removed (-SkipQualityJudge) ($QualityTask)"
        } else {
            Write-Step 'Quality judge task skipped (-SkipQualityJudge)'
        }
    } else {
        $qualityScript = Join-Path $InstallRoot 'tools\quality-judge.ps1'
        if (-not (Test-Path -LiteralPath $qualityScript)) {
            throw "找不到质量判定脚本：$qualityScript"
        }
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $QualityLog) | Out-Null
        $backendArg = if ($QualityJudgeBackend -eq 'config') { '' } else { " -Backend $QualityJudgeBackend" }
        $qualityAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument (
            "-NoProfile -ExecutionPolicy Bypass -File `"$qualityScript`"$backendArg -Limit 100 " +
            "-ConsoleUrl `"http://127.0.0.1:$Port`" -DataDir `"$DataDir`" " +
            "-Python `"$Python`" -LogPath `"$QualityLog`"")
        # 开机触发器（一启动就跑一次）+ Once 触发器每 10 分钟重复（duration 留空 =
        # 无限重复）。AtStartup 触发器本身不支持重复，所以两个触发器并用。
        $qualityTrigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).AddMinutes(1)) `
            -RepetitionInterval (New-TimeSpan -Minutes 10)
        $qualityBootTrigger = New-ScheduledTaskTrigger -AtStartup
        $qualityPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
        $qualitySettings = New-ScheduledTaskSettingsSet -StartWhenAvailable `
            -ExecutionTimeLimit (New-TimeSpan -Minutes 15) `
            -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5)
        if (Get-ScheduledTask -TaskName $QualityTask -ErrorAction SilentlyContinue) {
            Unregister-ScheduledTask -TaskName $QualityTask -Confirm:$false
        }
        Register-ScheduledTask -TaskName $QualityTask -Action $qualityAction `
            -Trigger @($qualityTrigger, $qualityBootTrigger) `
            -Principal $qualityPrincipal -Settings $qualitySettings | Out-Null
        Write-Step "Quality judge task registered: every 10 min, backend=$QualityJudgeBackend ($QualityTask)"
        Write-Step "Quality judge log: $QualityLog"
    }
} catch {
    # A task registration failure must not abort the console install, but it must be
    # loud: this is exactly the silent failure the page showed for weeks.
    Write-Warn "注册质量判定计划任务失败：$($_.Exception.Message)"
}
try {
    $qualityState = if ($SkipQualityJudge) { 'skipped' } else { 'registered' }
    $installLine = "[{0}] quality-judge task={1} task_name='{2}' interval_minutes=10 backend=rules limit=100 log='{3}'" -f `
        (Get-Date -Format 'o'), $qualityState, $QualityTask, $QualityLog
    [System.IO.File]::AppendAllText($InstallLog, $installLine + "`r`n", (New-Object System.Text.UTF8Encoding($false)))
} catch { Write-Warn "写安装日志失败：$($_.Exception.Message)" }


try {
    $manifestScript = Join-Path $InstallRoot 'deploy\version-manifest.ps1'
    if (Test-Path $manifestScript) {
        # 清单必须描述本机真实布局：生产/验收机的仓库与数据都在 D:，脚本里写死的
        # C: 路径会读错库、报错仓库根；输出写到 $DataDir（控制台读的第一个候选位置）。
        $adminDir = 'C:\ProgramData\VisualSVN Server\admin'
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $manifestScript `
            -OutJson (Join-Path $DataDir 'version-manifest.json') `
            -OutMarkdown (Join-Path $DataDir 'version-manifest.md') `
            -DataDir $DataDir -InstallRoot $InstallRoot -ReposRoot $ReposRoot `
            -Python $Python -DbBackupDir $DbBackupDir -PreviousRoot $PreviousRoot | Out-Null
        if ((Test-Path (Join-Path $DataDir 'version-manifest.json')) -and (Test-Path $adminDir)) {
            Copy-Item (Join-Path $DataDir 'version-manifest.json') (Join-Path $adminDir 'version-manifest.json') -Force -ErrorAction SilentlyContinue
            Copy-Item (Join-Path $DataDir 'version-manifest.md') (Join-Path $adminDir 'version-manifest.md') -Force -ErrorAction SilentlyContinue
        }
        Write-Step "Version manifest refreshed ($DataDir)"
    }
} catch { Write-Warn "version manifest refresh failed: $_" }

# ------------------------------------------------------------ restart apache
if (Get-ScheduledTask -TaskName $BackupTask -ErrorAction SilentlyContinue) {
    Write-Step 'Running initial console DB backup'
    Start-ScheduledTask -TaskName $BackupTask
    Start-Sleep -Seconds 8
    $backupInfo = Get-ScheduledTaskInfo -TaskName $BackupTask
    Write-Step ("Initial DB backup LastResult=" + $backupInfo.LastTaskResult)
}

Write-Step 'Restarting VisualSVN Server'
Restart-Service VisualSVNServer -Force
Start-Sleep -Seconds 4

# ------------------------------------------------------------- smoke test
Write-Step 'Smoke test'
$listening = $false
for ($i = 0; $i -lt 12; $i++) {
    $conn = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    if ($conn) { $listening = $true; break }
    Start-Sleep -Seconds 1
}
if ($listening) {
    $code = & curl.exe -s -o NUL -w '%{http_code}' "http://localhost:$Port/admin/api/me" 2>$null
    Write-Host "     console listening on 127.0.0.1:$Port, unauthenticated request -> HTTP $code (401 expected)" -ForegroundColor DarkGray
} else {
    Write-Warn "控制台未在端口 $Port 监听，请检查计划任务'$TaskName'与 $DataDir\console.log"
}
try {
    $smokeLogin = if ($DirectMode) { "http://127.0.0.1:$Port/login" } elseif ($BasicMode) { 'http://127.0.0.1/!/' } else { 'http://127.0.0.1/login' }
    $loginStatus = (& curl.exe -s -o NUL -w '%{http_code}' --max-time 15 $smokeLogin) 2>$null
    $loginStatus = "$loginStatus".Trim()
    # NativeShell 用 Basic 认证：匿名访问 /!/ 返回 401 是正常挑战，不是安装失败。
    if ($BasicMode -and $loginStatus -eq '401') {
        Write-Host "     Apache /!/ -> HTTP 401 (Basic auth challenge, expected)" -ForegroundColor DarkGray
    } elseif ($loginStatus -notin @('200', '302')) {
        Write-Warn "Apache smoke returned $loginStatus (check httpd-admin-error.log / console log)"
    } else {
        Write-Host "     Apache smoke -> HTTP $loginStatus" -ForegroundColor DarkGray
    }
} catch {
    Write-Warn "Apache /login smoke failed: $($_.Exception.Message)"
}

# The console creates admin.db on first start; make sure the requested
# superadmin really ended up in it (a BOM in bootstrap.json used to break this).
$role = ''
for ($i = 0; $i -lt 20; $i++) {
    $role = (& $Python -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); r=c.execute('select role from admins where lower(username)=lower(?)',(sys.argv[2],)).fetchone(); print(r[0] if r else 'none')" (Join-Path $DataDir 'admin.db') $SuperAdmin 2>$null | Out-String).Trim()
    if ($role -and $role -ne 'none') { break }
    Start-Sleep -Seconds 1
}
if ($role -ne 'superadmin') {
    throw "安装后未找到超级管理员「$SuperAdmin」（数据库返回：$role）。请检查 $DataDir\bootstrap.json 与 $DataDir\console.log"
}
Write-Host "     superadmin verified: $SuperAdmin" -ForegroundColor DarkGray

if ($DbBeforeJson) {
    $DbAfterJson = (& $Python -c "import sqlite3,sys,json; c=sqlite3.connect(sys.argv[1]); print(json.dumps({'admins': c.execute('select count(*) from admins').fetchone()[0], 'audit': c.execute('select count(*) from audit').fetchone()[0]}))" $DbFile 2>$null | Out-String).Trim()
    if (-not $DbAfterJson) {
        throw "安装后无法读取 $DbFile，请在继续使用前检查数据目录"
    }
    $before = $DbBeforeJson | ConvertFrom-Json
    $after = $DbAfterJson | ConvertFrom-Json
    if ($after.admins -lt $before.admins) {
        throw "安装后发现控制台数据减少（之前 $DbBeforeJson，现在 $DbAfterJson）；请立即从 $BackupRoot\admin.db 恢复"
    }
    Write-Step "Console database intact: admins $($before.admins) -> $($after.admins), audit $($before.audit) -> $($after.audit)"
}
Write-Host "  数据库:   保留原有 admin.db（不重建）" -ForegroundColor DarkGray

# Post-install verify: wrapper env lines, token <-> Apache config, config.js,
# health and direct /me. Catches the D:/C: + wrapper issues that only show up
# on production, before the operator opens the browser.
if (-not $DirectMode) {
    $verifyScript = Join-Path $InstallRoot 'deploy\verify-install.ps1'
    if (Test-Path $verifyScript) {
        Start-Sleep -Seconds 2
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $verifyScript `
            -InstallRoot $InstallRoot -DataDir $DataDir -Port $Port -User $SuperAdmin
        if ($LASTEXITCODE -ne 0) {
            throw "安装后自检失败（见上方 PASS/FAIL）。请把输出发给管理员；数据目录 $DataDir 未受影响。"
        }
    }
}

Write-Host ''
# 基线日只落一次（用户裁决 2026-11-26：频繁重装升级不得刷新基线，
# 以"提交卫生功能第一次装到本机"为准）。脚本内部幂等：已有基线则只读不写。
$baselineScript = Join-Path $InstallRoot 'deploy\quality-baseline.py'
if ((-not $SkipQualityJudge) -and (Test-Path -LiteralPath $baselineScript) -and $Python -and (Test-Path $Python)) {
    try {
        & $Python $baselineScript --data-dir $DataDir 2>&1 | ForEach-Object { Write-Step "baseline: $_" }
        if ($LASTEXITCODE -ne 0) { Write-Warn "基线落库返回 $LASTEXITCODE（不阻断安装）" }
    } catch {
        Write-Warn "基线落库失败：$($_.Exception.Message)"
    }
}

Write-Host '安装完成' -ForegroundColor Green
if ($DirectMode) { Write-Host "  管理台:  http://<服务器>:$Port/" -ForegroundColor Green } elseif ($NativeShell) { Write-Host "  管理台:  http://<服务器>/!/#/info （Basic 登录）" -ForegroundColor Green } elseif ($BasicMode) { Write-Host "  管理台:  http://<服务器>/info （Basic 登录）" -ForegroundColor Green } else { Write-Host "  管理台:  http://<服务器>/" -ForegroundColor Green }
Write-Host "  门户:    http://<服务器>/" -ForegroundColor Green
Write-Host "  应用目录: $InstallRoot" -ForegroundColor DarkGray
Write-Host "  数据目录: $DataDir" -ForegroundColor DarkGray
Write-Host "  备份:     $BackupRoot" -ForegroundColor DarkGray
Write-Host "  超级管理员: $SuperAdmin" -ForegroundColor DarkGray
if ($SkipQualityJudge) {
    Write-Host "  提交规范判定: 已跳过计划任务（-SkipQualityJudge），页面会一直显示待判定" -ForegroundColor Yellow
} else {
    Write-Host "  提交规范判定: 每 10 分钟 rules 后端（零依赖），日志 $QualityLog" -ForegroundColor DarkGray
    Write-Host "  模型判定（可选）: 现场管理员运行 $InstallRoot\tools\configure-quality-llm.ps1，" -ForegroundColor DarkGray
    Write-Host "                    或设置 QUALITY_LLM_API_KEY 等环境变量；不配则保持 rules" -ForegroundColor DarkGray
}
