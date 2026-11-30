# revprop-guard.ps1 — 允许改写 svn:log 的钩子守卫（fail-closed）。
#
# 由 install-revprop-hook.ps1 写入的 pre-revprop-change.cmd 转发调用。
# 规则：
#   * 只允许 propname=svn:log；svn:author / svn:date 等一律拒绝；
#   * 改日志的人必须是管理员组成员（默认 Administrators，可用 -AdminGroup 配置）；
#   * 每次放行都追加审计（JSON lines）到数据目录 logs\revprop-audit.log，并尽力 POST
#     控制台 /admin/api/audit/revprop（失败不阻断，钩子不能把管理员卡死）；
#   * 任何自身异常 → 拒绝（exit 1）并输出中文原因。
#
# pre-revprop-change 的参数（SVN 1.8+，Windows 批处理转发）：
#   %1 仓库路径  %2 修订号  %3 用户  %4 属性名  %5 动作(M/D/A)
# 新日志全文从 stdin 读入；旧日志用 svnlook log 读取（失败只记空 SHA）。
[CmdletBinding()]
param(
    [string]$RepoPath = '',
    [string]$Revision = '',
    [string]$User = '',
    [string]$PropName = '',
    [string]$Action = '',
    [string]$AdminGroup = 'Administrators',
    # console：按 SVN 用户名查控制台角色（生产 HTTP/服务账户必需）
    # local：按 Windows 组成员判定（仅 DirectMode/file:// 开发自测用）
    [ValidateSet('console', 'local')][string]$AuthMode = 'console',
    [string]$DataDir = '',
    [string]$ConsoleUrl = 'http://127.0.0.1:8099',
    [int]$MaxNewLogBytes = 1048576,
    # 自检/单测用：跳过真实组成员判定，直接指定模拟结果；不写控制台、不读 svnlook
    [switch]$Simulate,
    [ValidateSet('yes', 'no')][string]$SimulateMember = 'no',
    # 与公司旧策略一致：管理员之外，修订作者本人也可以改写自己的日志
    [bool]$AllowAuthorSelf = $true,
    # 仅测试用：跳过 svnlook，直接指定修订作者
    [string]$RevisionAuthorOverride = ''
)

$ErrorActionPreference = 'Stop'

function Write-Audit([string]$Text) {
    Write-Host "[revprop] $Text"
}

function Get-Sha256Hex([string]$Text) {
    if ($null -eq $Text) { return '' }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes($Text)
        return ([System.BitConverter]::ToString($sha.ComputeHash($bytes)) -replace '-', '').ToLower()
    } finally {
        $sha.Dispose()
    }
}

function Resolve-DataDir {
    if ($DataDir) { return $DataDir }
    if ($env:VSVSN_ADMIN_DATA) { return $env:VSVSN_ADMIN_DATA }
    if (Test-Path 'D:\VSAdminData') { return 'D:\VSAdminData' }
    return (Join-Path $env:LOCALAPPDATA 'vsadmin-dev')
}

function Resolve-AuditLogPath {
    if ($env:VSVSN_REVPROP_AUDIT_LOG) { return $env:VSVSN_REVPROP_AUDIT_LOG }
    return (Join-Path (Join-Path (Resolve-DataDir) 'logs') 'revprop-audit.log')
}

function Get-WorkerToken {
    # 与 backend/quality_config.py worker_token() 同序：显式值 > 显式文件 > 数据目录文件。
    $token = $env:VSVSN_QUALITY_WORKER_TOKEN
    if ($token -and $token.Trim()) { return $token.Trim() }
    $path = $env:VSVSN_QUALITY_WORKER_TOKEN_FILE
    if (-not $path) { $path = Join-Path (Resolve-DataDir) 'quality-worker-token.txt' }
    try {
        if ((Get-Item -LiteralPath $path -ErrorAction Stop).Length -gt 4096) { return '' }
        # GetString 不会替我们吃掉 BOM；显式 Trim U+FEFF 与安装器写入的行尾空白。
        return ([Text.Encoding]::UTF8.GetString(
            [IO.File]::ReadAllBytes($path))).Trim([char]0xFEFF, [char]13, [char]10, [char]32)
    } catch {
        return ''
    }
}


function Get-RevisionAuthor([string]$Repo, [string]$Rev) {
    if ($RevisionAuthorOverride) { return $RevisionAuthorOverride.Trim() }
    $svnlook = 'C:\Program Files\VisualSVN Server\bin\svnlook.exe'
    if (-not (Test-Path $svnlook)) { return '' }
    try {
        return ((& $svnlook author -r $Rev $Repo 2>$null | Out-String).Trim())
    } catch { return '' }
}

function Deny([string]$Reason) {
    Write-Audit "DENY: $Reason"
    # SVN 客户端通常只回显钩子的 stderr，Deny 原因必须两边都写，否则现场只看到 "with no output"
    [Console]::Error.WriteLine("revprop-guard: DENY: $Reason")
    exit 1
}

try {
    if ($PropName -ne 'svn:log') {
        Deny "只允许改写 svn:log，当前属性：$PropName"
    }

    $member = $false
    if ($Simulate) {
        $member = ($SimulateMember -eq 'yes')
    } elseif ($AuthMode -eq 'local') {
        $identity = [System.Security.Principal.WindowsIdentity]::GetCurrent()
        $principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
        $member = $principal.IsInRole($AdminGroup)
    } else {
        # 钩子由 VisualSVN 服务账户运行（如 NetworkService），进程身份与真实 SVN 用户无关；
        # 必须拿 SVN 传入的用户名去控制台查角色。控制台不可达时 fail-closed。
        try {
            $headers = @{}
            $workerToken = Get-WorkerToken
            if ($workerToken) { $headers['X-Quality-Worker-Token'] = $workerToken }
            $encodedUser = [Uri]::EscapeDataString([string]$User)
            $who = Invoke-RestMethod -Method Get `
                -Uri ($ConsoleUrl.TrimEnd('/') + '/admin/api/audit/revprop/whoami?user=' + $encodedUser) `
                -Headers $headers -TimeoutSec 5
            $member = [bool]$who.is_admin
            $authz = if ($member) { 'admin' } else { 'none' }
            if (-not $member -and $AllowAuthorSelf) {
                $author = Get-RevisionAuthor $RepoPath $Revision
                if ($author -and ($author -eq [string]$User)) {
                    $member = $true
                    $authz = 'author'
                }
            }
            if (-not $member) {
                Deny ("用户 " + $User + " 既不是控制台管理员（role=" + $who.role + "），也不是该修订的作者，禁止改写历史日志")
            }
        } catch {
            Deny ("无法向控制台确认 " + $User + " 的身份（fail-closed）：" + $_.Exception.Message)
        }
    }
    if (-not $member) {
        Deny "用户 $User 不是管理员，也不是该修订作者，禁止改写历史日志"
    }
    if (-not $authz) { $authz = if ($Simulate) { 'simulate' } else { 'local' } }

    $newLog = ''
    if (-not $Simulate) {
        # 真实钩子由 SVN 通过 stdin 管道送入新日志；若 stdin 未重定向（人工/测试直接调用），
        # ReadToEnd 会永久等待，把整个 svn propedit 卡死。没有重定向就按空日志处理。
        if ([Console]::IsInputRedirected) {
            try { $newLog = [Console]::In.ReadToEnd() } catch { $newLog = '' }
        }
    }
    if ($newLog.Length -gt $MaxNewLogBytes) {
        Deny "新日志超过 $MaxNewLogBytes 字节上限"
    }

    $oldLog = ''
    if (-not $Simulate -and $RepoPath -and $Revision) {
        try {
            $svnlook = 'C:\Program Files\VisualSVN Server\bin\svnlook.exe'
            if (Test-Path $svnlook) {
                $oldLog = (& $svnlook log -r $Revision $RepoPath 2>$null | Out-String)
            }
        } catch { $oldLog = '' }
    }

    # rc55：上报新旧日志内容（只进受控 admin.db；本地 JSONL 仍只留 SHA）。截断防钩子超时。
    $clip = 4096
    $oldClip = if ($oldLog.Length -gt $clip) { $oldLog.Substring(0, $clip) } else { $oldLog }
    $newClip = if ($newLog.Length -gt $clip) { $newLog.Substring(0, $clip) } else { $newLog }
    $contentTruncated = ($oldLog.Length -gt $clip) -or ($newLog.Length -gt $clip)
    $line = [ordered]@{
        at             = (Get-Date).ToString('yyyy-MM-ddTHH:mm:ss')
        repo           = $RepoPath
        revision       = $Revision
        actor          = $User
        action         = $Action
        property       = $PropName
        old_log_sha256 = (Get-Sha256Hex $oldLog)
        new_log_sha256 = (Get-Sha256Hex $newLog)
        new_log_length = $newLog.Length
        authz          = $authz
        old_log        = $oldClip
        new_log        = $newClip
        truncated      = $contentTruncated
    } | ConvertTo-Json -Compress -Depth 4

    try {
        $logPath = Resolve-AuditLogPath
        $logDir = Split-Path -Parent $logPath
        if ($logDir -and -not (Test-Path $logDir)) {
            New-Item -ItemType Directory -Path $logDir -Force | Out-Null
        }
        [IO.File]::AppendAllText($logPath, ($line + "`r`n"), (New-Object System.Text.UTF8Encoding($false)))
    } catch {
        # 审计写失败不阻断放行：钩子把管理员卡住比丢一条审计更糟；但要在 stderr 留痕
        [Console]::Error.WriteLine("revprop-guard: 写审计日志失败：$($_.Exception.Message)")
    }

    if (-not $Simulate) {
        try {
            $headers = @{ 'Content-Type' = 'application/json' }
            $workerToken = Get-WorkerToken
            if ($workerToken) { $headers['X-Quality-Worker-Token'] = $workerToken }
            Invoke-RestMethod -Method Post -Uri ($ConsoleUrl.TrimEnd('/') + '/admin/api/audit/revprop') `
                -Headers $headers -Body ([Text.Encoding]::UTF8.GetBytes($line)) -TimeoutSec 5 | Out-Null
        } catch {
            [Console]::Error.WriteLine("revprop-guard: 控制台审计上报失败（不阻断）：$($_.Exception.Message)")
        }
    }

    Write-Audit "ALLOW: $User 改写 $RepoPath r$Revision 的 svn:log"
    exit 0
} catch {
    Deny ("守卫自身异常：" + $_.Exception.Message)
}
