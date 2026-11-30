# install-revprop-hook.ps1 — 给仓库安装 pre-revprop-change 钩子（允许管理员改写 svn:log）。
#
# 定位：-ReposRoot 下每个含 format 文件的仓库 -> <repo>\hooks；也支持 -HooksRoot（VisualSVN 全局 hooks 目录）。
# 已存在的 pre-revprop-change.* 先改名 .bak-<时间戳> 备份，再写 .cmd 转发到 revprop-guard.ps1。
# 安装后自检 4 种情况（合法管理员放行 / 非管理员拒绝 / 非 svn:log 拒绝 / 自身异常拒绝）。
#
# 分批上线（生产必须按此顺序）：先 -Repo <测试仓> 验收，再 -Repo <正式仓> 验证，最后不带 -Repo 全量。
#
# 用法（管理员）：
#   .\install-revprop-hook.ps1 -ReposRoot D:\SVNRepo -DryRun
#   .\install-revprop-hook.ps1 -ReposRoot D:\SVNRepo -DataDir D:\VSAdminData -Repo hook-test
#   .\install-revprop-hook.ps1 -ReposRoot D:\SVNRepo -DataDir D:\VSAdminData
#   .\install-revprop-hook.ps1 -ReposRoot D:\SVNRepo -Repo hook-test -Rollback
#
# 退出码：0 = 安装并自检通过；1 = 定位/写入/自检失败；2 = -DryRun 且计划可执行。
# 安全：只做「改名备份 + 写 .cmd + 复制守卫」，不删除任何文件；-Rollback 把当前钩子改名 .rolledback-<戳>
#       后把最近的 .bak-<戳> 还原，可反复执行，天然可逆。
[CmdletBinding()]
param(
    [string]$ReposRoot = 'D:\SVNRepo',
    [string]$HooksRoot = '',
    [string]$DataDir = '',
    [string]$AdminGroup = 'Administrators',
    [string]$ConsoleUrl = 'http://127.0.0.1:8099',
    # console：生产 HTTP 形态（按 SVN 用户名查控制台）；local：file:// 开发/回归（按 Windows 组）
    [ValidateSet('console', 'local')][string]$AuthMode = 'console',
    # 钩子运行账户（HTTP 部署 = VisualSVN 服务账户）。留空自动探测；探测不到给出 WARN。
    [string]$HookServiceAccount = '',
    [string[]]$Repo = @(),
    [switch]$Rollback,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

function Get-FileSha256([string]$Path) {
    # Windows PowerShell 5.1 在部分机器上自动加载模块失败会找不到 Get-FileSha256，这里直接用 .NET。
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [IO.File]::OpenRead($Path)
        try { return ([System.BitConverter]::ToString($sha.ComputeHash($stream)) -replace '-', '').ToLower() }
        finally { $stream.Dispose() }
    } finally { $sha.Dispose() }
}

function Write-Step([string]$Text) { Write-Host "[*] $Text" }
function Write-Ok([string]$Text)   { Write-Host "[PASS] $Text" -ForegroundColor Green }
function Write-Warn2([string]$Text){ Write-Host "[WARN] $Text" -ForegroundColor Yellow }
function Fail([string]$Text)       { Write-Host "[FAIL] $Text" -ForegroundColor Red; exit 1 }

function Resolve-HookServiceAccount([string]$Override) {
    # 钩子由 VisualSVN 服务进程 fork，运行账户 = 服务账户（生产上多为 NetworkService）。
    # 它不是 Administrators，读不到 install.ps1 收紧到 SYSTEM/Administrators 的 worker token，
    # 也写不了审计日志；不显式授权时 console 授权会 fail-closed 拒绝所有人。
    if ($Override) { return $Override }
    try {
        $svc = Get-CimInstance Win32_Service -Filter "Name='VisualSVNServer'" -ErrorAction Stop
        if ($svc -and $svc.StartName) { return [string]$svc.StartName }
    } catch { }
    return ''
}

function Get-AccountSid([string]$Account) {
    # 本地化账户名在不同系统/语言上写法不一，授权统一用 SID（icacls 支持 *S-1-5-xx）。
    $known = @{
        'NT AUTHORITY\NetworkService' = 'S-1-5-20'
        'NT AUTHORITY\NETWORK SERVICE' = 'S-1-5-20'
        'NT AUTHORITY\LocalService' = 'S-1-5-19'
        'NT AUTHORITY\LOCAL SERVICE' = 'S-1-5-19'
        'NT AUTHORITY\SYSTEM' = 'S-1-5-18'
    }
    if ($known.ContainsKey($Account)) { return ('*' + $known[$Account]) }
    try {
        $sid = (New-Object System.Security.Principal.NTAccount($Account)).Translate(
            [System.Security.Principal.SecurityIdentifier]).Value
        return ('*' + $sid)
    } catch { return '' }
}

function Grant-HookRuntimeAccess([string]$TargetDataDir, [string]$ServiceAccount) {
    # 最小授权：数据目录只给遍历（X，不列目录、不读 admin.db），token 文件只给读，
    # logs 目录给修改（审计追加）。缺任意一项，HTTP 部署就会 fail-closed 或丢审计。
    if (-not $TargetDataDir) {
        Write-Warn2 '未指定 -DataDir，跳过钩子运行账户授权（HTTP + 服务账户部署会 fail-closed）'
        return $false
    }
    if (-not $ServiceAccount) {
        Write-Warn2 '未检测到 VisualSVN 服务账户，跳过钩子运行账户授权（生产请用 -HookServiceAccount 指定）'
        return $false
    }
    $grantee = Get-AccountSid $ServiceAccount
    if (-not $grantee) { Write-Warn2 ("无法解析服务账户 SID：" + $ServiceAccount); return $false }
    $tokenPath = Join-Path $TargetDataDir 'quality-worker-token.txt'
    $logsDir = Join-Path $TargetDataDir 'logs'
    try {
        if (-not (Test-Path -LiteralPath $logsDir)) { New-Item -ItemType Directory -Path $logsDir -Force | Out-Null }
        & icacls.exe $TargetDataDir /grant "${grantee}:(X)" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "icacls 数据目录遍历授权失败（exit $LASTEXITCODE）" }
        & icacls.exe $logsDir /grant "${grantee}:(OI)(CI)(M)" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "icacls 审计目录授权失败（exit $LASTEXITCODE）" }
        if (Test-Path -LiteralPath $tokenPath) {
            & icacls.exe $tokenPath /grant "${grantee}:(R)" | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "icacls token 文件授权失败（exit $LASTEXITCODE）" }
        } else {
            Write-Warn2 ("worker token 不存在：" + $tokenPath + "（钩子将 fail-closed；先安装控制台生成 token）")
        }
        Write-Ok ("钩子运行账户授权：" + $ServiceAccount + " 可遍历数据目录、读 worker token、写审计日志")
        return $true
    } catch {
        Write-Warn2 ("钩子运行账户授权失败：" + $_.Exception.Message)
        return $false
    }
}

$stamp = (Get-Date).ToString('yyyyMMdd-HHmmss')

# -DataDir 决定钩子的审计/token 落点；显式参数 > 环境变量 > 生产默认 > 空（守卫自己回退）。
$resolvedData = $DataDir
if (-not $resolvedData -and $env:VSVSN_ADMIN_DATA) { $resolvedData = $env:VSVSN_ADMIN_DATA }
if (-not $resolvedData -and (Test-Path 'D:\VSAdminData')) { $resolvedData = 'D:\VSAdminData' }

# ---- 定位仓库 ----
function Resolve-RepoTargets {
    if ($HooksRoot) {
        if (-not (Test-Path -LiteralPath $HooksRoot)) { Fail "hooks 目录不存在：$HooksRoot" }
        return @($HooksRoot)
    }
    if (-not (Test-Path -LiteralPath $ReposRoot)) { Fail "仓库根不存在：$ReposRoot（用 -ReposRoot 指定）" }
    $all = @(Get-ChildItem -LiteralPath $ReposRoot -Directory |
        Where-Object { Test-Path (Join-Path $_.FullName 'format') })
    if (-not $all -or $all.Count -eq 0) { Fail "在 $ReposRoot 下没有找到任何 SVN 仓库（含 format 文件），请确认路径" }
    if ($Repo -and $Repo.Count -gt 0) {
        $picked = @()
        foreach ($name in $Repo) {
            $hit = $all | Where-Object { $_.Name -eq $name -or $_.FullName -eq (Resolve-Path -LiteralPath $name -ErrorAction SilentlyContinue) }
            if (-not $hit) { Fail "指定的仓库不存在或不是仓库：$name" }
            $picked += $hit
        }
        return @($picked | ForEach-Object { Join-Path $_.FullName 'hooks' })
    }
    return @($all | ForEach-Object { Join-Path $_.FullName 'hooks' })
}

$targets = Resolve-RepoTargets
Write-Step ("目标 hooks 目录数：" + $targets.Count)

$deployDir = Split-Path -Parent $PSCommandPath
$guard = Join-Path $deployDir 'revprop-guard.ps1'
if (-not $Rollback) {
    if (-not (Test-Path -LiteralPath $guard)) { Fail "找不到守卫脚本：$guard（请先解压完整发布包）" }
}

# ---- 生成的 .cmd：显式带 -DataDir，避免钩子进程环境里拿不到数据目录 ----
$dataArg = ' -AuthMode ' + $AuthMode + ' -ConsoleUrl "' + $ConsoleUrl + '"'
if ($resolvedData) { $dataArg += ' -DataDir "' + $resolvedData + '"' }
$dataArg += ' -AdminGroup "' + $AdminGroup + '"'
$cmdLines = @(
    '@echo off',
    'rem pre-revprop-change: allow admins only, audit + fail-closed. generated by install-revprop-hook.ps1.',
    # 括号不可省：逗号优先级高于 +，少一层括号会把 -DataDir 拼成独立数组元素，
    # 写出的 .cmd 多出一行 "-DataDir ..."，cmd 以 9009 拒绝所有 svn:log 改写。
    ('powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "%~dp0revprop-guard.ps1" -RepoPath "%~1" -Revision "%~2" -User "%~3" -PropName "%~4" -Action "%~5"' + $dataArg),
    'exit /b %ERRORLEVEL%'
)
$cmdText = ($cmdLines -join "`r`n") + "`r`n"

# 生成物自检：4 行固定结构（@echo off / rem / 转发命令 / exit）。转发命令必须单行，
# 因为 cmd.exe 会把续行当成新命令；安装后自检直接调守卫，发现不了这类 .cmd 结构错误。
if ($cmdLines.Count -ne 4 -or $cmdLines[2] -notmatch '-Action "%~5"') {
    Fail ("生成的 pre-revprop-change.cmd 结构异常（$($cmdLines.Count) 行），拒绝继续安装")
}

# ---- 钩子运行账户授权：HTTP 部署必须，否则钩子读不到 token、写不了审计 ----
$aclFailed = $false
if (-not $Rollback -and -not $DryRun) {
    $hookAccount = Resolve-HookServiceAccount $HookServiceAccount
    if ($hookAccount) {
        Write-Step ("钩子运行账户：" + $hookAccount)
        if (-not (Grant-HookRuntimeAccess $resolvedData $hookAccount)) { $aclFailed = $true }
    }
}

# ---- 回滚模式：把当前钩子移开，还原装钩子前那一批 .bak ----
if ($Rollback) {
    $restored = 0; $failed = 0
    foreach ($hooksDir in $targets) {
        if (-not (Test-Path -LiteralPath $hooksDir)) { Write-Warn2 "跳过（无 hooks 目录）：$hooksDir"; continue }
        $baks = @(Get-ChildItem -LiteralPath $hooksDir -File |
            Where-Object { $_.Name -like 'pre-revprop-change.*.bak-*' -and $_.Name -notlike '*.tmpl.bak-*' } |
            Sort-Object LastWriteTime)
        if ($baks.Count -eq 0) {
            # 该仓原本没有钩子：回滚 = 把我们装的 .cmd/守卫改名移开，恢复「无钩子」状态
            $cmdPath0 = Join-Path $hooksDir 'pre-revprop-change.cmd'
            $guardPath0 = Join-Path $hooksDir 'revprop-guard.ps1'
            if ((Test-Path -LiteralPath $cmdPath0) -and ((Get-Content -LiteralPath $cmdPath0 -Raw) -match 'install-revprop-hook\.ps1')) {
                if ($DryRun) { Write-Step "将移除（原本无钩子）：$cmdPath0"; continue }
                Move-Item -LiteralPath $cmdPath0 -Destination ($cmdPath0 + ".rolledback-$stamp") -Force
                if (Test-Path -LiteralPath $guardPath0) { Move-Item -LiteralPath $guardPath0 -Destination ($guardPath0 + ".rolledback-$stamp") -Force }
                Write-Ok ("已回滚为无钩子状态：$hooksDir")
                $restored++
            } else {
                Write-Warn2 "跳过（无 .bak 且当前不是本安装器写入的钩子）：$hooksDir"
            }
            continue
        }
        $latest = $baks[0]
        # 一次安装会把当时所有活动钩子（如 .cmd + .bat）各备份一份、共用同一个时间戳。
        # 回滚要还原的是"装钩子前"的那一整批，而不是其中一个，否则多钩子仓只恢复一半。
        $bakStamp = if ($latest.Name -match '\.bak-([0-9-]+)$') { $Matches[1] } else { '' }
        $restoreSet = @($baks | Where-Object { $bakStamp -and $_.Name -like "*.bak-$bakStamp" })
        $restoreNames = @($restoreSet | ForEach-Object { Split-Path -Leaf ($_.FullName -replace '\.bak-[0-9-]+$', '') })
        Write-Step ("还原装钩子前的备份批次（$bakStamp）：" + ($restoreNames -join ', '))
        if ($DryRun) {
            foreach ($n in $restoreNames) { Write-Step ("将还原：$n") }
            continue
        }
        try {
            # .tmpl 是 svnadmin create 自带的示例模板，不是活动钩子；.rolledback-* 是历史回滚残留，
            # 都不能当"当前钩子"再改名，否则每装一次就多出一层 .bak/.rolledback 套娃。
            $current = @(Get-ChildItem -LiteralPath $hooksDir -File |
                Where-Object { $_.Name -like 'pre-revprop-change.*' -and $_.Name -notlike '*.bak-*' -and $_.Name -notlike '*.tmpl' -and $_.Name -notlike '*.rolledback-*' })
            foreach ($cur in $current) { Move-Item -LiteralPath $cur.FullName -Destination ($cur.FullName + ".rolledback-$stamp") -Force }
            foreach ($bak in $restoreSet) {
                Move-Item -LiteralPath $bak.FullName -Destination ($bak.FullName -replace '\.bak-[0-9-]+$', '') -Force
            }
            $guardDst = Join-Path $hooksDir 'revprop-guard.ps1'
            if (Test-Path -LiteralPath $guardDst) { Move-Item -LiteralPath $guardDst -Destination ($guardDst + ".rolledback-$stamp") -Force }
            Write-Ok ("已回滚：$hooksDir（还原 " + ($restoreNames -join ', ') + "）")
            $restored++
        } catch {
            Write-Warn2 ("回滚失败：$hooksDir — " + $_.Exception.Message); $failed++
        }
    }
    if ($DryRun) { Write-Step 'DryRun：未修改任何文件'; exit 2 }
    Write-Host ("回滚完成：成功 $restored 个，失败 $failed 个")
    if ($failed -gt 0) { exit 1 }
    exit 0
}

# ---- 安装模式 ----
$guardHash = (Get-FileSha256 -Path $guard)
$installed = 0; $skipped = 0; $guardUpdated = 0; $failed = 0; $failures = @()
foreach ($hooksDir in $targets) {
    $cmdPath = Join-Path $hooksDir 'pre-revprop-change.cmd'
    $guardDst = Join-Path $hooksDir 'revprop-guard.ps1'
    try {
        # 幂等：内容与守卫一致则跳过，避免每次重跑产生无意义 .bak 与文件抖动
        if ((Test-Path -LiteralPath $cmdPath) -and (Test-Path -LiteralPath $guardDst)) {
            $expectedBytes = [Text.Encoding]::ASCII.GetBytes($cmdText)
            $actualBytes = [IO.File]::ReadAllBytes($cmdPath)
            $sameCmd = ($expectedBytes.Length -eq $actualBytes.Length)
            if ($sameCmd) { for ($i = 0; $i -lt $expectedBytes.Length; $i++) { if ($expectedBytes[$i] -ne $actualBytes[$i]) { $sameCmd = $false; break } } }
            $sameGuard = ((Get-FileSha256 -Path $guardDst) -eq $guardHash)
            if ($sameCmd -and $sameGuard) { $skipped++; continue }
            if ($sameCmd -and -not $sameGuard) {
                # 守卫脚本单独升级（包更新）：只替换 revprop-guard.ps1，
                # 不再把已经正确的 .cmd 备份改名，避免批量更新产生上千个无意义 .bak。
                if (-not $DryRun) {
                    Copy-Item -LiteralPath $guard -Destination $guardDst -Force
                }
                $guardUpdated++
                continue
            }
        }
        if (-not (Test-Path -LiteralPath $hooksDir)) {
            if ($DryRun) { Write-Step "将创建目录：$hooksDir" } else { New-Item -ItemType Directory -Path $hooksDir -Force | Out-Null }
        }
        $existing = @()
        if (Test-Path -LiteralPath $hooksDir) {
            # 只备份真正的活动钩子：*.tmpl 是 svnadmin create 的示例模板（SVN 不执行），
            # *.rolledback-* 是历史回滚残留；把它们当旧钩子改名会让 .bak 随每次安装越堆越多。
            $existing = Get-ChildItem -LiteralPath $hooksDir -File |
                Where-Object { $_.Name -like 'pre-revprop-change.*' -and $_.Name -notlike '*.bak-*' -and $_.Name -notlike '*.tmpl' -and $_.Name -notlike '*.rolledback-*' }
        }
        foreach ($old in $existing) {
            $backup = "$($old.FullName).bak-$stamp"
            if ($DryRun) { Write-Step "将备份：$($old.FullName) -> $backup" }
            else { Move-Item -LiteralPath $old.FullName -Destination $backup -Force }
        }
        if ($DryRun) {
            Write-Step "将写入：$cmdPath（转发 revprop-guard.ps1）"
            Write-Step "将复制：$guard -> $guardDst"
            continue
        }
        Copy-Item -LiteralPath $guard -Destination $guardDst -Force
        [IO.File]::WriteAllText($cmdPath, $cmdText, (New-Object System.Text.ASCIIEncoding))
        $installed++
    } catch {
        $failed++
        $failures += ("$hooksDir :: " + $_.Exception.Message)
    }
}
if ($DryRun) {
    Write-Step ("DryRun：目标 " + $targets.Count + " 个（未修改任何文件）")
    exit 2
}
Write-Host ("安装结果：写入 $installed 个，仅升级守卫 $guardUpdated 个，已是最新跳过 $skipped 个，失败 $failed 个")
if ($failures.Count -gt 0) { $failures | Select-Object -First 10 | ForEach-Object { Write-Warn2 $_ } }

# ---- 自检：4 种情况（不依赖真实仓库，任何安装后都必须过）----
$tmpLog = Join-Path $env:TEMP ("revprop-audit-" + [guid]::NewGuid().ToString('N') + '.log')
$env:VSVSN_REVPROP_AUDIT_LOG = $tmpLog
function Invoke-Guard([string[]]$GuardArgs) {
    # 守卫拒绝时会往 stderr 写原因；$ErrorActionPreference='Stop' 下 PowerShell 会把
    # 原生命令的 stderr 当终止性错误，自检的"预期拒绝"就变成脚本崩溃，这里临时放开。
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass `
            -File $guard @GuardArgs 2>&1
        return @{ code = $LASTEXITCODE; output = ($out | Out-String) }
    } finally {
        $ErrorActionPreference = $prev
    }
}

$checks = @(
    @{ name = '合法 svn:log + 管理员 -> 放行'; args = @('-Simulate', '-SimulateMember', 'yes', '-PropName', 'svn:log'); expect = 0 },
    @{ name = '非管理员 -> 拒绝'; args = @('-Simulate', '-SimulateMember', 'no', '-PropName', 'svn:log'); expect = 1 },
    @{ name = '非 svn:log -> 拒绝'; args = @('-Simulate', '-SimulateMember', 'yes', '-PropName', 'svn:author'); expect = 1 },
    @{ name = '守卫自身异常 -> 拒绝'; args = @('-Simulate', '-SimulateMember', 'yes', '-PropName', 'svn:log', '-MaxNewLogBytes', '-1'); expect = 1 }
)
$selfFailed = 0
foreach ($check in $checks) {
    $result = Invoke-Guard $check.args
    if ($result.code -eq $check.expect) { Write-Ok $check.name }
    else { Write-Warn2 ("自检失败：" + $check.name + " exit=" + $result.code); $selfFailed++ }
}
if (-not (Test-Path -LiteralPath $tmpLog)) {
    Write-Warn2 '自检没有写出审计日志'
    $selfFailed++
} else {
    $content = Get-Content -LiteralPath $tmpLog -Raw -ErrorAction SilentlyContinue
    if ($content -match 'new_log_sha256' -and $content -match 'actor') { Write-Ok '审计日志已写入（JSON lines）' }
    else { Write-Warn2 '审计日志内容不完整'; $selfFailed++ }
    Remove-Item -LiteralPath $tmpLog -Force -ErrorAction SilentlyContinue
}
Remove-Item Env:\VSVSN_REVPROP_AUDIT_LOG -ErrorAction SilentlyContinue

if ($failed -gt 0 -or $selfFailed -gt 0 -or $aclFailed) {
    Write-Host ("[FAIL] 安装/自检失败：写入失败 $failed 个，自检失败 $selfFailed 项，运行账户授权失败：" + $(if ($aclFailed) { '是' } else { '否' })) -ForegroundColor Red
    exit 1
}
Write-Ok '安装完成，自检全部通过'
exit 0
