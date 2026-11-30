# Production preflight gate with waivers and a machine-readable report.
#
# Run elevated on the console host (recommended) so local checks (DB backup ACL,
# token file ACL, task details, certificate) are meaningful:
#   .\preflight.ps1 -Credential (Get-Credential) -WaiverFile .\cutover-waivers.json
# Exit codes: 0 all required checks pass (waived gates become WARN),
#             1 blockers remain, 2 cannot read /system.
[CmdletBinding()]
param(
    [string]$BaseUrl = 'http://127.0.0.1',
    [System.Management.Automation.PSCredential]$Credential,
    [string]$User = $env:VSVSN_PREFLIGHT_USER,
    [string]$Password = $env:VSVSN_PREFLIGHT_PASS,
    [string]$WaiverFile = '',
    [string]$ReportOut = '',
    [switch]$Force,
    [switch]$Production,
    [string]$ForceReason = '',
    [int]$MaxBackupAgeHours = 30,
    [int]$MaxIndexAgeSeconds = 300
)

$ErrorActionPreference = 'Continue'
$startedAt = Get-Date
$checks = @()
function Add-Check([string]$Key, [string]$Name, [string]$Status, [string]$Detail) {
    $script:checks += [pscustomobject]@{ key = $Key; name = $Name; status = $Status; detail = $Detail }
    $label = switch ($Status) { 'PASS' { '[PASS]' } 'WARN' { '[WARN]' } default { '[FAIL]' } }
    Write-Host ("{0} {1} {2}" -f $label, $Name, $Detail)
}

# credentials: -Credential > env/user+pass
if ($Credential) { $User = $Credential.UserName; $Password = $Credential.GetNetworkCredential().Password }
if (-not $User -or -not $Password) {
    Write-Host '[FAIL] 缺少凭据：请用 -Credential 或设置 VSVSN_PREFLIGHT_USER/VSVSN_PREFLIGHT_PASS'
    exit 2
}
$auth = 'Basic ' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("$User`:$Password"))
try {
    $snapshot = Invoke-RestMethod -Uri ($BaseUrl.TrimEnd('/') + '/admin/api/system') -Headers @{ Authorization = $auth } -TimeoutSec 60
} catch {
    Write-Host "[FAIL] 无法读取 /system: $($_.Exception.Message)"
    exit 2
}

# ---------------------------------------------------------------- health ----
try {
    $health = Invoke-RestMethod -Uri ($BaseUrl.TrimEnd('/') + '/admin/api/health') -TimeoutSec 15
    Add-Check 'health' '控制台健康检查' $(if ($health.ok) { 'PASS' } else { 'FAIL' }) ("db=" + $health.checks.db + " index_age=" + $health.checks.index_age)
} catch {
    Add-Check 'health' '控制台健康检查' 'FAIL' $_.Exception.Message
}
Add-Check 'system' 'system 接口可用' $(if ($snapshot.ok -eq $true) { 'PASS' } else { 'FAIL' }) ('version=' + $snapshot.console.version)

# ---------------------------------------------------------------- waivers ---
$waivers = @()
if ($WaiverFile -and (Test-Path $WaiverFile)) {
    try {
        $parsedWaivers = Get-Content $WaiverFile -Raw | ConvertFrom-Json
        $waivers = @()
        foreach ($entry in @($parsedWaivers)) { $waivers += $entry }
    } catch { $waivers = @() }
}
function Find-Waiver([string]$Key) {
    $now = (Get-Date)
    foreach ($waiver in $waivers) {
        if ($waiver.key -ne $Key) { continue }
        if (-not $waiver.owner -or -not $waiver.approver) { return $null }
        try { $expires = [datetime]::Parse($waiver.expires_at) } catch { return $null }
        if ($expires -lt $now) { return $null }
        return $waiver
    }
    return $null
}
function Resolve-Gate([string]$Key, [string]$Name, [bool]$Ok, [string]$Detail) {
    if ($Ok) { Add-Check $Key $Name 'PASS' $Detail; return }
    $waiver = Find-Waiver $Key
    if ($waiver) {
        Add-Check $Key $Name 'WARN' ("waived by $($waiver.owner)/$($waiver.approver) until $($waiver.expires_at): $($waiver.reason)")
    } elseif ($Force) {
        Add-Check $Key $Name 'WARN' ("FORCED by $User ($ForceReason): $Detail")
    } else {
        Add-Check $Key $Name 'FAIL' $Detail
    }
}

# ---------------------------------------------------------------- gates -----
foreach ($gate in @($snapshot.gates.items)) {
    Resolve-Gate ('gate:' + $gate.key) ('投产门槛：' + $gate.label) ([bool]$gate.ok) $gate.note
}

# ------------------------------------------------------------ data checks ---
$data = $snapshot.console.build.data
if ($data) {
    $dbAge = 999
    if ($null -ne $data.db_backup_age_hours) {
        $dbAge = [double]$data.db_backup_age_hours
    } else {
        try {
            $latestFile = 'C:\ProgramData\VisualSVN Server\admin-backup\db\latest.db'
            if (Test-Path $latestFile) {
                $dbAge = [math]::Round(((Get-Date) - (Get-Item $latestFile).LastWriteTime).TotalHours, 1)
            }
        } catch { }
    }
    Resolve-Gate 'db_backup_age' "DB 备份 < $MaxBackupAgeHours 小时" ($dbAge -lt $MaxBackupAgeHours) "age=${dbAge}h"
    $orphans = @($data.orphan_backups)
    Resolve-Gate 'orphan_backups' '无孤儿备份' ($orphans.Count -eq 0) ($orphans -join ',')
}
$indexAge = $snapshot.index.age_seconds
Resolve-Gate 'index_age' "索引 < $MaxIndexAgeSeconds 秒" ([double]$indexAge -lt $MaxIndexAgeSeconds) "age=$indexAge"

$policies = @($snapshot.backups.policies)
$badPolicies = @($policies | Where-Object { $_.enabled -and $_.last_status -ne 'ok' })
Resolve-Gate 'backup_policies' '备份策略最近成功' (($badPolicies.Count -eq 0) -and ($policies.Count -gt 0)) (@($policies | ForEach-Object { $_.name + '=' + $_.last_status }) -join '; ')

$chain = $snapshot.audit_chain
Resolve-Gate 'audit_chain' '审计哈希链完整' ([bool]$chain.ok) ("total=$($chain.total) broken=$($chain.broken_at)")

# ------------------------------------------------------------ tasks ---------
$expectedTasks = @('VisualSVN Admin Console', 'VisualSVN Admin Console Backup',
                   'VisualSVN-Console-CapacityWatch', 'VisualSVN-Console-SiteProbe',
                   'VisualSVN Admin Console Watchdog')
$tasks = @($snapshot.tasks)
$missing = @($expectedTasks | Where-Object { $name = $_; -not ($tasks | Where-Object { $_.name -eq $name }) })
$backupTask = $tasks | Where-Object { $_.name -eq 'VisualSVN Admin Console Backup' } | Select-Object -First 1
$backupOk = $false
if ($backupTask) {
    $lastRun = ''
    try { $lastRun = [datetime]::Parse($backupTask.last_run) } catch { }
    $ageHours = 999
    if ($lastRun) { $ageHours = [math]::Round(((Get-Date) - $lastRun).TotalHours, 1) }
    $backupOk = ($backupTask.last_result -eq 0) -and ($ageHours -lt $MaxBackupAgeHours)
}
$otherTasks = @($tasks | Where-Object { $_.name -ne 'VisualSVN Admin Console Backup' -and $_.name -ne 'missing' })
$otherBad = @($otherTasks | Where-Object { $_.last_result -notin @(0, 267009) })
Resolve-Gate 'tasks' '5 个计划任务齐全且备份任务已成功运行' (($missing.Count -eq 0) -and $backupOk -and ($otherBad.Count -eq 0)) ("missing=$($missing -join ',') backup_ok=$backupOk bad=$($otherBad.Count)")

# ------------------------------------------------------------ security ------
$ports = @($snapshot.console.build.ports)
$open8099 = $ports | Where-Object { $_.port -eq 8099 }
Resolve-Gate 'port_8099' '8099 仅 loopback' ($open8099 -and $open8099.listening -and ($open8099.local_address -in @('127.0.0.1','::1'))) ("addr=" + $open8099.local_address)
if ($Production) {
    $httpsUrl = $BaseUrl.Trim().ToLower().StartsWith('https://')
    if (-not $httpsUrl) {
        Add-Check 'production_https' '生产 BaseUrl 必须是 https' 'FAIL' "当前 $BaseUrl"
    } else {
        try {
            $uri = [uri]$BaseUrl
            $tcp = New-Object System.Net.Sockets.TcpClient
            $tcp.Connect($uri.Host, $(if ($uri.Port -gt 0) { $uri.Port } else { 443 }))
            $ssl = New-Object System.Net.Security.SslStream($tcp.GetStream(), $false)
            $ssl.AuthenticateAsClient($uri.Host)
            Add-Check 'production_https' '生产 443 TLS 握手成功' 'PASS' ('protocol=' + $ssl.SslProtocol)
            $ssl.Dispose(); $tcp.Close()
        } catch {
            Add-Check 'production_https' '生产 443 TLS 握手成功' 'FAIL' $_.Exception.Message
        }
    }
    $prodCert = $snapshot.console.build.certificate
    if ($prodCert -and $prodCert.self_signed -eq $true) {
        Add-Check 'production_cert_trust' '生产证书非自签' 'FAIL' ("issuer=" + $prodCert.issuer + " subject=" + $prodCert.subject)
    } elseif ($prodCert) {
        Add-Check 'production_cert_trust' '生产证书非自签' 'PASS' ("issuer=" + $prodCert.issuer)
    } else {
        Add-Check 'production_cert_trust' '生产证书非自签' 'FAIL' '未读取到证书'
    }
}

$cert = $snapshot.console.build.certificate
$certDays = $null
if ($cert -and $null -ne $cert.days_left) {
    $certDays = [double]$cert.days_left
} elseif ($cert -and $cert.not_after) {
    try {
        $when = [datetime]::Parse($cert.not_after, [Globalization.CultureInfo]::InvariantCulture)
        $certDays = [math]::Round(($when - (Get-Date)).TotalDays, 0)
    } catch { }
}
if ($null -ne $certDays) {
    Resolve-Gate 'cert' 'HTTPS 证书 >=30 天' ($certDays -ge 30) ("days=$certDays")
} else {
    Add-Check 'cert' 'HTTPS 证书 >=30 天' 'FAIL' '未配置 TLS 证书（生产禁止豁免）'
}
$tokenOk = ($snapshot.console.build.capacity.token_file_exists -eq $true)
Resolve-Gate 'token_file' 'console-token 文件存在' $tokenOk ''
$danger = @($snapshot.warnings | Where-Object { $_.level -eq 'danger' })
Resolve-Gate 'warnings' '无 danger 告警' ($danger.Count -eq 0) (@($danger | ForEach-Object { $_.message }) -join '; ')
$staging = [double]($snapshot.console.build.capacity.staging_mb)
Resolve-Gate 'staging' 'staging < 2048MB' ($staging -lt 2048) "size=${staging}MB"

# ---------------------------------------------------------------- report ----
$failed = @($checks | Where-Object { $_.status -eq 'FAIL' })
$warned = @($checks | Where-Object { $_.status -eq 'WARN' })
if (-not $ReportOut) {
    $ReportOut = Join-Path (Join-Path (Split-Path -Parent $PSScriptRoot) 'docs') ('preflight-' + (Get-Date -Format 'yyyyMMdd-HHmmss') + '.json')
}
try {
    $clean = [ordered]@{
        started_at = $startedAt.ToString('o')
        finished_at = (Get-Date).ToString('o')
        base_url = $BaseUrl
        operator = $User
        forced = $Force.IsPresent
        force_reason = $ForceReason
        commit = $snapshot.console.build.git.commit
        manifest_sha256 = $snapshot.console.build.sha256
        waivers_used = @($checks | Where-Object { $_.status -eq 'WARN' -and $_.detail -like 'waived*' })
        checks = $checks
        failed = $failed.Count
        warned = $warned.Count
        exit_code = $(if ($failed.Count -gt 0) { 1 } else { 0 })
    }
    $clean | ConvertTo-Json -Depth 6 | Set-Content -Path $ReportOut -Encoding UTF8
} catch { Write-Host "[WARN] 报告写入失败: $($_.Exception.Message)" }

Write-Host ""
Write-Host ("== preflight: {0} PASS / {1} WARN / {2} FAIL ==" -f @($checks | Where-Object { $_.status -eq 'PASS' }).Count, $warned.Count, $failed.Count)
Write-Host "report: $ReportOut"
if ($failed.Count -gt 0) {
    Write-Host '阻塞项：'
    $failed | ForEach-Object { Write-Host " - $($_.name) $($_.detail)" }
    exit 1
}
Write-Host '可以切换（如有 WARN 请确认 waiver/强制原因已签核）。'
exit 0
