# Daily capacity watch (scheduled task, SYSTEM).
# Reuses the backend /admin/api/internal/warnings snapshot for thresholds so the
# console and the task cannot drift apart. Emits 4103 alerts via notify.ps1 with
# targets capacity:<n> (30-minute dedupe is handled by notify.ps1).
# Exit code 0 means "the check completed" (even when it raised alerts).
[CmdletBinding()]
param(
    [string]$DataDir = 'C:\ProgramData\VisualSVN Server\admin',
    [int]$Port = 8099,
    [double]$MinFreeGB = 10,
    [double]$WarningPercent = 75,
    [double]$DangerPercent = 85,
    [double]$StagingWarnGB = 2,
    [double]$DbWarnMB = 500
)

$ErrorActionPreference = 'Continue'
$statePath = Join-Path $DataDir 'capacity-check.json'
$notify = Join-Path $PSScriptRoot 'notify.ps1'
$state = [ordered]@{ at = (Get-Date).ToString('o'); source = 'backend'; alerts = @(); metrics = @{} }

function Write-State {
    try { ($state | ConvertTo-Json -Depth 6) | Set-Content -Path $statePath -Encoding UTF8 } catch { }
}

function Send-VolumeAlert([string]$Message, [string]$Target) {
    if (Test-Path $notify) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $notify `
            -Message ("容量巡检：" + $Message) -Level danger -EventId 4103 -Target $Target | Out-Null
    }
}

# ---------------------------------------------------------------- backend --
$warnings = @()
$tokenPath = Join-Path $DataDir 'console-token.txt'
try {
    $token = (Get-Content $tokenPath -Raw -ErrorAction Stop).Trim()
    $raw = & curl.exe -s --max-time 25 --noproxy '*' -H "X-Console-Token: $token" `
        "http://127.0.0.1:$Port/admin/api/internal/warnings" 2>$null
    if ($raw) {
        $snapshot = $raw | ConvertFrom-Json
        $warnings = @($snapshot.warnings)
        $state.metrics = $snapshot.metrics
        $state.disks = $snapshot.disks
        $state.tasks = $snapshot.tasks
        $state.warnings = $warnings
    } else {
        $state.source = 'local'
    }
} catch {
    $state.source = 'local'
}

# ------------------------------------------------------------- local checks --
if ($state.source -eq 'local') {
    $drive = Get-PSDrive -Name C -ErrorAction SilentlyContinue
    if ($drive) {
        $total = [double]$drive.Used + [double]$drive.Free
        $percent = if ($total -gt 0) { [math]::Round(($drive.Used / $total) * 100, 1) } else { 0 }
        $freeGB = [math]::Round($drive.Free / 1GB, 1)
        $state.metrics.disk = @{ percent = $percent; free_gb = $freeGB }
        if ($percent -ge $DangerPercent) { $warnings += @{ level = 'danger'; message = "C: 占用 $percent%" } }
        elseif ($percent -ge $WarningPercent) { $warnings += @{ level = 'warn'; message = "C: 占用 $percent%" } }
        if ($freeGB -lt $MinFreeGB) { $warnings += @{ level = 'danger'; message = "C: 剩余仅 $freeGB GB" } }
    }
    $staging = Join-Path $DataDir 'staging'
    if (Test-Path $staging) {
        $bytes = (Get-ChildItem $staging -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
        if ($bytes -and ($bytes / 1GB) -gt $StagingWarnGB) { $warnings += @{ level = 'warn'; message = "staging 超过 $StagingWarnGB GB" } }
    }
    $db = Join-Path $DataDir 'admin.db'
    if ((Test-Path $db) -and ((Get-Item $db).Length / 1MB) -gt $DbWarnMB) {
        $warnings += @{ level = 'warn'; message = "admin.db 超过 $DbWarnMB MB" }
    }
}

# ------------------------------------------------------------------ notify --

# ---- TLS certificate expiry + HTTP error log growth (local checks) ----
$certDays = $null
try {
    $pem = 'C:\Program Files\VisualSVN Server\certs\server.pem'
    if (Test-Path $pem) {
        $end = & 'C:\Program Files\VisualSVN Server\bin\openssl.exe' x509 -in $pem -noout -enddate 2>$null
        if ("$end" -match 'notAfter=(.+)') {
            $notAfter = [datetime]::Parse($Matches[1].Trim())
            $certDays = [math]::Round(($notAfter - (Get-Date)).TotalDays, 0)
        }
    }
    if ($null -eq $certDays) {
        $soon = Get-ChildItem Cert:\LocalMachine\My -ErrorAction SilentlyContinue |
            Where-Object { $_.NotAfter -gt (Get-Date) } | Sort-Object NotAfter | Select-Object -First 1
        if ($soon) { $certDays = [math]::Round(($soon.NotAfter - (Get-Date)).TotalDays, 0) }
    }
} catch { }
$state.metrics | Add-Member -NotePropertyName 'cert_expires_days' -NotePropertyValue $certDays -Force
if ($null -ne $certDays) {
    if ($certDays -le 15) { $warnings += @{ level = 'danger'; message = "HTTPS 证书 $certDays 天后到期" } }
    elseif ($certDays -le 45) { $warnings += @{ level = 'warn'; message = "HTTPS 证书 $certDays 天后到期" } }
}
foreach ($logFile in @('C:\ProgramData\VisualSVN Server\logs\httpd-admin-error.log',
                        'C:\ProgramData\VisualSVN Server\admin\console.log')) {
    if (Test-Path $logFile) {
        $mb = [math]::Round((Get-Item $logFile).Length / 1MB, 1)
        if ($mb -gt 100) { $warnings += @{ level = 'warn'; message = "日志 $([System.IO.Path]::GetFileName($logFile)) 已达 $mb MB，建议轮转" } }
    }
}

$index = 0
foreach ($warning in $warnings) {
    $level = [string]$warning.level
    $message = [string]$warning.message
    $state.alerts += "[$level] $message"
    if ($level -eq 'danger') {
        $index++
        Send-VolumeAlert $message "capacity:$index"
    }
}
Write-State
Write-Host ("[+] capacity check done: {0} warning(s), source={1}" -f $warnings.Count, $state.source)
exit 0
